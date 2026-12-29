# FolioLens

Search versioned documents and open the exact passage behind an answer. Compare BM25, MiniLM, hybrid search and reranking. A failed update leaves the previous document version available.

[Demo](https://yash-doculens-v2.onrender.com/) · [Benchmark](docs/evidence/retrieval-test/report.md) · [Architecture](docs/architecture.md)

Try **Opened product returns** and check the answer against its citations. The public workspace uses sample documents. Use fictional questions only.

## Run locally

```sh
uv sync --frozen --python 3.12
uv run doculens demo
```

Open [localhost:8000](http://127.0.0.1:8000). The default demo uses deterministic fixtures and scripted answers. Use `uv run doculens demo --real-models` for model-based retrieval. The CLI is named `doculens`.

[Provider and PostgreSQL setup](docs/deployment.md) · [API](docs/api-examples.md) · [Access controls](docs/security.md) · [Notices](THIRD_PARTY_NOTICES.md)
