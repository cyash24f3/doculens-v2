"""Deterministic citation entailment audit & 30-case edge-case verification harness."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from doculens.errors import DomainError
from doculens.generation.contracts import Claim, Proposal, Quote
from doculens.generation.nli import NliVerifier
from doculens.generation.validation import validate_qualifications, validate_support
from doculens.storage.repository import Evidence


def _dummy_evidence(eid: str, text: str) -> Evidence:
    return Evidence(
        id=eid,
        document_id="doc",
        version_id="ver",
        title="Audit Passage",
        version="1",
        effective_date=None,
        source_kind="markdown",
        source_locator=None,
        text=text,
        section=None,
        page_start=None,
        page_end=None,
        start=0,
        end=len(text),
        ordinal=0,
        token_count=len(text.split()),
        content_sha256="0" * 64,
        embedding_fingerprint="audit",
        embedding=[0.0],
    )


class _DummyContext:
    def __init__(self, evidence: tuple[Evidence, ...]):
        self.evidence = evidence


def check_deterministic_rules(case: dict) -> tuple[bool, str | None]:
    """Run FolioLens's deterministic quote, numeric/unit, and qualification validators."""
    quote_span = case.get("quote") or case["premise"]
    ev = _dummy_evidence("p1", case["premise"])
    proposal = Proposal(
        status=case.get("status", "answered"),
        claims=[
            Claim(
                text=case["claim"],
                evidence_ids=["p1"],
                quotes=[Quote(evidence_id="p1", span=quote_span)],
            )
        ],
        missing_information=[],
    )
    try:
        validate_support(proposal, case["question"])
        validate_qualifications(proposal, _DummyContext((ev,)))
        return True, None
    except DomainError as exc:
        return False, exc.message


def evaluate_edge_cases(cases_path: Path, verifier: NliVerifier) -> tuple[dict, list[dict]]:
    """Evaluate combined deterministic rules + NLI entailment on the 30-case audited edge suite."""
    cases = [
        json.loads(line)
        for line in cases_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    pairs = [(c["premise"], c["claim"]) for c in cases]
    nli_scores = verifier.score_pairs(pairs)

    rows: list[dict] = []
    tp = fp = tn = fn = 0
    nli_only_tp = nli_only_fp = nli_only_tn = nli_only_fn = 0
    by_category: dict[str, Counter] = {}

    for case, score in zip(cases, nli_scores, strict=True):
        rules_ok, rule_reason = check_deterministic_rules(case)
        nli_ok = score.passed
        combined_ok = rules_ok and nli_ok
        expected = bool(case["expected_supported"])

        # Combined (rules + NLI) confusion matrix where positive = supported citation.
        if expected and combined_ok:
            tp += 1
        elif not expected and combined_ok:
            fp += 1
        elif not expected and not combined_ok:
            tn += 1
        else:
            fn += 1

        if expected and nli_ok:
            nli_only_tp += 1
        elif not expected and nli_ok:
            nli_only_fp += 1
        elif not expected and not nli_ok:
            nli_only_tn += 1
        else:
            nli_only_fn += 1

        cat = case["category"]
        bucket = by_category.setdefault(cat, Counter())
        bucket["total"] += 1
        if combined_ok == expected:
            bucket["correct"] += 1
        if not expected and not combined_ok:
            bucket["caught_unsupported"] += 1

        rows.append(
            {
                "id": case["id"],
                "category": cat,
                "expected_supported": expected,
                "rules_passed": rules_ok,
                "rule_reason": rule_reason,
                "nli": score.as_dict(),
                "combined_supported": combined_ok,
                "correct": combined_ok == expected,
                "rationale": case["rationale"],
            }
        )

    def metrics_from_cm(t_p: int, f_p: int, t_n: int, f_n: int) -> dict:
        prec = t_p / (t_p + f_p) if (t_p + f_p) else 0.0
        rec = t_p / (t_p + f_n) if (t_p + f_n) else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
        acc = (t_p + t_n) / max(1, t_p + f_p + t_n + f_n)
        unsupported_catch = t_n / (t_n + f_p) if (t_n + f_p) else 0.0
        return {
            "tp": t_p,
            "fp": f_p,
            "tn": t_n,
            "fn": f_n,
            "accuracy": acc,
            "precision": prec,
            "recall": rec,
            "f1": f1,
            "unsupported_rejection_rate": unsupported_catch,
        }

    summary = {
        "cases": len(cases),
        "expected_supported": sum(1 for c in cases if c["expected_supported"]),
        "expected_unsupported": sum(1 for c in cases if not c["expected_supported"]),
        "nli_model": verifier.fingerprint,
        "entailment_threshold": verifier.threshold,
        "nli_only": metrics_from_cm(nli_only_tp, nli_only_fp, nli_only_tn, nli_only_fn),
        "rules_plus_nli": metrics_from_cm(tp, fp, tn, fn),
        "by_category": {k: dict(v) for k, v in sorted(by_category.items())},
    }
    return summary, rows


def audit_gemini_answers(answers_path: Path, verifier: NliVerifier) -> tuple[dict, list[dict]]:
    """Run deterministic NLI verification across all recorded claims in the 80-answer Gemini study."""
    records = [
        json.loads(line)
        for line in answers_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    rows: list[dict] = []
    total_claims = 0
    nli_supported_claims = 0
    nli_neutral_claims = 0
    nli_contradicted_claims = 0
    agree_both_supported = 0
    agree_both_unsupported = 0
    judge_yes_nli_no = 0
    judge_no_nli_yes = 0
    answer_all_nli_supported = 0
    answers_with_claims = 0
    total_nli_ms = 0.0
    flagged_disagreements: list[dict] = []

    for rec in records:
        ans = rec["answer"]
        claims = ans.get("claims", [])
        passages = {c["id"]: c["text"] for c in ans.get("citations", [])}
        judge_labels = {
            c["claim_index"]: c["label"]
            for c in (rec.get("automated_review") or {}).get("claims", [])
        }
        claim_reports, elapsed_ms = verifier.verify_claims(claims, passages)
        total_nli_ms += elapsed_ms
        if claims:
            answers_with_claims += 1
            if all(r["supported"] for r in claim_reports):
                answer_all_nli_supported += 1

        enriched_claims = []
        for report, claim_obj in zip(claim_reports, claims, strict=True):
            total_claims += 1
            idx = report["claim_index"]
            j_label = judge_labels.get(idx)
            j_supported = j_label == "supported"
            n_supported = report["supported"]
            p_lbl = report["passage_nli"]["label"]
            q_lbl = report["quote_nli"]["label"]
            if n_supported:
                nli_supported_claims += 1
            elif p_lbl == "contradiction" or q_lbl == "contradiction":
                nli_contradicted_claims += 1
            else:
                nli_neutral_claims += 1

            if j_label is not None:
                if j_supported and n_supported:
                    agree_both_supported += 1
                elif not j_supported and not n_supported:
                    agree_both_unsupported += 1
                elif j_supported and not n_supported:
                    judge_yes_nli_no += 1
                    flagged_disagreements.append(
                        {
                            "question_id": rec["question_id"],
                            "claim_index": idx,
                            "claim": claim_obj["text"],
                            "judge_label": j_label,
                            "passage_nli": report["passage_nli"],
                            "quote_nli": report["quote_nli"],
                            "kind": "judge_supported_nli_flagged",
                        }
                    )
                else:
                    judge_no_nli_yes += 1
                    flagged_disagreements.append(
                        {
                            "question_id": rec["question_id"],
                            "claim_index": idx,
                            "claim": claim_obj["text"],
                            "judge_label": j_label,
                            "passage_nli": report["passage_nli"],
                            "quote_nli": report["quote_nli"],
                            "kind": "judge_flagged_nli_supported",
                        }
                    )
            enriched_claims.append({**report, "judge_label": j_label})

        rows.append(
            {
                "question_id": rec["question_id"],
                "expected_status": rec["expected_status"],
                "observed_status": ans["status"],
                "claim_count": len(claims),
                "all_claims_nli_supported": all(r["supported"] for r in claim_reports)
                if claims
                else None,
                "nli_ms": elapsed_ms,
                "claims": enriched_claims,
            }
        )

    compared = agree_both_supported + agree_both_unsupported + judge_yes_nli_no + judge_no_nli_yes
    summary = {
        "questions": len(records),
        "answers_with_claims": answers_with_claims,
        "total_claims": total_claims,
        "nli_model": verifier.fingerprint,
        "entailment_threshold": verifier.threshold,
        "nli_supported_claims": nli_supported_claims,
        "nli_claim_entailment_rate": nli_supported_claims / max(1, total_claims),
        "nli_neutral_claims": nli_neutral_claims,
        "nli_contradicted_claims": nli_contradicted_claims,
        "answers_all_claims_nli_supported": answer_all_nli_supported,
        "answers_all_claims_nli_rate": answer_all_nli_supported / max(1, answers_with_claims),
        "mean_nli_ms_per_claim": total_nli_ms / max(1, total_claims),
        "judge_vs_nli_agreement": {
            "compared_claims": compared,
            "agree_both_supported": agree_both_supported,
            "agree_both_unsupported": agree_both_unsupported,
            "judge_yes_nli_no": judge_yes_nli_no,
            "judge_no_nli_yes": judge_no_nli_yes,
            "agreement_rate": (agree_both_supported + agree_both_unsupported) / max(1, compared),
        },
        "disagreements": flagged_disagreements,
    }
    return summary, rows
