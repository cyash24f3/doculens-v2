import json
import time

import httpx
from fastapi.testclient import TestClient

from doculens.api.app import create_app
from doculens.config import Settings
from doculens.generation.provider import (
    CompatibleProvider,
    GeminiProvider,
    ProviderChain,
    configured_provider,
)


def test_gemini_configuration_and_secret_redaction():
    settings = Settings(
        _env_file=None, GEMINI_API_KEY="private-gemini-test-key", generation_mode="provider"
    )
    provider = configured_provider(settings)
    try:
        assert provider.providers[0].settings.provider_model == "gemini-3.5-flash-lite"
        assert provider.providers[0].settings.provider_reasoning_effort == "low"
        assert "private-gemini-test-key" not in repr(settings)
        assert "private-gemini-test-key" not in json.dumps(settings.public_config())
        assert [p.settings.provider_model for p in provider.providers] == [
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-3.6-flash",
        ]
    finally:
        provider.close()


def test_gemini_native_request_and_response_contract(system):
    settings, *_ = system
    settings = settings.model_copy(
        update={"provider_model": "gemini-3.8-flash", "provider_api_key": "test-key"}
    )
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        assert request.headers["x-goog-api-key"] == "test-key"
        assert request.url.path.endswith(":generateContent")
        return httpx.Response(
            200,
            json={
                "modelVersion": "gemini-3.8-flash",
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"thought": True, "text": "internal"},
                                {
                                    "text": '{"status":"insufficient_evidence","claims":[],"missing_information":[]}'
                                },
                            ]
                        },
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 30,
                    "candidatesTokenCount": 10,
                    "totalTokenCount": 40,
                },
            },
        )

    provider = GeminiProvider(settings, httpx.MockTransport(handler))
    try:
        completion = provider.complete(
            [
                {"role": "system", "content": "Follow the schema"},
                {"role": "user", "content": "Question with evidence"},
            ]
        )
        assert calls[0]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "LOW"
        assert calls[0]["generationConfig"]["responseMimeType"] == "application/json"
        assert calls[0]["systemInstruction"]["parts"][0]["text"] == "Follow the schema"
        assert "internal" not in completion.text
        assert completion.usage["prompt_tokens"] == 30
    finally:
        provider.close()


def test_exhausted_provider_is_not_retried_during_cooldown(system):
    settings, *_ = system
    calls = []

    def limited(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "3600"}, json={"error": {}})

    primary = CompatibleProvider(settings, httpx.MockTransport(limited))
    fallback = CompatibleProvider(
        settings,
        httpx.MockTransport(
            lambda _: httpx.Response(
                200, json={"model": "fallback", "choices": [{"message": {"content": "{}"}}]}
            )
        ),
    )
    chain = ProviderChain([primary, fallback])
    try:
        assert chain.complete([]).model == "fallback"
        assert chain.complete([]).model == "fallback"
        assert len(calls) == 1
    finally:
        chain.close()


def test_provider_fallback_on_authentication_or_capacity_failure(system):
    settings, *_ = system
    settings = settings.model_copy(
        update={"provider_retries": 0, "provider_model": "test", "provider_api_key": "secret"}
    )
    for code in [401, 429, 503]:
        primary = CompatibleProvider(
            settings, httpx.MockTransport(lambda _, status=code: httpx.Response(status))
        )
        fallback = CompatibleProvider(
            settings,
            httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    json={
                        "model": "working-fallback",
                        "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
                    },
                )
            ),
        )
        chain = ProviderChain([primary, fallback])
        try:
            result = chain.complete([{"role": "user", "content": "Question"}])
            assert result.model == "working-fallback"
            assert chain.diagnostics()[0]["status"] == "unavailable"
            assert chain.diagnostics()[1]["status"] == "available"
        finally:
            chain.close()


def test_invalid_questions_do_not_consume_public_answer_quota(system, ingest):
    settings, repo, models, _, _ = system
    ingest("Returns require a receipt.")
    settings = settings.model_copy(
        update={
            "generation_mode": "provider",
            "provider_model": "test",
            "provider_api_key": "not-a-real-key",
            "public_provider_enabled": True,
            "public_answers_per_day": 1,
            "admin_token": "",
        }
    )

    class AnswererStub:
        provider = None

        def answer(self, question, search, request_id):
            return {
                "request_id": request_id,
                "corpus_revision": search.snapshot.revision,
                "corpus_manifest": search.snapshot.manifest,
                "method": "hybrid",
                "generation_mode": "provider",
                "model": "test",
                "status": "insufficient_evidence",
                "answer": "Missing information",
                "claims": [],
                "citations": [],
                "missing_information": [],
                "timings": {},
                "usage": None,
                "structural_validation": "passed",
            }, {}

    with TestClient(create_app(settings, repo.db, models, AnswererStub())) as client:
        invalid = client.post("/api/v1/answers", json={"question": "a " * 255})
        assert invalid.status_code == 400
        assert (
            client.post(
                "/api/v1/answers", json={"question": "Returns", "document_ids": ["missing"]}
            ).status_code
            == 404
        )
        assert client.post("/api/v1/answers", json={"question": "Returns"}).status_code == 200
        limited = client.post("/api/v1/answers", json={"question": "Returns require what?"})
        assert limited.status_code == 200
        data = limited.json()
        assert data["status"] == "sources_only" and data["fallback_reason"] == "public_answer_quota"
        assert data["passages"][0]["text"] == "Returns require a receipt."
        assert data["retry_after_seconds"] > 0 and data["citations"] == [] and data["claims"] == []
        assert client.post("/api/v1/answers", json={"question": "Returns"}).json()["answer_cached"]


def test_embedded_worker_processes_uploads_and_stops_on_shutdown(system):
    settings, repo, models, _, _ = system
    settings = settings.model_copy(update={"embedded_worker": True})
    with TestClient(create_app(settings, repo.db, models)) as client:
        assert client.head("/").status_code == 200
        response = client.post(
            "/api/v1/documents",
            headers={"Authorization": f"Bearer {settings.admin_token}"},
            data={"title": "Worker test", "corpus": "sample"},
            files={"file": ("policy.txt", b"Returns take 30 days.", "text/plain")},
        )
        assert response.status_code == 202
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = repo.job("sample", response.json()["job_id"])
            if job["state"] == "completed":
                break
            time.sleep(0.05)
        assert job["state"] == "completed"
        assert client.get("/api/v1/readiness").json()["embedded_worker"] is True


def test_public_provider_cooldown_serves_real_passages_and_reuses_no_errors(system, ingest):
    from doculens.generation.service import Answerer

    settings, repo, models, _, _ = system
    ingest("Returns require a receipt.")
    settings = settings.model_copy(
        update={
            "generation_mode": "provider",
            "public_provider_enabled": True,
            "provider_model": "test",
            "provider_api_key": "fake",
            "provider_retries": 0,
        }
    )
    calls = []

    def limited(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "600"}, text="Slow down")

    provider = CompatibleProvider(settings, httpx.MockTransport(limited))
    with TestClient(
        create_app(settings, repo.db, models, Answerer(settings, ProviderChain([provider])))
    ) as client:
        for _ in range(3):
            result = client.post("/api/v1/answers", json={"question": "What do returns require?"})
            assert result.status_code == 200
            answer = result.json()
            assert answer["status"] == "sources_only" and not answer["answer_cached"]
            assert answer["fallback_reason"] == "provider_unavailable"
            assert answer["passages"][0]["text"] == "Returns require a receipt."
            assert not answer["claims"] and not answer["citations"]
        assert len(calls) == 1 and provider.blocked_until > time.monotonic() + 590


def test_burst_returns_sources_without_duplicating_generation(system, ingest):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from doculens.generation.provider import Completion
    from doculens.generation.service import Answerer

    settings, repo, models, _, _ = system
    ingest("Receipts are required.")
    settings = settings.model_copy(
        update={
            "generation_mode": "provider",
            "public_provider_enabled": True,
            "provider_concurrency": 1,
        }
    )
    started, release = threading.Event(), threading.Event()

    class Slow:
        calls = 0

        def complete(self, messages):
            self.calls += 1
            started.set()
            assert release.wait(10)
            return Completion(
                '{"status":"insufficient_evidence","claims":[],"missing_information":[]}',
                "stub",
                None,
                1,
            )

    stub = Slow()
    with (
        TestClient(create_app(settings, repo.db, models, Answerer(settings, stub))) as client,
        ThreadPoolExecutor(2) as pool,
    ):
        q = {"question": "Which receipts?"}
        first = pool.submit(client.post, "/api/v1/answers", json=q)
        try:
            assert started.wait(5)
            for body in (q, {"question": "Other receipts?"}):
                result = client.post("/api/v1/answers", json=body)
                assert result.status_code == 200 and result.json()["fallback_reason"] == "busy"
                assert result.json()["passages"]
        finally:
            release.set()
        assert first.result().status_code == 200 and stub.calls == 1
