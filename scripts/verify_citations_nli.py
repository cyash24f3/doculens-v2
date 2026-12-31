"""Run deterministic ONNX NLI citation verification over:
1. All 80 recorded Gemini answers in docs/evidence/gemini/answers.jsonl (cross-checking
   against the Qwen 3.5 9B automated judge and 92.1% reference span precision).
2. The frozen 30-case audited citation edge-case benchmark in benchmarks/citation_audit_30.jsonl.
"""

from __future__ import annotations

import argparse
import json
import platform
from pathlib import Path

from doculens.config import Settings
from doculens.evaluation.citation_audit import audit_gemini_answers, evaluate_edge_cases
from doculens.generation.nli import NliVerifier
from doculens.ingestion.parsing import sha


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--answers", type=Path, default=Path("docs/evidence/gemini/answers.jsonl"))
    parser.add_argument(
        "--edge-cases", type=Path, default=Path("benchmarks/citation_audit_30.jsonl")
    )
    parser.add_argument("--evidence-dir", type=Path, default=Path("docs/evidence/citation-audit"))
    parser.add_argument(
        "--static-out", type=Path, default=Path("src/doculens/web/static/citation_audit.json")
    )
    args = parser.parse_args()

    settings = Settings(_env_file=None, model_backend="onnx")
    verifier = NliVerifier(settings)
    verifier.initialize()

    args.evidence_dir.mkdir(parents=True, exist_ok=True)
    print(f"Auditing {args.answers} with deterministic NLI ({verifier.fingerprint})...", flush=True)
    gemini_summary, gemini_rows = audit_gemini_answers(args.answers, verifier)
    with (args.evidence_dir / "gemini_nli.jsonl").open("w", encoding="utf-8") as handle:
        for row in gemini_rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    print(f"Evaluating 30 audited citation edge cases ({args.edge_cases})...", flush=True)
    edge_summary, edge_rows = evaluate_edge_cases(args.edge_cases, verifier)
    with (args.evidence_dir / "edge_cases_nli.jsonl").open("w", encoding="utf-8") as handle:
        for row in edge_rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    payload = {
        "benchmark": "Deterministic NLI citation entailment & 30-case audited edge-case verification",
        "platform": platform.platform(),
        "nli_model": verifier.fingerprint,
        "entailment_threshold": verifier.threshold,
        "answers_sha256": sha(args.answers.read_bytes()),
        "edge_cases_sha256": sha(args.edge_cases.read_bytes()),
        "gemini_80_audit": gemini_summary,
        "edge_cases_30": edge_summary,
    }
    (args.evidence_dir / "manifest.json").write_text(json.dumps(payload, indent=2) + "\n")
    args.static_out.write_text(json.dumps(payload, indent=2) + "\n")
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
