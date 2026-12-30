"""Offline BEIR SciFact test, one title + leading abstract passage per document."""

import argparse
import csv
import io
import json
import platform
from collections import defaultdict
from pathlib import Path
from zipfile import ZipFile

from doculens.config import Settings
from doculens.evaluation.metrics import aggregate, retrieval_metrics
from doculens.ingestion.parsing import sha
from doculens.retrieval.models import Models
from doculens.retrieval.search import METHODS, Retriever
from doculens.storage.repository import Evidence, Snapshot

ARCHIVE_SHA = "536e14446a0ba56ed1398ab1055f39fe852686ecad24a6306c80c490fa8e0165"


def dataset(path):
    if sha(path.read_bytes()) != ARCHIVE_SHA:
        raise ValueError("Expected the pinned BEIR SciFact zip")
    relevant = defaultdict(set)
    with ZipFile(path) as z:
        docs = [json.loads(line) for line in z.open("scifact/corpus.jsonl")]
        queries = {q["_id"]: q["text"] for q in map(json.loads, z.open("scifact/queries.jsonl"))}
        rows = csv.DictReader(
            io.StringIO(z.read("scifact/qrels/test.tsv").decode()), delimiter="\t"
        )
        for row in rows:
            if int(row["score"]) > 0:
                relevant[row["query-id"]].add(row["corpus-id"])
    return docs, queries, relevant


def build_snapshot(docs, models, limit):
    evidence = []
    for start in range(0, len(docs), 64):
        batch = docs[start : start + 64]
        texts = []
        for d in batch:
            text = d["title"] + "\n" + d["text"]
            spans = models.offsets(text)
            texts.append(text[: spans[min(len(spans), limit) - 1][1]])
        for doc, text, vector in zip(batch, texts, models.encode(texts), strict=True):
            cid = doc["_id"]
            evidence.append(
                Evidence(
                    id=cid,
                    document_id=cid,
                    version_id=cid,
                    title=doc["title"],
                    version="BEIR",
                    effective_date=None,
                    source_kind="abstract",
                    source_locator=None,
                    text=text,
                    section=None,
                    page_start=None,
                    page_end=None,
                    start=0,
                    end=len(text),
                    ordinal=0,
                    token_count=len(models.offsets(text)),
                    content_sha256=sha(text),
                    embedding_fingerprint=models.fingerprint,
                    embedding=vector,
                )
            )
        if start % 512 == 0:
            print("Indexed", len(evidence), flush=True)
    return Snapshot(
        "scifact", 1, sha(ARCHIVE_SHA + str(limit)), tuple(e.id for e in evidence), tuple(evidence)
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--output", type=Path, default=Path("outputs/scifact"))
    args = parser.parse_args()
    settings = Settings()
    if settings.model_backend == "fixture":
        parser.error("Use a real embedding model")
    docs, queries, relevant = dataset(args.archive)
    models = Models(settings)
    models.initialize()
    snapshot = build_snapshot(docs, models, settings.chunk_tokens)
    retriever = Retriever(settings, models)
    results: dict[str, list[dict]] = {m: [] for m in METHODS}
    for method in METHODS:
        retriever.search(snapshot, "Warm up retrieval", method, use_cache=False)
    args.output.mkdir(exist_ok=True, parents=True)
    with (args.output / "rankings.jsonl").open("w") as stream:
        for i, (qid, gold) in enumerate(relevant.items()):
            for method in METHODS:
                result = retriever.search(snapshot, queries[qid], method, use_cache=False)
                ids = [h.evidence.document_id for h in result.hits]
                row = {
                    "question_id": qid,
                    "ranked": ids,
                    "gold": sorted(gold),
                    "method": method,
                    "metrics": retrieval_metrics(ids, [{cid} for cid in sorted(gold)], 5),
                    "timings": result.timings,
                    "decision": result.stages.get("decision"),
                }
                results[method].append(row)
                print(json.dumps(row), file=stream)
            if i % 25 == 0:
                print("Evaluated", i + 1, flush=True)
    summary = {
        "dataset": "BEIR SciFact test",
        "archive_sha256": ARCHIVE_SHA,
        "documents": len(docs),
        "queries": len(relevant),
        "platform": platform.platform(),
        "model_backend": settings.model_backend,
        "encoder": models.fingerprint,
        "reranker": settings.reranker_model + "@" + settings.reranker_revision,
        "cpu_threads": settings.cpu_threads,
        "passage_lead_tokens": settings.chunk_tokens,
        "candidate_limit": settings.candidate_limit,
        "adaptive_min_score": settings.adaptive_min_score,
        "adaptive_margin": settings.adaptive_margin,
        "semantic_cache": False,
        "adaptive_reranks": sum("reranking_ms" in row["timings"] for row in results["adaptive"]),
        "methods": {m: aggregate(rows) for m, rows in results.items()},
    }
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
