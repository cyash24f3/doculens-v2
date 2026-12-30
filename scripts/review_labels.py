"""Interactively audit original sample questions and reference passages."""

import argparse
from datetime import date
from pathlib import Path

from doculens.evaluation.reviews import Decision, label_hash
from doculens.evaluation.runner import ROOT, load_dataset


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=["dev", "test"], default="dev")
    parser.add_argument("--reviewer", required=True, help="Reviewer name or pseudonym")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    questions = load_dataset(ROOT / "benchmarks/questions.jsonl", args.split)
    path = args.output
    path.parent.mkdir(parents=True, exist_ok=True)
    reviewed = set()
    if path.exists():
        reviewed = {
            Decision.model_validate_json(line).question_id
            for line in path.read_text().splitlines()
            if line.strip()
        }
    print(
        "Check the expected status and every required evidence group against data/source_manifest.json. Skip when uncertain."
    )
    with path.open("a") as out:
        for q in questions:
            if q["id"] in reviewed:
                continue
            print(
                f"\n{q['id']} · {q['question']}\n{q['expected_status']} · {q['reference_answer']}"
            )
            for i, group in enumerate(q["gold_groups"], 1):
                for span in group:
                    print(
                        f"Group {i} · {span['source_key']} [{span['start']}, {span['end']})\n{span['text']}"
                    )
            action = input("approve / reject / quit / Enter to skip > ").strip()
            if action == "quit":
                break
            if action not in ("approve", "reject"):
                continue
            record = Decision(
                question_id=q["id"],
                label_sha256=label_hash(q),
                reviewer=args.reviewer,
                reviewed_on=date.today(),
                decision=action,
                note=input("Optional note > "),
            )
            print(record.model_dump_json(), file=out, flush=True)


if __name__ == "__main__":
    main()
