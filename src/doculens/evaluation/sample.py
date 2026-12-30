"""Freeze sample selection before calling any models."""

import json
from collections import defaultdict

import numpy as np

from doculens.evaluation.runner import ROOT, load_dataset

CROSS_FILE = ROOT / "benchmarks/cross_document.json"


def cross_document(questions):
    by_id = {q["id"]: q for q in questions}
    result = []
    for i, (left, right, question) in enumerate(json.loads(CROSS_FILE.read_text())):
        sources = [by_id[left], by_id[right]]
        groups = [group for q in sources for group in q["gold_groups"]]
        if len({span["source_key"] for group in groups for span in group}) < 2:
            raise ValueError("A cross-document question needs two sources")
        result.append(
            {
                "id": f"cross-{i:02d}",
                "question": question,
                "expected_status": "answered",
                "track": "composed",
                "type": "multi_document",
                "reference_answer": " ".join(q["reference_answer"] for q in sources),
                "required_conditions": [c for q in sources for c in q["required_conditions"]],
                "gold_groups": groups,
            }
        )
    return result


def select_questions(split, count):
    questions = load_dataset(ROOT / "benchmarks/questions.jsonl", split)
    if not 1 <= count <= min(100, len(questions)):
        raise ValueError("Choose 1–100 questions within the selected split")
    rng = np.random.default_rng(42)
    strata = defaultdict(list)
    for q in questions:
        strata[(q["track"], q["type"], q["expected_status"])].append(q)
    # Preserve the original twelve for a paired comparison.
    chosen = []
    for key in sorted(strata):
        group = strata[key]
        chosen.append(group[int(rng.integers(len(group)))])
    rest = [q for q in questions if q not in chosen]
    chosen.extend(
        rest[int(i)] for i in rng.choice(len(rest), size=max(0, 12 - len(chosen)), replace=False)
    )
    extra = cross_document(questions) if split == "test" and count >= 75 else []
    pool = [q for q in questions if q not in chosen]
    rng.shuffle(pool)
    chosen.extend(pool[: max(0, count - len(extra) - len(chosen))])
    selected = chosen[:count] + extra
    if extra:
        rng.shuffle(selected)
    return selected
