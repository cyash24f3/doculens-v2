"""Bound public model traffic while keeping sample documents readable."""

import threading
import time
from collections import OrderedDict
from hashlib import sha256

from doculens.api.quota import PublicAnswerQuota


class PublicAnswers:
    def __init__(self, settings):
        self.quota = PublicAnswerQuota(
            settings.storage_dir / "public-quota.sqlite",
            settings.public_answer_interval_seconds,
            settings.public_answers_per_day,
        )
        self.lock = threading.Lock()
        self.cache: OrderedDict[tuple, tuple[float, dict]] = OrderedDict()
        self.inflight: set[tuple] = set()
        self.capacity = settings.provider_concurrency

    def clear(self):
        with self.lock:
            self.cache.clear()

    def answer(self, generator, body, result, request_id):
        snapshot = result.snapshot
        key = (
            snapshot.scope,
            snapshot.revision,
            snapshot.manifest,
            snapshot.versions,
            body.method,
            sha256(body.question.encode()).digest(),
            tuple(hit.evidence.id for hit in result.hits),
        )
        base = {
            "request_id": request_id,
            "corpus_revision": snapshot.revision,
            "corpus_manifest": snapshot.manifest,
            "method": result.method,
            "decision": result.stages.get("decision"),
            "generation_mode": "provider",
            "timings": dict(result.timings),
            "usage": None,
        }

        def sources(reason, message, retry=None, trace=None):
            return {
                **base,
                "status": "sources_only",
                "fallback_reason": reason,
                "answer": message,
                "retry_after_seconds": retry,
                "model": None,
                "claims": [],
                "citations": [],
                "missing_information": [],
                "passages": [hit.evidence.public() for hit in result.hits[: body.top_k]],
                "structural_validation": "not_run",
            }, {**(trace or {"stages": result.stages}), "fallback_reason": reason}

        with self.lock:
            cached = self.cache.get(key)
            if cached and cached[0] > time.monotonic():
                self.cache.move_to_end(key)
                return {**cached[1], **base, "answer_cached": True}, {
                    "stages": result.stages,
                    "answer_cached": True,
                }
            if key in self.inflight or len(self.inflight) >= self.capacity:
                return sources("busy", "AI is busy. Here are the closest passages.", 5)
            self.inflight.add(key)
        try:
            if hasattr(generator.provider, "cooldown"):
                retry = generator.provider.cooldown()
                if retry:
                    return sources(
                        "provider_unavailable", "AI is busy. Here are the closest passages.", retry
                    )
            wait = self.quota.consume() if result.hits else None
            if wait:
                return sources("public_answer_quota", wait.message, wait.seconds)
            answer, trace = generator.answer(body.question, result, request_id)
            if answer["status"] in {"provider_unavailable", "invalid_generated_output"}:
                message = (
                    "AI is temporarily unavailable."
                    if answer["status"] == "provider_unavailable"
                    else "The generated answer failed validation."
                )
                return sources(
                    answer["status"], message + " Here are the closest passages.", trace=trace
                )
            if answer["structural_validation"] == "passed":
                with self.lock:
                    self.cache[key] = (time.monotonic() + 900, answer)
                    self.cache.move_to_end(key)
                    if len(self.cache) > 128:
                        self.cache.popitem(last=False)
            return answer, trace
        finally:
            with self.lock:
                self.inflight.discard(key)
