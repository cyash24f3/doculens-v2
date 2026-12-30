"""Collect explicit decisions on frozen relevance labels without editing the split."""

import json
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from doculens.ingestion.parsing import sha


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question_id: str
    label_sha256: str
    reviewer: str = Field(min_length=1)
    reviewed_on: date
    decision: Literal["approve", "reject"]
    note: str = ""


def label_hash(question: dict) -> str:
    return sha(json.dumps(question, sort_keys=True, ensure_ascii=False))


def approved_questions(questions: list[dict], path: Path) -> list[dict]:
    by_id = {q["id"]: q for q in questions}
    approved = set()
    seen = set()
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        review = Decision.model_validate_json(line)
        key = review.question_id
        if key in seen or key not in by_id:
            raise ValueError(f"Duplicate or out-of-split review: {key}")
        if review.label_sha256 != label_hash(by_id[key]):
            raise ValueError(f"Stale relevance review: {key}")
        seen.add(key)
        if review.decision == "approve":
            approved.add(key)
    subset = [q for q in questions if q["id"] in approved]
    if not any(q["gold_groups"] for q in subset):
        raise ValueError("At least one approved answerable question is required")
    return subset
