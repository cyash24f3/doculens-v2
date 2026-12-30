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

## Answer quality

Google AI Studio generated 80 answers. Local Qwen 3.5 awarded full credit with the expected status on 77/80, including 19/20 two-document questions. A stricter check requiring complete support and reference matches passed 69/80. Reference citation precision was 93/101 (92.1%) and evidence coverage was 93/95 (97.9%). The model abstained on 15/17 questions with missing information. These are automated checks against AI-generated references. [Inspect the answers and limitations](docs/evaluation.md#gemini-answer-and-citation-checks).

The hosted demo accepts consecutive questions and reuses validated answers for exact repeats. When AI capacity runs out, it displays matching passages with links to the original sources. The GitHub Pages app also works during Render outages, with browser keyword search across the public documents and three clearly labeled saved Gemini answers.

## Run locally

```sh
uv sync --frozen --python 3.12
uv run doculens demo
```

Open [localhost:8000](http://127.0.0.1:8000). Choose the opened-product question, press **Search sources**, and open the matching passage. **Get answer** uses scripted responses in the default demo. Use `uv run doculens demo --real-models` for model-based retrieval. The public workspace uses sample documents. Use fictional questions only.

[Gemini answer evaluation](docs/evaluation.md#gemini-answer-and-citation-checks) · [Gemini and PostgreSQL setup](docs/deployment.md) · [API](docs/api-examples.md) · [Access controls](docs/security.md) · [Notices](THIRD_PARTY_NOTICES.md)
