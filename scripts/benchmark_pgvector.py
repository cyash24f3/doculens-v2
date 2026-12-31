"""End-to-end PostgreSQL/pgvector HNSW recall-vs-latency & live HTTP serving benchmark.

Part A: Indexes all 5,183 BEIR SciFact documents with pinned ONNX MiniLM embeddings into
        PostgreSQL/pgvector (`hnsw`, m=16, ef_construction=64), then sweeps `hnsw.ef_search`
        across [10, 20, 40, 80, 120, 200] over all 300 SciFact test queries against exact
        cosine scan to measure true ANN Recall@5, Recall@20, SciFact Hit@5, and DB p50/p95 ms.
Part B: Boots a live FastAPI/Uvicorn server backed by PostgreSQL/pgvector and ONNX, measuring
        real HTTP end-to-end p50/p95 for POST /api/v1/search (50 distinct queries per method)
        and POST /api/v1/answers + live Gemini SSE TTFT (10 distinct queries).
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import platform
import socket
import threading
import time
from collections import defaultdict
from pathlib import Path
from zipfile import ZipFile

import httpx
import numpy as np
import uvicorn
from sqlalchemy import create_engine, text

from doculens.api.app import create_app
from doculens.cli import seed
from doculens.config import Settings
from doculens.evaluation.runner import load_dataset
from doculens.generation.context import assemble
from doculens.ingestion.parsing import sha
from doculens.retrieval.models import Models
from doculens.retrieval.search import Retriever
from doculens.storage.database import Database
from doculens.storage.models import Base, Chunk, Document, Version, uid
from doculens.storage.repository import Repository

SCIFACT_SHA = "536e14446a0ba56ed1398ab1055f39fe852686ecad24a6306c80c490fa8e0165"
EF_VALUES = (10, 20, 40, 80, 120, 200)


def percentile(values: list[float], p: float) -> float:
    return float(np.percentile(values, p)) if values else 0.0


def load_scifact(archive: Path):
    if sha(archive.read_bytes()) != SCIFACT_SHA:
        raise ValueError("Expected pinned BEIR SciFact archive")
    relevant: dict[str, set[str]] = defaultdict(set)
    with ZipFile(archive) as zf:
        docs = [json.loads(line) for line in zf.open("scifact/corpus.jsonl")]
        queries = {q["_id"]: q["text"] for q in map(json.loads, zf.open("scifact/queries.jsonl"))}
        rows = csv.DictReader(
            io.StringIO(zf.read("scifact/qrels/test.tsv").decode()), delimiter="\t"
        )
        for row in rows:
            if int(row["score"]) > 0:
                relevant[row["query-id"]].add(row["corpus-id"])
    return docs, queries, relevant


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def measure_gemini_sse_ttft(settings: Settings, question: str, hits, model: str) -> dict | None:
    """Measure real Time-To-First-Token via Gemini streamGenerateContent SSE."""
    if not settings.gemini_api_key:
        return None
    context = assemble(question, hits, settings)
    systems = [m["content"] for m in context.messages if m["role"] == "system"]
    payload: dict = {
        "contents": [
            {"role": "user", "parts": [{"text": m["content"]}]}
            for m in context.messages
            if m["role"] != "system"
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
            "maxOutputTokens": settings.answer_tokens,
        },
        "systemInstruction": {"parts": [{"text": "\n\n".join(systems)}]},
    }
    if model.startswith("gemini-3"):
        payload["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "LOW"}
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:streamGenerateContent?alt=sse"
    )
    started = time.perf_counter()
    first_token_ms: float | None = None
    chunks = 0
    try:
        with httpx.Client(timeout=httpx.Timeout(30.0, connect=8.0)) as client:
            with client.stream(
                "POST",
                url,
                json=payload,
                headers={"x-goog-api-key": settings.gemini_api_key},
            ) as response:
                if response.status_code != 200:
                    return {"error_status": response.status_code, "model": model}
                for line in response.iter_lines():
                    if not line.startswith("data: "):
                        continue
                    data = json.loads(line[6:])
                    cand = (data.get("candidates") or [{}])[0]
                    parts = cand.get("content", {}).get("parts", [])
                    has_text = any(p.get("text") and not p.get("thought") for p in parts)
                    if has_text:
                        chunks += 1
                        if first_token_ms is None:
                            first_token_ms = (time.perf_counter() - started) * 1000
        total_ms = (time.perf_counter() - started) * 1000
        return {
            "model": model,
            "ttft_ms": first_token_ms,
            "stream_total_ms": total_ms,
            "stream_chunks": chunks,
        }
    except Exception as exc:
        return {"error": type(exc).__name__, "model": model}


def run_hnsw_benchmark(
    pg_url: str,
    scifact_archive: Path,
    models: Models,
    settings: Settings,
    evidence_dir: Path,
) -> dict:
    schema = "bench_hnsw_" + uid().replace("-", "")[:12]
    admin = create_engine(pg_url)
    with admin.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text(f"CREATE SCHEMA {schema}"))

    scoped_url = (
        pg_url + ("&" if "?" in pg_url else "?") + f"options=-csearch_path%3D{schema},public"
    )
    try:
        db_settings = settings.model_copy(
            update={"database_url": scoped_url, "vector_search_backend": "pgvector"}
        )
        db = Database(db_settings)
        Base.metadata.create_all(db.engine, checkfirst=False)
        db.seed_workspaces()

        docs, queries, relevant = load_scifact(scifact_archive)
        print(f"Encoding {len(docs)} SciFact documents with ONNX...", flush=True)
        encode_started = time.perf_counter()
        doc_records: list[tuple[str, str, str, list[float]]] = []
        for start in range(0, len(docs), 64):
            batch = docs[start : start + 64]
            texts = []
            for d in batch:
                raw = d["title"] + "\n" + d["text"]
                spans = models.offsets(raw)
                texts.append(raw[: spans[min(len(spans), settings.chunk_tokens) - 1][1]])
            vectors = models.encode(texts)
            for d, txt, vec in zip(batch, texts, vectors, strict=True):
                doc_records.append((d["_id"], d["title"][:200], txt, vec))
        encode_ms = (time.perf_counter() - encode_started) * 1000

        print(
            f"Inserting {len(doc_records)} vectors into PostgreSQL schema {schema}...", flush=True
        )
        insert_started = time.perf_counter()
        # Drop HNSW before bulk load so we can measure clean HNSW build time separately.
        with db.transaction(write=True) as session:
            session.execute(text("DROP INDEX IF EXISTS ix_chunks_embedding_hnsw"))
            doc_id = uid()
            ver_id = uid()
            session.add(
                Document(
                    id=doc_id,
                    workspace="sample",
                    title="SciFact Corpus",
                    document_type="benchmark",
                    active_version_id=ver_id,
                    latest_sequence=1,
                )
            )
            session.add(
                Version(
                    id=ver_id,
                    document_id=doc_id,
                    sequence=1,
                    label="BEIR",
                    state="ready",
                    source_kind="text",
                    raw_sha256=SCIFACT_SHA,
                    extracted_sha256=SCIFACT_SHA,
                    pipeline_fingerprint="scifact-hnsw-v1",
                    embedding_fingerprint=models.fingerprint,
                    embedding_dimension=384,
                    storage_key="scifact.zip",
                    extracted_text="",
                    chunk_count=len(doc_records),
                )
            )
            session.flush()
            for ordinal, (cid, title, txt, vec) in enumerate(doc_records):
                session.add(
                    Chunk(
                        id=cid,
                        version_id=ver_id,
                        ordinal=ordinal,
                        text=txt,
                        section=title,
                        start=0,
                        end=len(txt),
                        token_count=len(models.offsets(txt)),
                        content_sha256=sha(txt),
                        embedding_fingerprint=models.fingerprint,
                        embedding=vec,
                    )
                )
        insert_ms = (time.perf_counter() - insert_started) * 1000

        print("Building pgvector HNSW index (m=16, ef_construction=64)...", flush=True)
        build_started = time.perf_counter()
        with db.transaction(write=True) as session:
            session.execute(
                text(
                    "CREATE INDEX ix_chunks_embedding_hnsw "
                    "ON chunks USING hnsw (embedding vector_cosine_ops) "
                    "WITH (m = 16, ef_construction = 64)"
                )
            )
            session.execute(text("ANALYZE chunks"))
        hnsw_build_ms = (time.perf_counter() - build_started) * 1000

        with db.transaction() as session:
            index_bytes = int(
                session.execute(
                    text("SELECT pg_relation_size('ix_chunks_embedding_hnsw')")
                ).scalar_one()
            )
            table_bytes = int(
                session.execute(text("SELECT pg_total_relation_size('chunks')")).scalar_one()
            )

        qids = list(relevant.keys())
        print(f"Encoding {len(qids)} SciFact queries...", flush=True)
        q_vecs = {qid: models.encode([queries[qid]])[0] for qid in qids}

        # Exact in-memory NumPy reference baseline on the same 5,183 vectors.
        matrix = np.asarray([r[3] for r in doc_records], dtype=np.float32)
        doc_ids_ordered = [r[0] for r in doc_records]
        mem_latencies: list[float] = []
        mem_top20: dict[str, list[str]] = {}
        # Warm up NumPy BLAS.
        _ = matrix @ np.asarray(q_vecs[qids[0]], dtype=np.float32)
        for qid in qids:
            qv = np.asarray(q_vecs[qid], dtype=np.float32)
            t0 = time.perf_counter()
            scores = matrix @ qv
            top_idx = np.argpartition(-scores, 20)[:20]
            top_idx = top_idx[np.argsort(-scores[top_idx])]
            mem_latencies.append((time.perf_counter() - t0) * 1000)
            mem_top20[qid] = [doc_ids_ordered[i] for i in top_idx]

        # Ground-truth exact sequential scan in PostgreSQL/pgvector.
        print("Running exact PostgreSQL/pgvector sequential scan over 300 queries...", flush=True)
        exact_top20: dict[str, list[str]] = {}
        exact_latencies: list[float] = []
        with db.transaction() as session:
            session.execute(text("SET LOCAL enable_indexscan = off"))
            session.execute(text("SET LOCAL enable_bitmapscan = off"))
            # Warm up shared buffers.
            session.execute(
                text(
                    "SELECT id FROM chunks WHERE version_id = :vid "
                    "ORDER BY embedding <=> CAST(:vec AS vector) LIMIT 20"
                ),
                {"vid": ver_id, "vec": str(q_vecs[qids[0]])},
            ).all()
        for qid in qids:
            vec_str = str(q_vecs[qid])
            t0 = time.perf_counter()
            with db.transaction() as session:
                session.execute(text("SET LOCAL enable_indexscan = off"))
                session.execute(text("SET LOCAL enable_bitmapscan = off"))
                ids = [
                    row[0]
                    for row in session.execute(
                        text(
                            "SELECT id FROM chunks WHERE version_id = :vid "
                            "ORDER BY embedding <=> CAST(:vec AS vector) LIMIT 20"
                        ),
                        {"vid": ver_id, "vec": vec_str},
                    ).all()
                ]
            exact_latencies.append((time.perf_counter() - t0) * 1000)
            exact_top20[qid] = ids

        exact_hit5 = sum(bool(set(exact_top20[q][:5]) & relevant[q]) for q in qids) / len(qids)

        # Verify the HNSW query actually uses ix_chunks_embedding_hnsw (not a seq scan).
        with db.transaction() as session:
            session.execute(text("SET LOCAL enable_seqscan = off"))
            session.execute(text("SET LOCAL enable_bitmapscan = off"))
            session.execute(text("SET LOCAL hnsw.ef_search = 40"))
            plan_rows = [
                r[0]
                for r in session.execute(
                    text(
                        "EXPLAIN SELECT id FROM chunks "
                        "ORDER BY embedding <=> CAST(:vec AS vector) LIMIT 20"
                    ),
                    {"vec": str(q_vecs[qids[0]])},
                ).all()
            ]
        hnsw_plan = "\n".join(plan_rows[:2])
        if "ix_chunks_embedding_hnsw" not in hnsw_plan:
            raise RuntimeError(f"Expected HNSW index scan, got:\n{hnsw_plan}")
        print("Verified HNSW query plan:\n" + hnsw_plan, flush=True)

        # Sweep HNSW ef_search values.
        sweep_results: list[dict] = []
        sweep_jsonl = evidence_dir / "hnsw_sweep.jsonl"
        with sweep_jsonl.open("w", encoding="utf-8") as handle:
            for ef in EF_VALUES:
                print(f"  sweeping hnsw.ef_search={ef} ...", flush=True)
                # Warm up HNSW graph traversal in shared_buffers.
                for warm_q in qids[:5]:
                    with db.transaction() as session:
                        session.execute(text("SET LOCAL enable_seqscan = off"))
                        session.execute(text("SET LOCAL enable_bitmapscan = off"))
                        session.execute(text(f"SET LOCAL hnsw.ef_search = {ef}"))
                        session.execute(
                            text(
                                "SELECT id FROM chunks "
                                "ORDER BY embedding <=> CAST(:vec AS vector) LIMIT 20"
                            ),
                            {"vec": str(q_vecs[warm_q])},
                        ).all()
                lats: list[float] = []
                rec5s: list[float] = []
                rec20s: list[float] = []
                hits5: list[int] = []
                for qid in qids:
                    vec_str = str(q_vecs[qid])
                    t0 = time.perf_counter()
                    with db.transaction() as session:
                        session.execute(text("SET LOCAL enable_seqscan = off"))
                        session.execute(text("SET LOCAL enable_bitmapscan = off"))
                        session.execute(text(f"SET LOCAL hnsw.ef_search = {ef}"))
                        ids = [
                            row[0]
                            for row in session.execute(
                                text(
                                    "SELECT id FROM chunks "
                                    "ORDER BY embedding <=> CAST(:vec AS vector) LIMIT 20"
                                ),
                                {"vec": vec_str},
                            ).all()
                        ]
                    dt = (time.perf_counter() - t0) * 1000
                    lats.append(dt)
                    r5 = len(set(ids[:5]) & set(exact_top20[qid][:5])) / 5.0
                    r20 = len(set(ids[:20]) & set(exact_top20[qid][:20])) / 20.0
                    h5 = int(bool(set(ids[:5]) & relevant[qid]))
                    rec5s.append(r5)
                    rec20s.append(r20)
                    hits5.append(h5)
                    handle.write(
                        json.dumps(
                            {
                                "query_id": qid,
                                "ef_search": ef,
                                "db_ms": dt,
                                "recall_at_5": r5,
                                "recall_at_20": r20,
                                "scifact_hit_at_5": h5,
                            }
                        )
                        + "\n"
                    )
                sweep_results.append(
                    {
                        "ef_search": ef,
                        "recall_at_5": sum(rec5s) / len(rec5s),
                        "recall_at_20": sum(rec20s) / len(rec20s),
                        "scifact_hit_at_5": sum(hits5) / len(hits5),
                        "db_p50_ms": percentile(lats, 50),
                        "db_p95_ms": percentile(lats, 95),
                        "db_mean_ms": sum(lats) / len(lats),
                    }
                )
        db.engine.dispose()
        return {
            "corpus": "BEIR SciFact (5,183 abstracts, 384-d ONNX MiniLM)",
            "vectors": len(doc_records),
            "queries": len(qids),
            "index_params": {
                "type": "hnsw",
                "opclass": "vector_cosine_ops",
                "m": 16,
                "ef_construction": 64,
                "verified_plan": hnsw_plan,
            },
            "encode_ms": encode_ms,
            "insert_ms": insert_ms,
            "hnsw_build_ms": hnsw_build_ms,
            "hnsw_index_bytes": index_bytes,
            "table_total_bytes": table_bytes,
            "memory_exact": {
                "p50_ms": percentile(mem_latencies, 50),
                "p95_ms": percentile(mem_latencies, 95),
                "scifact_hit_at_5": sum(bool(set(mem_top20[q][:5]) & relevant[q]) for q in qids)
                / len(qids),
            },
            "pgvector_exact": {
                "db_p50_ms": percentile(exact_latencies, 50),
                "db_p95_ms": percentile(exact_latencies, 95),
                "scifact_hit_at_5": exact_hit5,
            },
            "ef_search_sweep": sweep_results,
        }
    finally:
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        admin.dispose()


def run_http_benchmark(
    pg_url: str,
    models: Models,
    base_settings: Settings,
    evidence_dir: Path,
    *,
    search_queries: int = 50,
    answer_queries: int = 10,
) -> dict:
    schema = "bench_http_" + uid().replace("-", "")[:12]
    admin = create_engine(pg_url)
    with admin.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text(f"CREATE SCHEMA {schema}"))

    scoped_url = (
        pg_url + ("&" if "?" in pg_url else "?") + f"options=-csearch_path%3D{schema},public"
    )
    storage_dir = Path("var/bench-pgvector-files")
    storage_dir.mkdir(parents=True, exist_ok=True)
    server = None
    thread = None
    try:
        has_gemini = bool(base_settings.gemini_api_key)
        app_settings = base_settings.model_copy(
            update={
                "database_url": scoped_url,
                "storage_dir": storage_dir,
                "model_backend": "onnx",
                "vector_search_backend": "pgvector",
                "pgvector_ef_search": 40,
                "generation_mode": "provider" if has_gemini else "disabled",
                "public_provider_enabled": has_gemini,
                "public_answer_interval_seconds": 0,
                "public_answers_per_day": 100,
                "semantic_cache_size": 0,
                "admin_token": "",
                "context_tokens": 16384 if has_gemini else 4096,
                "answer_tokens": 1024,
                "context_chunks": 6,
                "provider_timeout": 40.0,
                "provider_retries": 1,
            }
        )
        db = Database(app_settings)
        Base.metadata.create_all(db.engine, checkfirst=False)
        db.seed_workspaces()
        repo = Repository(db, app_settings)
        seed(repo, models)
        with db.transaction(write=True) as session:
            session.execute(
                text(
                    "CREATE INDEX ix_chunks_embedding_hnsw "
                    "ON chunks USING hnsw (embedding vector_cosine_ops) "
                    "WITH (m = 16, ef_construction = 64)"
                )
            )
            session.execute(text("ANALYZE chunks"))

        app = create_app(app_settings, database=db, models=models)
        port = free_port()
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        base_url = f"http://127.0.0.1:{port}"
        for _ in range(60):
            try:
                r = httpx.get(f"{base_url}/api/v1/readiness", timeout=2.0)
                if r.status_code == 200:
                    break
            except httpx.RequestError:
                pass
            time.sleep(0.25)

        test_qs = load_dataset(Path("benchmarks/questions.jsonl"), "test")
        sample_qs = test_qs[:search_queries]
        methods = ("dense", "hybrid", "adaptive", "reranked")
        search_summary: dict[str, dict] = {}
        search_jsonl = evidence_dir / "http_search.jsonl"

        with httpx.Client(base_url=base_url, timeout=90.0) as client:
            # Warm up all four methods + reranker ONNX session.
            for m in methods:
                client.post(
                    "/api/v1/search",
                    json={
                        "question": "Can I return an opened product?",
                        "corpus": "sample",
                        "method": m,
                        "top_k": 5,
                    },
                ).raise_for_status()

            with search_jsonl.open("w", encoding="utf-8") as handle:
                for m in methods:
                    print(
                        f"Running {len(sample_qs)} live HTTP /api/v1/search ({m}, pgvector HNSW)...",
                        flush=True,
                    )
                    http_ms, snap_ms, pgv_ms, ret_ms = [], [], [], []
                    failures = 0
                    for q in sample_qs:
                        t0 = time.perf_counter()
                        resp = client.post(
                            "/api/v1/search",
                            json={
                                "question": q["question"],
                                "corpus": "sample",
                                "method": m,
                                "top_k": 5,
                            },
                        )
                        elapsed = (time.perf_counter() - t0) * 1000
                        if resp.status_code != 200:
                            failures += 1
                            continue
                        data = resp.json()
                        t = data["timings"]
                        http_ms.append(elapsed)
                        snap_ms.append(float(t.get("snapshot_load_ms", 0.0)))
                        pgv_ms.append(float(t.get("pgvector_roundtrip_ms", 0.0)))
                        ret_ms.append(float(t.get("retrieval_total_ms", 0.0)))
                        handle.write(
                            json.dumps(
                                {
                                    "question_id": q["id"],
                                    "method": m,
                                    "http_total_ms": elapsed,
                                    "timings": t,
                                    "decision": data.get("decision"),
                                }
                            )
                            + "\n"
                        )
                    search_summary[m] = {
                        "queries": len(sample_qs),
                        "failures": failures,
                        "http_p50_ms": percentile(http_ms, 50),
                        "http_p95_ms": percentile(http_ms, 95),
                        "snapshot_load_p50_ms": percentile(snap_ms, 50),
                        "pgvector_p50_ms": percentile(pgv_ms, 50),
                        "pgvector_p95_ms": percentile(pgv_ms, 95),
                        "retrieval_p50_ms": percentile(ret_ms, 50),
                        "retrieval_p95_ms": percentile(ret_ms, 95),
                    }

            # End-to-end HTTP /api/v1/answers + Gemini SSE TTFT on answerable queries.
            answer_summary: dict | None = None
            if has_gemini:
                ans_qs = [q for q in test_qs if q["expected_status"] == "answered"][:answer_queries]
                print(
                    f"Running {len(ans_qs)} live HTTP /api/v1/answers + Gemini SSE TTFT probes...",
                    flush=True,
                )
                snapshot = repo.snapshot("sample")
                retriever = Retriever(app_settings, models, repo=repo)
                e2e_http, e2e_ret, e2e_gen, ttft_vals, stream_totals = [], [], [], [], []
                statuses: dict[str, int] = defaultdict(int)
                models_used: set[str] = set()
                ans_jsonl = evidence_dir / "http_answers.jsonl"
                with ans_jsonl.open("w", encoding="utf-8") as handle:
                    for q in ans_qs:
                        t0 = time.perf_counter()
                        try:
                            resp = client.post(
                                "/api/v1/answers",
                                json={
                                    "question": q["question"],
                                    "corpus": "sample",
                                    "method": "adaptive",
                                    "top_k": 5,
                                },
                            )
                            elapsed = (time.perf_counter() - t0) * 1000
                            data = (
                                resp.json()
                                if resp.status_code == 200
                                else {"status": f"http_{resp.status_code}"}
                            )
                        except httpx.RequestError as exc:
                            elapsed = (time.perf_counter() - t0) * 1000
                            data = {"status": f"client_{type(exc).__name__}"}
                        status = data.get("status", "error")
                        statuses[status] += 1
                        used_model = data.get("model") or app_settings.gemini_model
                        if data.get("model"):
                            models_used.add(data["model"])
                        t = data.get("timings", {})
                        if status in {"answered", "insufficient_evidence", "conflicting_evidence"}:
                            e2e_http.append(elapsed)
                            e2e_ret.append(float(t.get("retrieval_total_ms", 0.0)))
                            e2e_gen.append(float(t.get("generation_ms", 0.0)))
                        # Measure streaming TTFT on the exact same question + retrieved hits.
                        hits = retriever.search(
                            snapshot,
                            q["question"],
                            "adaptive",
                            app_settings.context_chunks,
                            use_cache=False,
                        ).hits
                        sse = measure_gemini_sse_ttft(app_settings, q["question"], hits, used_model)
                        if sse and sse.get("ttft_ms") is not None:
                            ttft_vals.append(float(sse["ttft_ms"]))
                            stream_totals.append(float(sse["stream_total_ms"]))
                        handle.write(
                            json.dumps(
                                {
                                    "question_id": q["id"],
                                    "status": status,
                                    "model": data.get("model"),
                                    "http_total_ms": elapsed,
                                    "timings": t,
                                    "sse_ttft": sse,
                                }
                            )
                            + "\n"
                        )
                answer_summary = {
                    "queries": len(ans_qs),
                    "completed": len(e2e_http),
                    "statuses": dict(statuses),
                    "models_used": sorted(models_used),
                    "http_p50_ms": percentile(e2e_http, 50) if e2e_http else None,
                    "http_p95_ms": percentile(e2e_http, 95) if e2e_http else None,
                    "retrieval_p50_ms": percentile(e2e_ret, 50) if e2e_ret else None,
                    "generation_p50_ms": percentile(e2e_gen, 50) if e2e_gen else None,
                    "generation_p95_ms": percentile(e2e_gen, 95) if e2e_gen else None,
                    "sse_ttft_samples": len(ttft_vals),
                    "sse_ttft_p50_ms": percentile(ttft_vals, 50) if ttft_vals else None,
                    "sse_ttft_p95_ms": percentile(ttft_vals, 95) if ttft_vals else None,
                    "sse_stream_total_p50_ms": percentile(stream_totals, 50)
                    if stream_totals
                    else None,
                }

        return {
            "database": "PostgreSQL 17 + pgvector 0.8.2 (HNSW ef_search=40)",
            "corpus": "Sample library (20 active documents, 246 chunks)",
            "semantic_cache": False,
            "search": search_summary,
            "answers": answer_summary,
        }
    finally:
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=10)
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        admin.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pg-url",
        default=os.getenv(
            "DOCULENS_TEST_POSTGRES_URL",
            "postgresql+psycopg://doculens:local-development-only@127.0.0.1:5433/doculens",
        ),
    )
    parser.add_argument("--scifact", type=Path, default=Path("var/scifact.zip"))
    parser.add_argument("--evidence-dir", type=Path, default=Path("docs/evidence/pgvector"))
    parser.add_argument(
        "--static-out", type=Path, default=Path("src/doculens/web/static/pgvector.json")
    )
    parser.add_argument("--search-queries", type=int, default=50)
    parser.add_argument("--answer-queries", type=int, default=10)
    parser.add_argument("--reuse-http", action="store_true")
    args = parser.parse_args()

    # Load .env so GEMINI_API_KEY is available for live HTTP answer/TTFT probes if present.
    base_settings = Settings(model_backend="onnx")
    models = Models(base_settings)
    models.initialize()

    args.evidence_dir.mkdir(parents=True, exist_ok=True)
    hnsw = run_hnsw_benchmark(args.pg_url, args.scifact, models, base_settings, args.evidence_dir)
    if args.reuse_http and (args.evidence_dir / "manifest.json").exists():
        http = json.loads((args.evidence_dir / "manifest.json").read_text())["http"]
    else:
        http = run_http_benchmark(
            args.pg_url,
            models,
            base_settings,
            args.evidence_dir,
            search_queries=args.search_queries,
            answer_queries=args.answer_queries,
        )
    payload = {
        "benchmark": "PostgreSQL/pgvector HNSW recall-vs-latency & end-to-end HTTP serving",
        "platform": platform.platform(),
        "model_backend": base_settings.model_backend,
        "encoder": models.fingerprint,
        "reranker": f"{base_settings.reranker_model}@{base_settings.reranker_revision}",
        "cpu_threads": base_settings.cpu_threads,
        "hnsw": hnsw,
        "http": http,
    }
    (args.evidence_dir / "manifest.json").write_text(json.dumps(payload, indent=2) + "\n")
    args.static_out.write_text(json.dumps(payload, indent=2) + "\n")
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
