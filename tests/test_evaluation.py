from pathlib import Path

from doculens.evaluation.metrics import aggregate, paired_bootstrap, retrieval_metrics
from doculens.evaluation.runner import load_dataset


def test_hit_and_evidence_recall_have_different_denominators():
    metrics = retrieval_metrics(["a", "a", "noise"], [{"a", "a-overlap"}, {"b"}], 5)
    assert (
        metrics["hit"] == 1
        and metrics["evidence_group_recall"] == 0.5
        and metrics["full_evidence"] == 0
    )
    assert metrics["mrr"] == 1
    missing = retrieval_metrics(["a"], [], 5)
    assert all(v is None for v in missing.values())
    assert retrieval_metrics(["noise"], [{"a"}], 5)["mrr"] == 0
    rows = [
        {
            "question_id": "q",
            "leakage_group": "g",
            "metrics": metrics,
            "timings": {"retrieval_total_ms": 1},
            "error": None,
        },
        {
            "question_id": "missing",
            "leakage_group": "other",
            "metrics": missing,
            "timings": {"retrieval_total_ms": 2},
            "error": None,
        },
    ]
    result = aggregate(rows)
    assert result["answerable"] == 1 and result["unanswerable"] == 1 and result["hit"] == 1
    interval = paired_bootstrap(rows, rows)
    assert (
        interval["mean_difference"] == 0
        and interval["ci95"] == [0, 0]
        and interval["independent_groups"] == 1
    )


def test_frozen_splits_and_provenance():
    path = Path("benchmarks/questions.jsonl")
    dev = load_dataset(path, "dev")
    test = load_dataset(path, "test")
    assert len(dev) == 60 and len(test) == 140
    assert {q["leakage_group"] for q in dev}.isdisjoint({q["leakage_group"] for q in test})
    assert sum(q["expected_status"] == "insufficient_evidence" for q in dev + test) == 55
    assert all(q["AI_generated"] and not q["human_reviewed"] for q in dev + test)
    assert any(q["track"] == "public" for q in test)


def test_reference_citations_deduplicate_and_require_full_spans():
    from types import SimpleNamespace

    from doculens.evaluation.answers import citation_metrics

    evidence = {
        "a": SimpleNamespace(version_id="v1", start=0, end=60),
        "b": SimpleNamespace(version_id="v1", start=45, end=100),
        "c": SimpleNamespace(version_id="old", start=0, end=100),
    }
    groups = [
        [{"resolved_version_id": "v1", "start": 0, "end": 100, "resolved_chunk_ids": ["a", "b"]}]
    ]
    answer = {"citations": [{"id": "a"}, {"id": "a"}, {"id": "c"}]}
    assert citation_metrics(answer, groups, evidence) == {
        "cited": 2,
        "matching": 1,
        "covered_groups": 0,
        "required_groups": 1,
    }
    answer["citations"].append({"id": "b"})
    assert citation_metrics(answer, groups, evidence)["covered_groups"] == 1
    assert citation_metrics({"citations": []}, groups, evidence)["covered_groups"] == 0


def test_judge_must_review_each_claim_exactly_once():
    import json

    import pytest

    from doculens.evaluation.answers import checked_review

    review = {
        "correctness": 2,
        "conditions_preserved": True,
        "citation_correctness": True,
        "citation_coverage": 1.0,
        "appropriate_abstention": False,
        "explanation": "Supported.",
    }
    for indices in ([0], [0, 0], [1, 2], [0, 1, 2]):
        review["claims"] = [{"claim_index": i, "label": "supported"} for i in indices]
        with pytest.raises(ValueError):
            checked_review(json.dumps(review), {"claims": [{}, {}]})
    review["claims"] = review["claims"][:2]
    assert checked_review(json.dumps(review), {"claims": [{}, {}]}) == review


def test_approvals_bound_to_question_and_gold(tmp_path):
    import json

    import pytest

    from doculens.evaluation.reviews import approved_questions, label_hash

    sample = load_dataset(Path("benchmarks/questions.jsonl"), "dev")
    path = tmp_path / "review.jsonl"
    record = {
        "question_id": sample[0]["id"],
        "reviewer": "test-only",
        "label_sha256": label_hash(sample[0]),
        "reviewed_on": "2026-12-30",
        "decision": "approve",
    }
    path.write_text(json.dumps(record) + "\n")
    assert approved_questions(sample, path) == sample[:1]
    with pytest.raises(ValueError, match="Stale"):
        approved_questions([{**sample[0], "gold_groups": []}], path)
    with pytest.raises(ValueError, match="out-of-split"):
        approved_questions(sample[1:], path)
    path.write_text(json.dumps({**record, "decision": "reject"}))
    with pytest.raises(ValueError, match="approved answerable"):
        approved_questions(sample, path)


def test_answer_summary_keeps_status_disagreement_and_failures_visible():
    from doculens.evaluation.answers import summarize_answers

    row = {
        "question_id": "missing",
        "expected_status": "insufficient_evidence",
        "status_matches": False,
        "judge_model": "test",
        "judge_error": None,
        "answer": {"claims": [{}], "status": "answered", "timings": {"generation_ms": 1}},
        "automated_review": {
            "correctness": 2,
            "conditions_preserved": True,
            "citation_correctness": True,
            "citation_coverage": 1,
        },
        "citation_metrics": {"cited": 1, "matching": 0, "required_groups": 0, "covered_groups": 0},
    }
    failed = {
        **row,
        "question_id": "failed",
        "expected_status": "answered",
        "answer": {"status": "invalid_generated_output", "timings": {}, "claims": []},
        "automated_review": None,
        "citation_metrics": {"cited": 0, "matching": 0, "required_groups": 1, "covered_groups": 0},
    }
    summary = summarize_answers([row, failed], True)
    assert summary["technical_failures"] == 1
    assert summary["judge_failures"] == 0
    assert summary["full_score_status_disagreements"] == ["missing"]
    assert summary["correct_with_expected_status"] == 0
    assert summary["reference_group_recall"] == 0 and summary["reference_citation_precision"] == 0


def test_published_measurements_match_per_question_evidence():
    import json
    from collections import defaultdict

    from doculens.evaluation.answers import evaluation_summary
    from doculens.evaluation.sample import select_questions
    from doculens.retrieval.search import METHODS

    evidence = Path("docs/evidence/adaptive")
    static = Path("src/doculens/web/static")
    for dataset, filename, count in [("sample", "retrieval", 140), ("scifact", "scifact", 300)]:
        study = json.loads((static / f"{dataset}.json").read_text())
        by_method = defaultdict(list)
        for line in (evidence / f"{filename}.jsonl").read_text().splitlines():
            row = json.loads(line)
            by_method[row["method"]].append(row)
        assert set(by_method) == set(METHODS)
        for method, rows in by_method.items():
            assert len(rows) == len({r["question_id"] for r in rows}) == count
            for key, value in aggregate(rows).items():
                assert abs(study["methods"][method][key] - value) < 1e-7
        assert (
            sum("reranking_ms" in r["timings"] for r in by_method["adaptive"])
            == study["adaptive_reranks"]
        )
        if dataset == "sample":
            answers = [
                json.loads(line)
                for line in (evidence.parent / "gemini/answers.jsonl").read_text().splitlines()
            ]
            assert [a["question_id"] for a in answers] == [
                q["id"] for q in select_questions("test", 80)
            ]
            assert all(r["answer"]["model"] != r["judge_model"] for r in answers)
            assert evaluation_summary(answers, True) == study["answers"]


def test_answer_selection_is_stable_and_really_crosses_documents():
    import pytest

    from doculens.evaluation.sample import select_questions

    for n in [1, 12, 75, 80, 100]:
        qs = select_questions("test", n)
        assert qs == select_questions("test", n)
        assert len({q["id"] for q in qs}) == len(qs) == n
        cross = [q for q in qs if q["type"] == "multi_document"]
        assert len(cross) == (20 if n >= 75 else 0)
        for q in cross:
            assert len({g[0]["source_key"] for g in q["gold_groups"]}) >= 2
    assert len(select_questions("dev", 60)) == 60
    with pytest.raises(ValueError):
        select_questions("test", 101)


def test_independent_review_rejects_shared_generator_and_blinds_routing(system):
    import json

    import pytest

    from doculens.evaluation.answers import JUDGE_MODEL, independent_judge, judge_answer
    from doculens.generation.provider import Completion

    settings, *_ = system
    with pytest.raises(ValueError):
        independent_judge(settings.model_copy(update={"provider_model": JUDGE_MODEL}))

    class Stub:
        def complete(self, messages, schema):
            assert "secret-model-name" not in json.dumps(messages)
            return Completion("{}", "secret-model-name", None, 1)

    with pytest.raises(ValueError, match="independent"):
        judge_answer(
            Stub(),
            dict(
                question="Anything?",
                reference_answer="",
                required_conditions=[],
                expected_status="insufficient_evidence",
            ),
            dict(
                model="secret-model-name",
                status="insufficient_evidence",
                claims=[],
                citations=[],
                missing_information=[],
            ),
        )


def test_multipage_pgvector_and_citation_audit_evidence_match_published_summaries():
    import json
    from collections import defaultdict

    static = Path("src/doculens/web/static")

    # 1. Multi-page chunking & table preservation consistency.
    mp = json.loads((static / "multipage.json").read_text())
    for track_key, filename in [("qasper", "qasper.jsonl"), ("tables", "tables.jsonl")]:
        rows_by_strat = defaultdict(list)
        for line in (Path("docs/evidence/multipage") / filename).read_text().splitlines():
            row = json.loads(line)
            rows_by_strat[row["strategy"]].append(row)
        assert set(rows_by_strat) == set(mp[track_key]["strategies"])
        for strat, rows in rows_by_strat.items():
            assert len(rows) == mp[track_key]["queries"]
            recomputed = aggregate(rows)
            published = mp[track_key]["strategies"][strat]
            for metric in ("hit", "mrr", "full_evidence", "latency_ms_p50", "latency_ms_p95"):
                assert abs(published[metric] - recomputed[metric]) < 1e-7

    # 2. PostgreSQL/pgvector HNSW & HTTP latency consistency.
    pg = json.loads((static / "pgvector.json").read_text())
    by_ef = defaultdict(list)
    for line in Path("docs/evidence/pgvector/hnsw_sweep.jsonl").read_text().splitlines():
        row = json.loads(line)
        by_ef[row["ef_search"]].append(row)
    for entry in pg["hnsw"]["ef_search_sweep"]:
        rows = by_ef[entry["ef_search"]]
        assert len(rows) == pg["hnsw"]["queries"]
        assert abs(entry["recall_at_5"] - sum(r["recall_at_5"] for r in rows) / len(rows)) < 1e-7
        assert abs(entry["recall_at_20"] - sum(r["recall_at_20"] for r in rows) / len(rows)) < 1e-7
    http_rows = defaultdict(list)
    for line in Path("docs/evidence/pgvector/http_search.jsonl").read_text().splitlines():
        row = json.loads(line)
        http_rows[row["method"]].append(row)
    assert set(http_rows) == set(pg["http"]["search"])
    for method, rows in http_rows.items():
        assert len(rows) == pg["http"]["search"][method]["queries"]

    # 3. Deterministic ONNX NLI citation audit & 30-case edge benchmark consistency.
    audit = json.loads((static / "citation_audit.json").read_text())
    edge_cases = [
        json.loads(line)
        for line in Path("benchmarks/citation_audit_30.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert len(edge_cases) == len({c["id"] for c in edge_cases}) == 30
    edge_rows = [
        json.loads(line)
        for line in Path("docs/evidence/citation-audit/edge_cases_nli.jsonl")
        .read_text()
        .splitlines()
        if line.strip()
    ]
    assert len(edge_rows) == audit["edge_cases_30"]["cases"] == 30
    assert (
        sum(r["correct"] for r in edge_rows) / len(edge_rows)
        == audit["edge_cases_30"]["rules_plus_nli"]["accuracy"]
    )
    gemini_rows = [
        json.loads(line)
        for line in Path("docs/evidence/citation-audit/gemini_nli.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert len(gemini_rows) == audit["gemini_80_audit"]["questions"] == 80
    total_claims = sum(r["claim_count"] for r in gemini_rows)
    assert total_claims == audit["gemini_80_audit"]["total_claims"]
