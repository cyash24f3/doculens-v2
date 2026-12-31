"""Multi-page chunking, section/table preservation, and parent-document expansion benchmark.

Evaluates six chunking/expansion strategies on:
1. Full-text human-annotated multi-page NLP papers from QASPER dev (when archive provided).
2. Committed multi-page structured documents & Markdown/RST tables (benchmarks/multipage_tables.json).
"""

from __future__ import annotations

import argparse
import json
import platform
from pathlib import Path

from doculens.config import Settings
from doculens.evaluation.multipage import (
    STRATEGIES,
    evaluate_strategy,
    load_qasper_subset,
    load_table_suite,
)
from doculens.retrieval.models import Models


def run_track(docs, questions, models, settings, output_jsonl: Path, *, method: str = "hybrid"):
    output_jsonl.parent.mkdir(parents=True, exist_ok=True)
    summary_by_strategy: dict[str, dict] = {}
    with output_jsonl.open("w", encoding="utf-8") as handle:
        for strategy in STRATEGIES:
            print(f"  strategy={strategy.name} ...", flush=True)
            agg, rows = evaluate_strategy(
                docs, questions, strategy, models, settings, method=method, top_k=5
            )
            summary_by_strategy[strategy.name] = agg
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return {
        "documents": len(docs),
        "queries": len(questions),
        "total_words": sum(d.word_count for d in docs),
        "median_words_per_doc": sorted(d.word_count for d in docs)[len(docs) // 2],
        "tables_in_corpus": sum(len(d.table_ranges) for d in docs),
        "table_queries": sum(q.requires_table for q in questions),
        "retrieval_method": method,
        "strategies": summary_by_strategy,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qasper", type=Path, default=Path("var/qasper.tgz"))
    parser.add_argument("--tables", type=Path, default=Path("benchmarks/multipage_tables.json"))
    parser.add_argument("--max-papers", type=int, default=30)
    parser.add_argument("--evidence-dir", type=Path, default=Path("docs/evidence/multipage"))
    parser.add_argument(
        "--static-out", type=Path, default=Path("src/doculens/web/static/multipage.json")
    )
    args = parser.parse_args()

    settings = Settings(_env_file=None, model_backend="onnx")
    models = Models(settings)
    models.initialize()

    evidence_dir = args.evidence_dir
    evidence_dir.mkdir(parents=True, exist_ok=True)

    print("Running structured multi-page & table-preservation suite...", flush=True)
    t_docs, t_questions, t_sha = load_table_suite(args.tables)
    tables_summary = run_track(
        t_docs, t_questions, models, settings, evidence_dir / "tables.jsonl", method="hybrid"
    )
    tables_summary["dataset"] = "Structured multi-page docs & Markdown/RST tables"
    tables_summary["suite_sha256"] = t_sha

    qasper_summary = None
    qasper_sha = None
    if args.qasper.exists():
        print(
            f"Running QASPER multi-page full-paper suite ({args.max_papers} papers)...", flush=True
        )
        q_docs, q_questions, qasper_sha = load_qasper_subset(
            args.qasper, max_papers=args.max_papers, min_words=2000, max_questions_per_paper=5
        )
        print(
            f"  loaded {len(q_docs)} papers ({sum(d.word_count for d in q_docs):,} words), "
            f"{len(q_questions)} human-annotated questions",
            flush=True,
        )
        qasper_summary = run_track(
            q_docs, q_questions, models, settings, evidence_dir / "qasper.jsonl", method="hybrid"
        )
        qasper_summary["dataset"] = "QASPER dev full-text multi-page papers"
        qasper_summary["archive_sha256"] = qasper_sha

    payload = {
        "benchmark": "Multi-page chunking, table preservation & parent-document expansion",
        "platform": platform.platform(),
        "model_backend": settings.model_backend,
        "encoder": models.fingerprint,
        "cpu_threads": settings.cpu_threads,
        "semantic_cache": False,
        "qasper": qasper_summary,
        "tables": tables_summary,
    }
    (evidence_dir / "manifest.json").write_text(json.dumps(payload, indent=2) + "\n")
    args.static_out.write_text(json.dumps(payload, indent=2) + "\n")
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
