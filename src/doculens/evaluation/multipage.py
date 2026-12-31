"""Multi-page chunking, section/table preservation, and parent-document expansion benchmark."""

from __future__ import annotations

import json
import re
import tarfile
from dataclasses import dataclass
from pathlib import Path

from doculens.evaluation.metrics import aggregate, retrieval_metrics, span_coverage
from doculens.ingestion.chunking import chunk
from doculens.ingestion.parsing import Extracted, sha, table_spans
from doculens.retrieval.parent import expand_hits
from doculens.retrieval.search import Method, Retriever
from doculens.storage.repository import Evidence, Snapshot


@dataclass(frozen=True)
class ChunkStrategy:
    name: str
    chunk_tokens: int
    chunk_overlap: int
    respect_sections: bool
    preserve_tables: bool
    hierarchical_sections: bool
    parent_expansion: bool
    parent_max_tokens: int = 420


STRATEGIES: tuple[ChunkStrategy, ...] = (
    ChunkStrategy("naive_fixed_180_0", 180, 0, False, False, False, False),
    ChunkStrategy("section_96_16", 96, 16, True, True, True, False),
    ChunkStrategy("section_180_32", 180, 32, True, True, True, False),
    ChunkStrategy("section_240_48", 240, 48, True, True, True, False),
    ChunkStrategy("section_96_16_parent", 96, 16, True, True, True, True, 420),
    ChunkStrategy("section_180_32_parent", 180, 32, True, True, True, True, 420),
)


@dataclass(frozen=True)
class MultiPageDoc:
    doc_id: str
    title: str
    text: str
    word_count: int
    table_ranges: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class MultiPageQuestion:
    question_id: str
    doc_id: str
    question: str
    gold_spans: tuple[tuple[int, int], ...]
    requires_table: bool = False


def _find_paragraph_span(full_text: str, needle: str) -> tuple[int, int] | None:
    clean = needle.strip()
    if len(clean) < 20:
        return None
    pos = full_text.find(clean)
    if pos >= 0:
        return (pos, pos + len(clean))
    # Fallback: collapse whitespace for slight formatting differences.
    collapsed = re.sub(r"\s+", " ", clean)
    escaped = re.escape(collapsed).replace(r"\ ", r"\s+")
    match = re.search(escaped, full_text)
    if match:
        return (match.start(), match.end())
    return None


def load_qasper_subset(
    archive: Path,
    *,
    max_papers: int = 35,
    min_words: int = 2000,
    max_questions_per_paper: int = 6,
) -> tuple[list[MultiPageDoc], list[MultiPageQuestion], str]:
    """Load deterministic multi-page NLP papers and exact-span evidence from QASPER dev."""
    raw_bytes = archive.read_bytes()
    digest = sha(raw_bytes)
    with tarfile.open(archive, "r:gz") as tar:
        member = tar.extractfile("qasper-dev-v0.1.json")
        if member is None:
            raise ValueError("qasper-dev-v0.1.json not found in archive")
        dev = json.loads(member.read().decode("utf-8"))

    docs: list[MultiPageDoc] = []
    questions: list[MultiPageQuestion] = []

    for paper_id in sorted(dev.keys()):
        paper = dev[paper_id]
        parts = [f"# {paper['title'].strip()}"]
        if paper.get("abstract", "").strip():
            parts.append(f"## Abstract\n\n{paper['abstract'].strip()}")
        for sec in paper.get("full_text", []):
            name = (sec.get("section_name") or "").strip()
            paragraphs = [p.strip() for p in sec.get("paragraphs", []) if p and p.strip()]
            if not paragraphs:
                continue
            if name:
                parts.append(f"## {name}\n\n" + "\n\n".join(paragraphs))
            else:
                parts.append("\n\n".join(paragraphs))
        full_text = "\n\n".join(parts).strip()
        words = len(full_text.split())
        if words < min_words:
            continue

        paper_questions: list[MultiPageQuestion] = []
        for qa in paper.get("qas", []):
            qid = qa["question_id"]
            qtext = qa["question"].strip()
            spans: list[tuple[int, int]] = []
            for ans in qa.get("answers", []):
                ev_list = ans.get("answer", {}).get("evidence", [])
                if not ev_list:
                    continue
                found = []
                for ev in ev_list:
                    if not ev or ev.startswith("FLOAT SELECTED"):
                        continue
                    span = _find_paragraph_span(full_text, ev)
                    if span:
                        found.append(span)
                if found:
                    spans = sorted(set(found))
                    break
            if spans:
                paper_questions.append(
                    MultiPageQuestion(
                        question_id=f"qasper-{paper_id}-{qid}",
                        doc_id=paper_id,
                        question=qtext,
                        gold_spans=tuple(spans),
                        requires_table=False,
                    )
                )
            if len(paper_questions) >= max_questions_per_paper:
                break

        if len(paper_questions) >= 2:
            docs.append(
                MultiPageDoc(
                    doc_id=paper_id,
                    title=paper["title"].strip(),
                    text=full_text,
                    word_count=words,
                    table_ranges=tuple(table_spans(full_text)),
                )
            )
            questions.extend(paper_questions)
        if len(docs) >= max_papers:
            break

    return docs, questions, digest


def load_table_suite(path: Path) -> tuple[list[MultiPageDoc], list[MultiPageQuestion], str]:
    """Load the committed multi-page structured docs & Markdown/RST table suite."""
    raw = path.read_bytes()
    payload = json.loads(raw.decode("utf-8"))
    docs: list[MultiPageDoc] = []
    by_id: dict[str, str] = {}
    for item in payload["documents"]:
        if "path" in item:
            text = Path(item["path"]).read_text(encoding="utf-8").replace("\r\n", "\n").strip()
        else:
            text = item["text"].replace("\r\n", "\n").strip()
        by_id[item["id"]] = text
        docs.append(
            MultiPageDoc(
                doc_id=item["id"],
                title=item["title"],
                text=text,
                word_count=len(text.split()),
                table_ranges=tuple(table_spans(text)),
            )
        )
    questions: list[MultiPageQuestion] = []
    for q in payload["questions"]:
        doc_text = by_id[q["doc_id"]]
        spans: list[tuple[int, int]] = []
        for quote in q["gold_quotes"]:
            span = _find_paragraph_span(doc_text, quote)
            if span is None:
                raise ValueError(f"Gold quote not found in {q['doc_id']} for {q['id']}: {quote!r}")
            spans.append(span)
        questions.append(
            MultiPageQuestion(
                question_id=q["id"],
                doc_id=q["doc_id"],
                question=q["question"],
                gold_spans=tuple(spans),
                requires_table=bool(q.get("requires_table", False)),
            )
        )
    return docs, questions, sha(raw)


def _heading_positions(text: str) -> list[int]:
    return [m.start() for m in re.finditer(r"(?m)^#{1,6}\s+.+$", text)]


def evaluate_strategy(
    docs: list[MultiPageDoc],
    questions: list[MultiPageQuestion],
    strategy: ChunkStrategy,
    models,
    settings,
    *,
    method: Method = "hybrid",
    top_k: int = 5,
) -> tuple[dict, list[dict]]:
    """Chunk all documents under `strategy`, encode, and evaluate retrieval + preservation."""
    evidence_list: list[Evidence] = []
    heading_splits = 0
    total_tables = 0
    intact_tables = 0

    for doc in docs:
        source = Extracted(doc.text, (), ())
        pieces = chunk(
            source,
            models,
            strategy.chunk_tokens,
            strategy.chunk_overlap,
            max_chunks=5000,
            preserve_tables=strategy.preserve_tables,
            respect_sections=strategy.respect_sections,
            hierarchical_sections=strategy.hierarchical_sections,
        )
        headings = _heading_positions(doc.text)
        for p in pieces:
            # A chunk splits a section heading if a heading starts strictly inside (p.start, p.end).
            if any(p.start < h < p.end for h in headings):
                heading_splits += 1
        for ta, tb in doc.table_ranges:
            total_tables += 1
            if any(p.start <= ta and p.end >= tb for p in pieces):
                intact_tables += 1

        vectors: list[list[float]] = []
        for start in range(0, len(pieces), 32):
            batch = [p.text for p in pieces[start : start + 32]]
            vectors.extend(models.encode(batch))
        for p, vec in zip(pieces, vectors, strict=True):
            cid = sha(f"{doc.doc_id}:{strategy.name}:{p.ordinal}:{p.start}:{p.end}")
            evidence_list.append(
                Evidence(
                    id=cid,
                    document_id=doc.doc_id,
                    version_id=doc.doc_id,
                    title=doc.title,
                    version=strategy.name,
                    effective_date=None,
                    source_kind="markdown",
                    source_locator=None,
                    text=p.text,
                    section=p.section,
                    page_start=p.page_start,
                    page_end=p.page_end,
                    start=p.start,
                    end=p.end,
                    ordinal=p.ordinal,
                    token_count=p.token_count,
                    content_sha256=p.content_sha256,
                    embedding_fingerprint=models.fingerprint,
                    embedding=vec,
                )
            )

    snapshot = Snapshot(
        "multipage",
        1,
        sha(strategy.name + ":" + str(len(evidence_list))),
        tuple(d.doc_id for d in docs),
        tuple(evidence_list),
    )
    retriever = Retriever(settings, models)
    # Warm up BM25 and dense matrix caches before timing.
    retriever.search(snapshot, "Warm up retrieval", method, top_k=top_k, use_cache=False)

    by_doc_tables = {d.doc_id: d.table_ranges for d in docs}
    rows: list[dict] = []
    span_coverages: list[float] = []
    table_query_intact = 0
    table_query_total = 0

    for q in questions:
        result = retriever.search(snapshot, q.question, method, top_k=top_k, use_cache=False)
        hits = (
            expand_hits(
                result.hits,
                snapshot,
                max_tokens=strategy.parent_max_tokens,
                window=2,
                same_section_only=True,
            )
            if strategy.parent_expansion
            else result.hits
        )
        returned = [h.evidence for h in hits[:top_k]]
        returned_ids = [e.id for e in returned]

        # Resolve gold groups directly against returned + snapshot spans so parent expansion
        # gets exact credit for expanded character spans.
        groups: list[set[str]] = []
        q_covs: list[float] = []
        for g_start, g_end in q.gold_spans:
            min_overlap = min(24, g_end - g_start)
            matching_ids = {
                e.id
                for e in returned
                if e.version_id == q.doc_id
                and max(0, min(e.end, g_end) - max(e.start, g_start)) >= min_overlap
            }
            cov = span_coverage(
                {"resolved_version_id": q.doc_id, "start": g_start, "end": g_end},
                returned,
            )
            q_covs.append(cov)
            # Group credit matches FolioLens's 95% union coverage rule for full_evidence,
            # while hit/mrr track any chunk overlapping the gold span.
            groups.append(matching_ids if matching_ids else {"__unmatched__"})

        metrics = retrieval_metrics(returned_ids, groups, top_k)
        # Recompute strict full_evidence using 95% span union coverage across all gold spans.
        full_cov = int(all(c >= 0.95 for c in q_covs))
        metrics["full_evidence"] = full_cov
        mean_cov = sum(q_covs) / len(q_covs)
        span_coverages.append(mean_cov)

        table_preserved = None
        if q.requires_table:
            table_query_total += 1
            # Check if the gold table span is contained intact inside a single returned passage.
            doc_tables = by_doc_tables.get(q.doc_id, ())
            relevant_tables = [
                (ta, tb)
                for ta, tb in doc_tables
                if any(max(0, min(tb, ge) - max(ta, gs)) > 0 for gs, ge in q.gold_spans)
            ]
            if relevant_tables:
                table_preserved = all(
                    any(
                        e.version_id == q.doc_id and e.start <= ta and e.end >= tb for e in returned
                    )
                    for ta, tb in relevant_tables
                )
            else:
                table_preserved = full_cov == 1
            if table_preserved:
                table_query_intact += 1

        rows.append(
            {
                "question_id": q.question_id,
                "doc_id": q.doc_id,
                "strategy": strategy.name,
                "method": method,
                "metrics": metrics,
                "span_coverage": mean_cov,
                "table_preserved": table_preserved,
                "timings": result.timings,
                "returned_chunks": len(returned),
                "mean_returned_tokens": sum(e.token_count for e in returned)
                / max(1, len(returned)),
            }
        )

    agg = aggregate(rows)
    agg["mean_span_coverage"] = sum(span_coverages) / max(1, len(span_coverages))
    agg["chunk_count"] = len(evidence_list)
    agg["mean_chunk_tokens"] = sum(e.token_count for e in evidence_list) / max(
        1, len(evidence_list)
    )
    agg["section_split_rate"] = heading_splits / max(1, len(evidence_list))
    agg["indexed_table_integrity"] = intact_tables / total_tables if total_tables else None
    agg["query_table_integrity"] = (
        table_query_intact / table_query_total if table_query_total else None
    )
    agg["config"] = {
        "chunk_tokens": strategy.chunk_tokens,
        "chunk_overlap": strategy.chunk_overlap,
        "respect_sections": strategy.respect_sections,
        "preserve_tables": strategy.preserve_tables,
        "parent_expansion": strategy.parent_expansion,
        "parent_max_tokens": strategy.parent_max_tokens if strategy.parent_expansion else None,
    }
    return agg, rows
