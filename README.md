# FolioLens

Search versioned documents and check an answer against its source passages. FolioLens combines MiniLM embeddings with BM25 keyword search. Its adaptive mode runs the cross-encoder when the first results are uncertain. A failed document update leaves the previous version searchable.

[Open FolioLens](https://cyash24f3.github.io/doculens-v2/) · [Render service](https://yash-doculens-v2.onrender.com/) · [Walkthrough](docs/demo.md) · [Evaluation](docs/evaluation.md) · [Architecture](docs/architecture.md)

![FolioLens search with the sample library](docs/evidence/adaptive/search.png)

## Retrieval results

| Collection | Method | Hit@5 | Median | p95 |
| --- | --- | ---: | ---: | ---: |
| Sample library | Dense | 95.1% | 1.4 ms | 2.2 ms |
| Sample library | Reranked | 97.1% | 154.5 ms | 230.0 ms |
| Sample library | Adaptive | 97.1% | 2.2 ms | 212.0 ms |
| SciFact | Dense | 73.3% | 22.7 ms | 49.3 ms |
| SciFact | Reranked | 76.3% | 1,567.9 ms | 3,044.1 ms |
| SciFact | Adaptive | 77.0% | 145.1 ms | 2,357.2 ms |

The sample library has 20 documents, 103 answerable questions and 140 timed queries with AI-generated labels. Adaptive search reranked 42 queries. It found at least one relevant passage as often as full reranking, but covered all required evidence less often (90.3% versus 93.2%).

The [SciFact](https://aclanthology.org/2020.emnlp-main.609/) run used 300 claims with human-annotated evidence over 5,183 abstracts. Each document was represented by its first 180 tokens including the title. Adaptive search found a relevant document for two more claims than full reranking. That small difference does not establish superiority.

Both runs used warm CPU retrieval and disabled semantic caching. Local generation ran concurrently with SciFact, so its timings reflect a busy machine. Timings exclude database reads and generation. [Measurements, limitations and reproduction steps](docs/evaluation.md) include all five methods and a separate answer evaluation.

## Multi-page chunking, table preservation & parent expansion

FolioLens preserves Markdown/RST tables and nested heading paths (`chunk(..., preserve_tables=True, hierarchical_sections=True)`) and supports contiguous parent-section context expansion (`expand_hits`). Evaluated with quantized ONNX MiniLM + BM25 hybrid retrieval across **25 full-text QASPER papers** (98,675 words, median 3,570 words/paper, 83 human-annotated questions) and **5 multi-page structured documents with 9 Markdown/RST tables** (including CPython `venv`/`zipfile`, 24 questions):

| Strategy | QASPER Hit@5 | QASPER Full ev.@5 | Table suite Hit@5 | Table integrity | Section splits |
| --- | ---: | ---: | ---: | ---: | ---: |
| Naive fixed (180 / 0) | 33.7% | 19.3% | 83.3% | 20.0% | 32.1% / 12.1% |
| Section + table (96 / 16) | 34.9% | 4.8% | 70.8% | 0.0% | 0.0% |
| Section + table (180 / 32) | 41.0% | 25.3% | 79.2% | 33.3% | 0.0% |
| Section + table (240 / 48) | 36.1% | 22.9% | 87.5% | 73.3% | 0.0% |
| Section (180 / 32) + parent (420 tok) | **41.0%** | **33.7%** | **91.7%** | **86.7%** | **0.0%** |

## PostgreSQL/pgvector HNSW & end-to-end HTTP latency

Migration `0003_pgvector_hnsw` creates `ix_chunks_embedding_hnsw` (`m=16, ef_construction=64`, cosine distance), and `DOCULENS_VECTOR_SEARCH_BACKEND=pgvector` executes top-K ANN queries directly in PostgreSQL (`hnsw.ef_search`). Measured against PostgreSQL 17 + pgvector 0.8.2 on 5,183 ONNX SciFact vectors (1.52 s HNSW build, 10.1 MB index, `EXPLAIN`-verified index scan) vs exact PostgreSQL sequential scan (10.3 ms p50):

| `hnsw.ef_search` | Recall@5 | Recall@20 | SciFact Hit@5 | DB p50 | DB p95 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 10 | 95.0% | 49.9% | 71.7% | 2.7 ms | 3.3 ms |
| 40 (default) | 98.9% | 98.2% | 72.7% | 3.0 ms | 3.6 ms |
| 120 | 99.9% | 99.9% | 73.3% | 3.8 ms | 6.3 ms |
| 200 | 99.9% | 100.0% | 73.3% | 4.0 ms | 5.2 ms |

Over live FastAPI HTTP + PostgreSQL/pgvector (`ef_search=40`, 50 uncached queries/method, 0 failures): `POST /api/v1/search` p50/p95 is **77.3 / 358.0 ms** (adaptive, including ~48 ms snapshot load and ~18.5 ms pgvector round-trip) and **315.0 / 452.8 ms** (reranked). Live `POST /api/v1/answers` with `gemini-3.5-flash-lite` (8/8 completed) measured **5,231 / 6,710 ms** end-to-end HTTP p50/p95 (**23.4 ms** retrieval, **3,636 / 4,772 ms** Gemini SSE TTFT, **4,955 ms** generation).

## Answer quality & deterministic NLI citation audit

Google AI Studio generated 80 answers. Local Qwen 3.5 awarded full credit with the expected status on 77/80, including 19/20 two-document questions. A stricter check requiring complete support and reference matches passed 69/80. Reference citation precision was 93/101 (92.1%) and evidence coverage was 93/95 (97.9%). The model abstained on 15/17 questions with missing information.

To cross-check the LLM judge deterministically without sampling variance, a pinned quantized ONNX NLI model (`cross-encoder/nli-deberta-v3-xsmall`, 53.4 ms/claim CPU) audited all **98 claims** across the 80 Gemini answers and a **30-case audited citation edge-case suite** (`benchmarks/citation_audit_30.jsonl`):

- **80-answer Gemini audit**: 86/98 claims (**87.8%**) deterministically entailed (9 neutral, 3 contradicted), with **83.7% claim-level agreement** (82/98) against Qwen 3.5 9B — surfacing both conservative NLI flags on long paraphrases and 6 false LLM-judge rejections of verbatim quotes.
- **30-case audited edge suite** (omitted qualifications, numeric/unit drift, polarity flips, unsupported guarantees, entity hallucinations, scope extrapolation, and valid paraphrases): **18/18 (100%)** unsupported claims rejected (0 false accepts), **100% precision**, **83.3% recall**, **90.9% F1**, **93.3% accuracy**.

[Inspect all evaluations, raw JSONL evidence, and reproduction commands](docs/evaluation.md).

The hosted demo accepts consecutive questions and reuses validated answers for exact repeats. When AI capacity runs out, it displays matching passages with links to the original sources. The GitHub Pages app also works during Render outages, with browser keyword search across the public documents and three clearly labeled saved Gemini answers.

## Run locally

```sh
uv sync --frozen --python 3.12
uv run doculens demo
```

Open [localhost:8000](http://127.0.0.1:8000). Choose the opened-product question, press **Search sources**, and open the matching passage. **Get answer** uses scripted responses in the default demo. Use `uv run doculens demo --real-models` for model-based retrieval. The public workspace uses sample documents. Use fictional questions only.

[Gemini answer evaluation](docs/evaluation.md#gemini-answer-and-citation-checks) · [Gemini and PostgreSQL setup](docs/deployment.md) · [API](docs/api-examples.md) · [Access controls](docs/security.md) · [Notices](THIRD_PARTY_NOTICES.md)
