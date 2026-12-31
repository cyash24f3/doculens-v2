# Architecture and invariants

```mermaid
flowchart LR
  Browser[Browser: Search / Documents / Sources / Benchmarks / Developer] --> API[FastAPI: validated scope]
  API --> DB[(SQLAlchemy: PostgreSQL + vector / SQLite)]
  Worker[Durable ingestion worker] --> DB
  Worker --> Files[Generated file keys]
  Worker --> Encoder[Pinned MiniLM]
  API --> Snapshot[Materialized corpus snapshot]
  Snapshot --> Lex[BM25]
  Snapshot --> Dense[Exact normalized vector scan]
  Lex --> Gate{Adaptive decision}
  Dense --> Gate
  Gate -->|Confident| Context
  Gate -->|Uncertain| RRF[Rank fusion]
  Snapshot --> Cache[Scope-bound semantic ranking cache]
  Cache -->|Hit| Context
  Lex --> RRF
  Dense --> RRF
  RRF --> Rerank[Optional cross-encoder]
  RRF --> Context[Budgeted source context]
  Rerank --> Context
  Context --> Provider[Gemini or compatible provider]
  Provider --> Validate[Schema / IDs / quotes / final eligibility]
  Validate --> Browser
  Snapshot --> Evaluation[Frozen benchmark runner]
```

`config.py` owns typed limits and model revisions. `Models` owns a process's encoder, lazy reranker, model-load lock, inference semaphore, and measured RSS. FastAPI's synchronous search/generation routes run in its thread pool; model initialization and upload repository work are explicitly moved off the async event loop. Two Torch CPU threads and one inference slot are defaults. Separate API and worker processes each load their own necessary model, so process memory must be added when sizing a deployment.

PostgreSQL/pgvector is canonical persistent storage. The vector column stores 384-dimensional vectors with an HNSW cosine index (`ix_chunks_embedding_hnsw`, `m=16`, `ef_construction=64` via migration `0003_pgvector_hnsw`). By default (`DOCULENS_VECTOR_SEARCH_BACKEND=memory`), both SQLite and PostgreSQL materialize the authorized corpus snapshot and perform exact NumPy cosine search; setting `DOCULENS_VECTOR_SEARCH_BACKEND=pgvector` on PostgreSQL routes dense retrieval through `Repository.dense_pgvector` with configurable `DOCULENS_PGVECTOR_EF_SEARCH` (default 40) and records `pgvector_roundtrip_ms` and `snapshot_load_ms` in request timings.

Structure-aware ingestion (`parsing.py`, `chunking.py`) supports Markdown pipe and RST grid table boundary detection (`preserve_tables=True`) and nested heading breadcrumbs (`hierarchical_sections=True`), while `retrieval/parent.py` (`DOCULENS_PARENT_EXPANSION_ENABLED=true`) expands retrieved child chunks to contiguous same-section parent windows using exact character offsets without duplicating overlapping text. Optional deterministic ONNX NLI entailment verification (`generation/nli.py`, `DOCULENS_NLI_VERIFICATION_ENABLED=true`) scores every `(cited passage/quote, claim)` pair with `cross-encoder/nli-deberta-v3-xsmall` and records per-claim entailment/neutral/contradiction probabilities in the request trace.

SQLite is an explicitly supported local/CI backend. Writers use `BEGIN IMMEDIATE`, foreign keys and WAL are enabled, and explicit read transactions avoid SQLite's legacy non-repeatable implicit reads. PostgreSQL scope writes lock the workspace row; materialized snapshot reads acquire a shared lock. The read transaction captures the active-version manifest and all required chunk text/vectors, then closes. BM25, dense, fusion, reranking, and generation use these copied objects, so no late query can mix versions. A final eligibility check precedes trace persistence and response publication. The provider call never holds a database transaction.

Documents hold logical identity and immutable interpretation metadata. Versions hold sequence, label, effective date, file/extraction hashes, pipeline fingerprint, model provenance, extracted text, states and warnings. The active pointer is updated only during a short fenced promotion transaction. Metadata edits are intentionally unsupported; create a replacement version to change the source locator or effective date. Old ready versions remain immutable history. Ordinary search never includes history; an admin can explicitly inspect a historical chunk.

Version transitions: `pending -> processing -> ready|failed`; explicit retries move `failed -> pending` while attempts remain. Deletion moves every version to `deleted`, clears text/vectors/files and active pointers, and fences its jobs. Ready version content is never edited. A newer upload sequence prevents an older job from replacing its active pointer. The previous active version survives a failed replacement. If two initial uploads race, an older successful build may remain history while the newest is pending; there is no implicit fallback publication of obsolete work.

Jobs use persisted `queued/running/completed/failed` states, attempt counts, expiring leases and random ownership tokens. Claims are serialized by scope and rechecked under a row lock in PostgreSQL. SQLite serializes writers. Every progress update and promotion checks the lease token and expiry. A crashed worker's job can be reclaimed; the obsolete worker cannot publish. Expensive extraction, chunking and embedding happen before chunks are written. All chunks, version readiness and promotion are committed together, so there is no publicly visible staging index to clean up. Abandoned raw-file writes before upload commit can be cleaned with `uv run python scripts/storage_gc.py` after a grace period.

The BM25 cache holds at most four fully built indexes. Keys include authorized scope, active manifest/revision, tokenizer version and parameters. Publication swaps a complete index under a lock. An API deletion clears its process cache; other processes cannot reuse the old manifest key. Captured snapshots are still checked for final eligibility. Query scores have names (`bm25`, `cosine_similarity`, `rrf`, `cross_encoder_score`) and are never probability estimates.

For adaptive requests, the default gate accepts the dense list if its first score reaches 0.40 and either the BM25 winner agrees or the top two cosine scores differ by at least 0.05. A single candidate needs no reranking. Otherwise the cross-encoder scores up to 20 fused candidates. The two cutoffs are heuristics. A strong single result can still omit a second required source.

The dense matrix cache holds up to four manifests. The semantic cache retains up to 128 recent adaptive rankings per process for 300 seconds. Each entry contains a normalized question vector, hashed guard terms, chunk IDs, ranking scores and route. Lookup requires the same authorized manifest, scope, encoder and guard terms, plus at least 0.97 cosine similarity. The guard covers numbers, alphanumeric identifiers and selected English polarity, limit and time words. Similar questions can still mean different things. Set `DOCULENS_SEMANTIC_CACHE_SIZE=0` to disable reuse. The server rehydrates each hit from the current authorized snapshot, applies the requested result limit and checks eligibility at publication. It generates fresh answers and never reuses provider output. Model configuration is fixed for each process.

Context follows retrieval rank, removes overlap greater than 65% of the shorter span, and accepts complete chunks only. It counts the serialized instructions/schema/question/evidence using `cl100k_base`, with answer and message-wrapper reserves. This tokenizer estimate is not exact for Qwen or every compatible provider; configure a larger provider context window and compare returned usage. Traces record selected and excluded IDs and reasons. An overlong query or query/passage pair fails clearly instead of silently truncating.

The provider receives no tools and no credentials in its context. It emits typed claims, evidence IDs, optional exact quotes and missing information. At most one repair call follows validation failure. The application constructs citations from supplied evidence; validates IDs, per-claim association, and whitespace-only quote normalization; and returns distinct statuses for missing evidence, conflict, provider failure and invalid output. Semantic support is assessed separately. The initial 3B model failures and omitted conditions from 7B demonstrate why this distinction matters.

Detailed traces expire after seven days and are admin-only. They include selected context IDs, results, usage and timings, and may include answer/citation excerpts. Deleting any version removes all traces whose corpus snapshot included it, conservatively even if it was not ultimately cited. Client responses already received cannot be revoked. An in-flight response may finish if deletion happens after its final eligibility/persistence transaction; this is the documented linearization point. New requests and evidence/history access cannot retrieve deleted content.
