import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Literal

import numpy as np
from rank_bm25 import BM25Okapi

from doculens.errors import DomainError
from doculens.ingestion.parsing import sha
from doculens.retrieval.cache import RankingCache, guard
from doculens.retrieval.models import tokenize
from doculens.storage.repository import Evidence, Snapshot

Method = Literal["bm25", "dense", "hybrid", "reranked", "adaptive"]
METHODS: tuple[Method, ...] = ("bm25", "dense", "hybrid", "reranked", "adaptive")


@dataclass(frozen=True)
class Hit:
    evidence: Evidence
    score: float
    score_type: str
    rank: int

    def public(self) -> dict:
        return {
            "evidence": self.evidence.public(),
            "rank": self.rank,
            "score": self.score,
            "score_type": self.score_type,
        }


@dataclass(frozen=True)
class SearchResult:
    snapshot: Snapshot
    method: str
    hits: tuple[Hit, ...]
    stages: dict
    timings: dict


def rrf(lexical: list[Hit], dense: list[Hit], constant: int, weights=(1.0, 1.0)) -> list[Hit]:
    scores: dict[str, float] = {}
    evidence: dict[str, Evidence] = {}
    for ranked, weight in zip((lexical, dense), weights, strict=True):
        seen = set()
        for hit in ranked:
            cid = hit.evidence.id
            if cid in seen:
                continue
            seen.add(cid)
            evidence[cid] = hit.evidence
            scores[cid] = scores.get(cid, 0) + weight / (constant + hit.rank)
    return [
        Hit(evidence[cid], float(score), "rrf", i)
        for i, (cid, score) in enumerate(sorted(scores.items(), key=lambda v: (-v[1], v[0])), 1)
    ]


class Retriever:
    def __init__(self, settings, models, repo=None):
        self.settings, self.models, self.repo = settings, models, repo
        self.cache = OrderedDict()
        self.rankings = RankingCache(settings)
        self.matrices = OrderedDict()
        self.cache_lock = threading.Lock()
        self.last_pgvector_ms: float | None = None

    def clear(self):
        with self.cache_lock:
            self.cache.clear()
            self.matrices.clear()
        self.rankings.clear()

    def lexical(self, snapshot: Snapshot, question: str) -> list[Hit]:
        if not snapshot.evidence:
            return []
        key = sha(
            json.dumps(
                {
                    "scope": snapshot.scope,
                    "manifest": snapshot.manifest,
                    "tokenizer": "unicode-casefold-identifiers-v1",
                    "k1": self.settings.bm25_k1,
                    "b": self.settings.bm25_b,
                },
                sort_keys=True,
            )
        )
        with self.cache_lock:
            cached = self.cache.get(key)
        if cached is None:
            terms = [tokenize(e.text) for e in snapshot.evidence]
            model = BM25Okapi(terms, k1=self.settings.bm25_k1, b=self.settings.bm25_b)
            cached = (model, [set(t) for t in terms])
            with self.cache_lock:
                self.cache[key] = cached
                while len(self.cache) > 4:
                    self.cache.popitem(last=False)
        model, word_sets = cached
        query = tokenize(question)
        scores = model.get_scores(query)
        terms_set = set(query)
        eligible = [i for i, words in enumerate(word_sets) if not terms_set.isdisjoint(words)]
        order = sorted(eligible, key=lambda i: (-scores[i], snapshot.evidence[i].id))
        return [
            Hit(snapshot.evidence[i], float(scores[i]), "bm25", rank)
            for rank, i in enumerate(order[: self.settings.candidate_limit], 1)
        ]

    def dense(self, snapshot: Snapshot, question: str, query=None) -> list[Hit]:
        self.last_pgvector_ms = None
        if not snapshot.evidence:
            return []
        if (
            self.settings.vector_search_backend == "pgvector"
            and self.repo is not None
            and self.repo.db.engine.dialect.name == "postgresql"
        ):
            if query is None:
                query = np.asarray(self.models.encode([question])[0], dtype=np.float32)
            rows, db_ms = self.repo.dense_pgvector(
                snapshot.scope,
                snapshot.versions,
                query.tolist(),
                self.settings.candidate_limit,
                ef_search=self.settings.pgvector_ef_search,
            )
            self.last_pgvector_ms = db_ms
            return [
                Hit(ev, float(score), "pgvector_cosine", rank)
                for rank, (ev, score) in enumerate(rows, 1)
            ]
        key = (snapshot.scope, snapshot.manifest, self.models.fingerprint)
        with self.cache_lock:
            matrix = self.matrices.get(key)
        if matrix is None:
            if any(
                e.embedding_fingerprint != self.models.fingerprint
                or len(e.embedding) != self.models.dimension
                for e in snapshot.evidence
            ):
                raise DomainError(
                    "embedding_incompatible",
                    "Reindex corpus with the configured embedding model",
                    409,
                )
            matrix = np.asarray([e.embedding for e in snapshot.evidence], dtype=np.float32)
            with self.cache_lock:
                self.matrices[key] = matrix
                while len(self.matrices) > 4:
                    self.matrices.popitem(last=False)
        if query is None:
            query = np.asarray(self.models.encode([question])[0], dtype=np.float32)
        scores = matrix @ query  # normalized dot product = cosine similarity; exact scan
        if not np.isfinite(scores).all():
            raise DomainError("invalid_embedding", "Stored embeddings contain invalid values", 503)
        order = sorted(range(len(scores)), key=lambda i: (-scores[i], snapshot.evidence[i].id))
        return [
            Hit(snapshot.evidence[i], float(scores[i]), "cosine_similarity", rank)
            for rank, i in enumerate(order[: self.settings.candidate_limit], 1)
        ]

    def search(
        self,
        snapshot: Snapshot,
        question: str,
        method: Method,
        top_k: int = 5,
        *,
        use_cache: bool = True,
    ) -> SearchResult:
        timings: dict[str, float] = {}
        stages: dict = {}
        lexical, dense = [], []
        started = time.perf_counter()
        vector = None
        key = None
        if method == "adaptive" and snapshot.evidence and use_cache and self.rankings.capacity:
            key = (snapshot.scope, snapshot.manifest, self.models.fingerprint, guard(question))
            vector = np.asarray(self.models.encode([question])[0], dtype=np.float32)
            cached = self.rankings.lookup(key, vector)
            timings["cache_with_embedding_ms"] = (time.perf_counter() - started) * 1000
            if cached:
                current = {e.id: e for e in snapshot.evidence}
                hits = tuple(
                    Hit(current[cid], score, kind, i)
                    for i, (cid, score, kind) in enumerate(cached.ranking[:top_k], 1)
                )
                stages["decision"] = {
                    "route": cached.route,
                    "reason": "similar_question",
                    "cache": "hit",
                }
                timings["retrieval_total_ms"] = (time.perf_counter() - started) * 1000
                return SearchResult(snapshot, method, hits, stages, timings)
        if method != "dense":
            mark = time.perf_counter()
            lexical = self.lexical(snapshot, question)
            timings["lexical_ms"] = (time.perf_counter() - mark) * 1000
            stages["lexical"] = [
                {"id": h.evidence.id, "rank": h.rank, "score": h.score} for h in lexical
            ]
        if method != "bm25":
            mark = time.perf_counter()
            dense = self.dense(snapshot, question, vector)
            timings["dense_scan_ms" if vector is not None else "dense_with_query_embedding_ms"] = (
                time.perf_counter() - mark
            ) * 1000
            if self.last_pgvector_ms is not None:
                timings["pgvector_roundtrip_ms"] = self.last_pgvector_ms
            stages["dense"] = [
                {"id": h.evidence.id, "rank": h.rank, "score": h.score} for h in dense
            ]
        route = method
        if method == "adaptive":
            reason = "uncertain"
            route = "reranked"
            if len(dense) <= 1:
                route, reason = "dense", "no_competition"
            elif dense[0].score >= self.settings.adaptive_min_score:
                if lexical and lexical[0].evidence.id == dense[0].evidence.id:
                    route, reason = "dense", "top_match_agreement"
                elif dense[0].score - dense[1].score >= self.settings.adaptive_margin:
                    route, reason = "dense", "clear_lead"
            stages["decision"] = {
                "route": route,
                "reason": reason,
                "cache": "miss" if key else "off",
            }
        if route == "bm25":
            final = lexical
        elif route == "dense":
            final = dense
        else:
            mark = time.perf_counter()
            final = rrf(
                lexical,
                dense,
                self.settings.rrf_constant,
                (self.settings.lexical_weight, self.settings.dense_weight),
            )[: self.settings.candidate_limit]
            timings["fusion_ms"] = (time.perf_counter() - mark) * 1000
            stages["fused"] = [
                {"id": h.evidence.id, "rank": h.rank, "score": h.score} for h in final
            ]
            if route == "reranked" and final:
                mark = time.perf_counter()
                scores = self.models.rerank(question, [h.evidence.text for h in final])
                order = sorted(
                    zip(final, scores, strict=True),
                    key=lambda v: (
                        -v[1],
                        v[0].rank if self.settings.model_backend == "fixture" else v[0].evidence.id,
                    ),
                )
                final = [
                    Hit(
                        hit.evidence,
                        score,
                        "cross_encoder_score"
                        if self.settings.model_backend != "fixture"
                        else "fixture_term_overlap",
                        i,
                    )
                    for i, (hit, score) in enumerate(order, 1)
                ]
                timings["reranking_ms"] = (time.perf_counter() - mark) * 1000
        if key and final:
            self.rankings.store(key, vector, route, final)
        timings["retrieval_total_ms"] = (time.perf_counter() - started) * 1000
        return SearchResult(snapshot, method, tuple(final[:top_k]), stages, timings)
