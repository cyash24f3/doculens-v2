"""Bounded semantic reuse of adaptive rankings. Never store generated answers or passage text."""

import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

import numpy as np

from doculens.ingestion.parsing import sha
from doculens.retrieval.models import tokenize

# Similar embeddings can hide changes in polarity, identifiers, limits and units.
SENSITIVE = set(
    "no not never except without unless before after under over above below minimum maximum more less than only within days weeks months years hours minutes".split()
)


def guard(question: str) -> str:
    return sha(
        " ".join(
            t
            for t in tokenize(re.sub(r"n[’']t\b", " not", question, flags=re.I))
            if t in SENSITIVE or any(c.isdigit() for c in t)
        )
    )


@dataclass(frozen=True)
class Entry:
    vector: np.ndarray
    expires: float
    route: str
    ranking: tuple[tuple[str, float, str], ...]


class RankingCache:
    def __init__(self, settings):
        self.capacity = settings.semantic_cache_size
        self.threshold = settings.semantic_cache_similarity
        self.ttl = settings.semantic_cache_ttl
        self.entries: OrderedDict[tuple, Entry] = OrderedDict()
        self.lock = threading.Lock()

    def clear(self):
        with self.lock:
            self.entries.clear()

    def lookup(self, key, vector):
        with self.lock:
            now = time.monotonic()
            best, similarity = None, self.threshold
            for candidate, entry in list(self.entries.items()):
                if entry.expires <= now:
                    del self.entries[candidate]
                elif candidate[:-1] == key:
                    score = float(entry.vector @ vector)
                    if score >= similarity:
                        best, similarity = candidate, score
            if best is None:
                return None
            self.entries.move_to_end(best)
            return self.entries[best]

    def store(self, key, vector, route, hits):
        ranking = tuple((h.evidence.id, h.score, h.score_type) for h in hits)
        with self.lock:
            self.entries[(*key, sha(vector.tobytes()))] = Entry(
                vector, time.monotonic() + self.ttl, route, ranking
            )
            while len(self.entries) > self.capacity:
                self.entries.popitem(last=False)
