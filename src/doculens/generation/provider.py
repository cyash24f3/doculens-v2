import json
import threading
import time
from dataclasses import dataclass

import httpx

from doculens.errors import DomainError
from doculens.generation.contracts import Proposal


@dataclass(frozen=True)
class Completion:
    text: str
    model: str
    usage: dict | None
    attempts: int


class CompatibleProvider:
    def __init__(self, settings, transport=None):
        self.settings = settings
        self.client = httpx.Client(
            timeout=settings.provider_timeout, transport=transport, follow_redirects=False
        )
        self.slots = threading.BoundedSemaphore(settings.provider_concurrency)
        self.last_status = "unverified"
        self.last_error = None
        self.blocked_until = 0.0

    def close(self):
        self.client.close()

    def complete(self, messages: list[dict], schema: dict | None = None) -> Completion:
        if time.monotonic() < self.blocked_until:
            raise DomainError(
                "provider_unavailable",
                "The model provider rate limit is reached. Please retry later.",
                503,
            )
        try:
            completion = self._complete(messages, schema)
        except DomainError as error:
            self.last_status, self.last_error = "unavailable", error.message
            raise
        self.last_status, self.last_error = "available", None
        return completion

    def diagnostics(self):
        return {
            "model": self.settings.provider_model,
            "status": self.last_status,
            "error": self.last_error,
        }

    def probe(self):
        """Verify credentials and model availability without generating tokens."""
        try:
            response = self.client.get(
                self.settings.provider_url.rstrip("/") + "/models",
                headers={"Authorization": f"Bearer {self.settings.provider_api_key}"},
            )
            self._check_status(response)
            data = response.json()
            ids = {item["id"].removeprefix("models/") for item in data.get("data", [])}
            if self.settings.provider_model.removeprefix("models/") not in ids:
                raise DomainError(
                    "provider_unavailable", "Configured model is not available to this API key", 503
                )
            self.last_status, self.last_error = "available", None
        except (httpx.RequestError, ValueError, KeyError, TypeError):
            self.last_status, self.last_error = "unavailable", "Provider model check failed"
        except DomainError as error:
            self.last_status, self.last_error = "unavailable", error.message
        return self.diagnostics()

    def _check_status(self, response):
        if response.status_code == 200:
            return
        if response.status_code in {401, 403}:
            message = "Provider authentication failed. Check the API key and model access."
        elif response.status_code == 429:
            message = "The model provider rate limit is reached. Please retry later."
            delay = 60
            try:
                raw = bytearray()
                for part in response.iter_bytes():
                    raw.extend(part)
                    if len(raw) > 32768:
                        break
                data = json.loads(raw)
                if isinstance(data, list):
                    data = data[0]
                for detail in data.get("error", {}).get("details", []):
                    if "retryDelay" in detail:
                        delay = min(
                            86400, max(1, int(float(detail["retryDelay"].removesuffix("s"))) + 1)
                        )
                if response.headers.get("retry-after", "").isdigit():
                    delay = min(86400, max(1, int(response.headers["retry-after"])))
            except (ValueError, KeyError, TypeError, IndexError):
                pass
            self.blocked_until = time.monotonic() + delay
        elif response.status_code >= 500:
            message = "The model provider is temporarily unavailable. Please retry later."
        else:
            message = (
                "Provider rejected the request. Check the configured model and provider options."
            )
        raise DomainError("provider_unavailable", message, 503)

    def _complete(self, messages: list[dict], schema: dict | None = None) -> Completion:
        settings = self.settings
        payload = {
            "model": settings.provider_model,
            "messages": messages,
            settings.provider_token_parameter: settings.answer_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "grounded_answer",
                    "strict": True,
                    "schema": self.output_schema(schema or Proposal.model_json_schema()),
                },
            },
        }
        # Some local runtimes reject constrained decoding. Prompts still include
        # the schema and both answers and judge outputs undergo typed validation.
        if not settings.provider_structured_output:
            del payload["response_format"]
        if settings.provider_temperature is not None:
            payload["temperature"] = settings.provider_temperature
        if settings.provider_reasoning_effort is not None:
            payload["reasoning_effort"] = settings.provider_reasoning_effort
        with self.slots:
            for attempt in range(settings.provider_retries + 1):
                try:
                    with self.client.stream(
                        "POST",
                        settings.provider_url.rstrip("/") + "/chat/completions",
                        json=payload,
                        headers={"Authorization": f"Bearer {settings.provider_api_key}"},
                    ) as response:
                        if response.status_code >= 500:
                            if attempt < settings.provider_retries:
                                time.sleep(min(0.25 * (2**attempt), 1))
                                continue
                        self._check_status(response)
                        body = bytearray()
                        for part in response.iter_bytes():
                            body.extend(part)
                            if len(body) > settings.provider_output_bytes * 3:
                                raise DomainError(
                                    "invalid_generated_output",
                                    "Provider response exceeded the size limit",
                                    502,
                                )
                    data = json.loads(body)
                    if data["choices"][0].get("finish_reason") == "length":
                        raise DomainError(
                            "invalid_generated_output",
                            "The model response was truncated. Increase the configured answer token budget.",
                            502,
                        )
                    content = data["choices"][0]["message"]["content"]
                    if (
                        not isinstance(content, str)
                        or len(content.encode()) > settings.provider_output_bytes
                    ):
                        raise DomainError(
                            "invalid_generated_output",
                            "Provider returned missing or oversized content",
                            502,
                        )
                    model = data.get("model", settings.provider_model)
                    if not isinstance(model, str) or len(model) > 200:
                        raise DomainError(
                            "invalid_generated_output",
                            "Provider returned invalid model metadata",
                            502,
                        )
                    usage = data.get("usage")
                    return Completion(
                        content,
                        model,
                        usage if isinstance(usage, dict) else None,
                        attempt + 1,
                    )
                except httpx.RequestError as e:
                    if attempt == settings.provider_retries:
                        raise DomainError(
                            "provider_unavailable",
                            "Provider request timed out or could not connect",
                            503,
                        ) from e
                    time.sleep(min(0.25 * (2**attempt), 1))
                except (ValueError, KeyError, IndexError, TypeError) as e:
                    raise DomainError(
                        "invalid_generated_output",
                        "Provider returned an invalid response envelope",
                        502,
                    ) from e
        raise DomainError("provider_unavailable", "Provider retry budget exhausted", 503)

    def output_schema(self, schema):
        return schema


class GeminiProvider(CompatibleProvider):
    def _complete(self, messages, schema=None):
        settings = self.settings
        systems = [message["content"] for message in messages if message["role"] == "system"]
        payload: dict = {
            "contents": [
                {
                    "role": "model" if message["role"] == "assistant" else "user",
                    "parts": [{"text": message["content"]}],
                }
                for message in messages
                if message["role"] != "system"
            ],
            "generationConfig": {
                "responseMimeType": "application/json",
                "maxOutputTokens": settings.answer_tokens,
                "thinkingConfig": {"thinkingLevel": "LOW"},
            },
        }
        if systems:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(systems)}]}
        if schema is not None or not systems:
            instruction = "Return JSON matching this schema: " + json.dumps(
                schema or Proposal.model_json_schema()
            )
            payload.setdefault("systemInstruction", {"parts": []})["parts"].append(
                {"text": instruction}
            )
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{settings.provider_model}:generateContent"
        with self.slots:
            for attempt in range(settings.provider_retries + 1):
                try:
                    with self.client.stream(
                        "POST",
                        url,
                        json=payload,
                        headers={"x-goog-api-key": settings.provider_api_key},
                    ) as response:
                        # A quota rejection should fall back promptly instead of
                        # retrying immediately and consuming more request slots.
                        if response.status_code >= 500 and attempt < settings.provider_retries:
                            time.sleep(0.25 * (attempt + 1))
                            continue
                        self._check_status(response)
                        body = bytearray()
                        for part in response.iter_bytes():
                            body.extend(part)
                            if len(body) > settings.provider_output_bytes * 3:
                                raise DomainError(
                                    "invalid_generated_output",
                                    "Provider response exceeded the size limit",
                                    502,
                                )
                    data = json.loads(body)
                    candidate = data["candidates"][0]
                    if candidate.get("finishReason") != "STOP":
                        raise DomainError(
                            "invalid_generated_output",
                            "The model response was incomplete or blocked",
                            502,
                        )
                    content = "".join(
                        part.get("text", "")
                        for part in candidate["content"]["parts"]
                        if not part.get("thought")
                    )
                    if not content or len(content.encode()) > settings.provider_output_bytes:
                        raise DomainError(
                            "invalid_generated_output",
                            "Provider returned missing or oversized content",
                            502,
                        )
                    observed = data.get("usageMetadata")
                    usage = (
                        {
                            "prompt_tokens": observed.get("promptTokenCount"),
                            "completion_tokens": observed.get("candidatesTokenCount"),
                            "total_tokens": observed.get("totalTokenCount"),
                            "thinking_tokens": observed.get("thoughtsTokenCount"),
                        }
                        if isinstance(observed, dict)
                        else None
                    )
                    return Completion(
                        content,
                        data.get("modelVersion", settings.provider_model),
                        usage,
                        attempt + 1,
                    )
                except httpx.RequestError as error:
                    if attempt == settings.provider_retries:
                        raise DomainError(
                            "provider_unavailable",
                            "Provider request timed out or could not connect",
                            503,
                        ) from error
                except (ValueError, KeyError, IndexError, TypeError) as error:
                    raise DomainError(
                        "invalid_generated_output",
                        "Provider returned an invalid response envelope",
                        502,
                    ) from error
        raise DomainError("provider_unavailable", "Provider retry budget exhausted", 503)


class ProviderChain:
    """Prefer Gemini and fall back to an explicitly configured compatible API."""

    def __init__(self, providers):
        self.providers = providers

    def complete(self, messages, schema=None):
        for index, provider in enumerate(self.providers):
            try:
                return provider.complete(messages, schema)
            except DomainError as error:
                if error.code != "provider_unavailable" or index == len(self.providers) - 1:
                    raise
        raise DomainError("provider_unavailable", "No generation provider is configured", 503)

    def close(self):
        for provider in self.providers:
            provider.close()

    def diagnostics(self):
        return [provider.diagnostics() for provider in self.providers]

    def probe(self):
        return [provider.probe() for provider in self.providers]


def configured_provider(settings):
    providers: list[CompatibleProvider] = []
    if settings.gemini_api_key:
        gemini = settings.model_copy(
            update={
                "provider_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                "provider_model": settings.gemini_model,
                "provider_api_key": settings.gemini_api_key,
                "provider_token_parameter": "max_completion_tokens",
                "provider_reasoning_effort": "low",
                "provider_temperature": None,
            }
        )
        providers.append(GeminiProvider(gemini))
    if settings.provider_api_key and settings.provider_model:
        providers.append(CompatibleProvider(settings))
    if settings.gemini_api_key:
        for model in settings.gemini_fallback_models:
            if model != settings.gemini_model:
                providers.append(
                    GeminiProvider(gemini.model_copy(update={"provider_model": model}))
                )
    return ProviderChain(providers)
