import json
from dataclasses import replace

import httpx
import pytest

from doculens.errors import DomainError
from doculens.generation.context import assemble
from doculens.generation.contracts import Claim, Proposal, Quote
from doculens.generation.provider import CompatibleProvider, Completion
from doculens.generation.service import Answerer
from doculens.generation.validation import validate_citations
from doculens.retrieval.search import Hit


def proposal(cid, span="Returns are accepted for 30 days."):
    return Proposal(
        status="answered",
        claims=[
            Claim(
                text="Returns are accepted for 30 days.",
                evidence_ids=[cid],
                quotes=[Quote(evidence_id=cid, span=span)],
            )
        ],
        missing_information=[],
    )


def test_context_budget_overlap_and_diversity(system, ingest):
    settings, repo, _, _, _ = system
    ingest("# Returns\n\nReturns are accepted for 30 days.")
    ingest("# Shipping\n\nShipping takes 5 days.", title="Shipping")
    a, b = repo.snapshot("sample").evidence
    same = replace(a, id="duplicate-overlap")
    hits = [Hit(a, 1, "bm25", 1), Hit(same, 0.9, "bm25", 2), Hit(b, 0.8, "bm25", 3)]
    context = assemble("What are the policies?", hits, settings)
    assert len(context.evidence) == 2
    assert any(r["reason"] == "overlap" for r in context.excluded)
    assert context.input_tokens_estimate + settings.answer_tokens <= settings.context_tokens
    huge = replace(a, text=" ".join(["multisyllabic-word"] * 2000), end=100000)
    context = assemble(
        "What are the policies?", [Hit(huge, 1, "bm25", 1), Hit(b, 0.8, "bm25", 2)], settings
    )
    assert any(r["reason"] == "token_budget" for r in context.excluded)
    assert b in context.evidence


def test_context_keeps_multiple_required_sections_from_one_document(system, ingest):
    settings, repo, _, _, retriever = system
    ingest(
        "# Policy\n\n## Deadline\nReturns take 30 days.\n\n## Conditions\nReturns require a receipt.\n\n## Exceptions\nReturns exclude custom products."
    )
    search = retriever.search(repo.snapshot("sample"), "Returns", "bm25", 20)
    context = assemble("What are the return rules?", search.hits, settings)
    sections = {e.section for e in context.evidence}
    assert {"Deadline", "Conditions", "Exceptions"} <= sections


def test_missing_source_condition_is_repaired_even_with_a_valid_citation(system, ingest):
    settings, repo, _, _, retriever = system
    passage = "Opened products may be returned within 30 days, provided all accessories and proof of purchase are included."
    ingest(passage)
    search = retriever.search(repo.snapshot("sample"), "opened products return", "bm25", 5)
    cid = search.hits[0].evidence.id

    class Sequence:
        calls = 0

        def complete(self, messages):
            self.calls += 1
            text = "You can return the product within 30 days."
            if self.calls == 2:
                assert "qualification was omitted" in messages[-1]["content"]
                text += " All accessories and proof of purchase are included."
            return Completion(
                Proposal(
                    status="answered",
                    claims=[
                        Claim(
                            text=text,
                            evidence_ids=[cid],
                            quotes=[Quote(evidence_id=cid, span=passage)],
                        )
                    ],
                    missing_information=[],
                ).model_dump_json(),
                "test-provider",
                None,
                1,
            )

    provider = Sequence()
    answer, trace = Answerer(settings, provider).answer(
        "Can I return an opened product?", search, "condition-repair"
    )
    assert provider.calls == 2
    assert answer["status"] == "answered"
    assert "proof of purchase" in answer["answer"]
    assert trace["validation_failures"][0]["code"] == "invalid_generated_output"


def test_ids_quotes_and_claim_structure(system, ingest):
    settings, repo, _, _, retriever = system
    ingest("Returns are accepted for 30 days.")
    result = retriever.search(repo.snapshot("sample"), "Returns", "bm25", 5)
    context = assemble("Returns", result.hits, settings)
    cid = context.evidence[0].id
    assert validate_citations(proposal(cid, "Returns are accepted\nfor 30 days."), context)
    for p in [
        proposal("invented"),
        proposal(cid, "Returns are accepted for 300 days."),
        Proposal(status="answered", claims=[], missing_information=[]),
        Proposal(
            status="answered",
            claims=[Claim(text="Unsupported", evidence_ids=[], quotes=[])],
            missing_information=[],
        ),
        Proposal(
            status="conflicting_evidence", claims=proposal(cid).claims, missing_information=[]
        ),
    ]:
        with pytest.raises(DomainError):
            validate_citations(p, context)


class Stub:
    def __init__(self, output):
        self.output = output
        self.calls = 0

    def complete(self, messages):
        self.calls += 1
        if isinstance(self.output, Exception):
            raise self.output
        return Completion(
            self.output, "test-provider", {"prompt_tokens": 1, "completion_tokens": 1}, 1
        )


@pytest.mark.parametrize(
    "output,expected",
    [
        ("not json", "invalid_generated_output"),
        ('{"status":"answered","claims":[],"missing_information":[]}', "invalid_generated_output"),
        ("x" * 25000, "invalid_generated_output"),
        (DomainError("provider_unavailable", "Timeout", 503), "provider_unavailable"),
        (
            '{"status":"insufficient_evidence","claims":[],"missing_information":["No delivery guarantee is specified."]}',
            "insufficient_evidence",
        ),
    ],
)
def test_invalid_output_and_provider_failures(system, ingest, output, expected):
    settings, repo, _, _, retriever = system
    ingest("Returns are accepted for 30 days.")
    result = retriever.search(repo.snapshot("sample"), "Returns", "bm25", 5)
    stub = Stub(output)
    answer, trace = Answerer(settings, stub).answer("Returns", result, "request")
    assert answer["status"] == expected
    assert stub.calls <= 2
    if expected == "invalid_generated_output":
        assert trace["validation_failures"]
    if expected == "provider_unavailable":
        assert stub.calls == 1 and answer["usage"] is None


def test_supported_conflict_and_empty_evidence(system, ingest):
    settings, repo, _, _, retriever = system
    ingest("Returns are accepted for 30 days.")
    ingest("Returns are accepted for 14 days.", title="Other")
    search = retriever.search(repo.snapshot("sample"), "Returns", "bm25", 5)
    ids = [h.evidence.id for h in search.hits]
    answer, _ = Answerer(
        settings, Stub(proposal(ids[0], search.hits[0].evidence.text).model_dump_json())
    ).answer("Returns", search, "req")
    assert answer["status"] == "answered" and answer["structural_validation"] == "passed"
    conflict = Proposal(
        status="conflicting_evidence",
        claims=[Claim(text="Policies disagree.", evidence_ids=ids, quotes=[])],
        missing_information=[],
    )
    answer, _ = Answerer(settings, Stub(conflict.model_dump_json())).answer(
        "Returns", search, "req"
    )
    assert answer["status"] == "conflicting_evidence" and len(answer["citations"]) == 2
    empty = retriever.search(repo.snapshot("private"), "Returns", "bm25", 5)
    stub = Stub("not json")
    answer, _ = Answerer(settings, stub).answer("Returns", empty, "req")
    assert answer["status"] == "insufficient_evidence" and stub.calls == 0


def test_repair_identifies_missing_conflict_citations_without_echoing_output(system, ingest):
    settings, repo, _, _, retriever = system
    ingest("Warranty lasts 12 months.")
    ingest("Warranty lasts 24 months.", title="Other")
    search = retriever.search(repo.snapshot("sample"), "Warranty", "bm25", 5)
    ids = [hit.evidence.id for hit in search.hits]
    valid = Proposal(
        status="conflicting_evidence",
        claims=[Claim(text="The policies disagree.", evidence_ids=ids, quotes=[])],
        missing_information=[],
    )

    class Sequence:
        messages = []

        def complete(self, messages):
            self.messages.append(messages)
            text = (
                '{"status":"conflicting_evidence","claims":[],"missing_information":["UNTRUSTED_OUTPUT_SENTINEL"]}'
                if len(self.messages) == 1
                else valid.model_dump_json()
            )
            return Completion(text, "test-model", None, 1)

    provider = Sequence()
    answer, trace = Answerer(settings, provider).answer("Warranty", search, "repair-test")
    assert answer["status"] == "conflicting_evidence" and len(answer["citations"]) == 2
    assert len(provider.messages) == 2
    repair = provider.messages[1][-1]["content"]
    assert "at least two passages" in repair and "UNTRUSTED_OUTPUT_SENTINEL" not in repair
    assert trace["repair_input_tokens_estimate"] + settings.answer_tokens <= settings.context_tokens

    # A context with no room for feedback must not cause a second provider call.
    tight = settings.model_copy(
        update={
            "context_tokens": trace["context_input_tokens_estimate"] + settings.answer_tokens + 1
        }
    )
    provider = Sequence()
    provider.messages = []
    answer, trace = Answerer(tight, provider).answer("Warranty", search, "tight-budget")
    assert answer["status"] == "invalid_generated_output" and len(provider.messages) == 1
    assert trace["repair_skipped"] == "context_budget"


def test_real_http_adapter_envelope_retry_timeout_and_bounds(system):
    settings, *_ = system
    settings = settings.model_copy(
        update={
            "provider_url": "https://example.test/v1",
            "provider_model": "fixture-http",
            "provider_api_key": "test-placeholder",
            "provider_retries": 1,
        }
    )
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "model": "fixture-http",
                "choices": [{"message": {"content": "{}"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1},
            },
        )

    provider = CompatibleProvider(settings, httpx.MockTransport(handler))
    result = provider.complete([{"role": "user", "content": "JSON please"}])
    assert result.attempts == 2 and result.usage["prompt_tokens"] == 5
    assert calls[0]["response_format"]["json_schema"]["strict"] is True
    assert calls[0]["max_tokens"] == settings.answer_tokens
    provider.close()
    for handler, code in [
        (lambda _: httpx.Response(200, content=b"x" * 70000), "invalid_generated_output"),
        (lambda _: httpx.Response(401), "provider_unavailable"),
        (lambda _: httpx.Response(200, json={"choices": []}), "invalid_generated_output"),
    ]:
        with pytest.raises(DomainError) as caught:
            provider = CompatibleProvider(settings, httpx.MockTransport(handler))
            provider.complete([])
        assert caught.value.code == code
        provider.close()

    def timeout(request):
        raise httpx.ReadTimeout("test timeout", request=request)

    provider = CompatibleProvider(settings, httpx.MockTransport(timeout))
    with pytest.raises(DomainError) as caught:
        provider.complete([])
    assert caught.value.code == "provider_unavailable"
    provider.close()


def test_local_prompt_only_mode_keeps_typed_validation(system, ingest):
    settings, repo, _, _, retriever = system
    ingest("Orders require a receipt.")
    search = retriever.search(repo.snapshot("sample"), "orders", "adaptive")
    local = settings.model_copy(
        update={
            "provider_structured_output": False,
            "provider_reasoning_effort": "none",
            "generation_mode": "provider",
        }
    )

    def respond(request):
        payload = json.loads(request.content)
        assert "response_format" not in payload
        assert "JSON output schema" in payload["messages"][0]["content"]
        assert payload["reasoning_effort"] == "none"
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    provider = CompatibleProvider(local, httpx.MockTransport(respond))
    try:
        answer, _ = Answerer(local, provider).answer("orders", search, "id")
        assert answer["status"] == "invalid_generated_output"
    finally:
        provider.close()


def test_claim_support_requires_every_quote_and_preserves_time_units():
    from doculens.generation.validation import validate_support

    p = proposal("a")
    validate_support(p, "When can I return a product?")
    for text in ["Returns are accepted for 31 days.", "Returns are accepted for 30 months."]:
        changed = proposal("a")
        changed.claims[0].text = text
        with pytest.raises(DomainError, match="numeric"):
            validate_support(changed, "When can I return a product?")
    p.claims[0].evidence_ids.append("b")
    with pytest.raises(DomainError, match="verbatim"):
        validate_support(p, "When can I return a product?")


def test_unrelated_schedules_cannot_supply_an_identity_or_guarantee():
    from doculens.generation.validation import validate_support

    text = "The team has no weekend coverage."
    p = proposal("a", text)
    p.claims[0].text = text
    for question in [
        "Who is the named engineer on Sunday?",
        "Is a fix guaranteed within two hours?",
    ]:
        with pytest.raises(DomainError):
            validate_support(p, question)
    p.status = "insufficient_evidence"
    p.claims = []
    validate_support(p, "Is a fix guaranteed within two hours?")


def test_deterministic_nli_verifier_and_answerer_trace(system, ingest):
    from doculens.generation.nli import NliVerifier

    settings, repo, _, _, retriever = system
    verifier = NliVerifier(settings)
    scores = verifier.score_pairs(
        [
            ("Returns are accepted within 30 days.", "Returns are accepted within 30 days."),
            ("Returns are accepted within 30 days.", "Returns are never accepted within 30 days."),
            ("Returns are accepted within 30 days.", "Delivery to Mars costs five credits."),
        ]
    )
    assert scores[0].label == "entailment" and scores[0].passed
    assert scores[1].label == "contradiction" and not scores[1].passed
    assert scores[2].label == "neutral" and not scores[2].passed

    ingest("Returns are accepted for 30 days.")
    search = retriever.search(repo.snapshot("sample"), "Returns", "bm25", 5)
    ids = [h.evidence.id for h in search.hits]
    nli_settings = settings.model_copy(update={"nli_verification_enabled": True})
    answer, trace = Answerer(
        nli_settings,
        Stub(proposal(ids[0], search.hits[0].evidence.text).model_dump_json()),
    ).answer("Returns", search, "nli-req")
    assert answer["status"] == "answered"
    assert "nli_verification_ms" in answer["timings"]
    assert trace["nli_verification"]["all_supported"] is True
    assert len(trace["nli_verification"]["claims"]) == 1
