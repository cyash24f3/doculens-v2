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
        assert provider.providers[0].settings.provider_model == "gemini-3.8-flash"
        assert provider.providers[0].settings.provider_reasoning_effort == "low"
        assert "private-gemini-test-key" not in repr(settings)
        assert "private-gemini-test-key" not in json.dumps(settings.public_config())
        assert [p.settings.provider_model for p in provider.providers] == [
            "gemini-3.8-flash",
            "gemini-3.6-flash",
            "gemini-3.5-flash-lite",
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
        limited = client.post("/api/v1/answers", json={"question": "Returns"})
        assert limited.status_code == 429
        assert int(limited.headers["Retry-After"]) > 0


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
