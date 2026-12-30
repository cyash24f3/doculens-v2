# Free build and deployment

The verified full application runs on the user's M5 Air (24 GB RAM, 1 TB storage): CPU-compatible MiniLM and reranking, SQLite or Docker PostgreSQL/pgvector, and optional local Ollama/Qwen. Local engineering/evaluation used no paid service or API key purchase. The public v2 service now also uses Render Free with Google AI Studio and a Groq fallback. Local model files are ignored, outside Git. Only Docker resources named `doculens` belong to this project; unrelated running containers are not changed.

## Local app with Google AI Studio

Create an ignored `.env` with `GEMINI_API_KEY`, `DOCULENS_GENERATION_MODE=provider` and `DOCULENS_MODEL_BACKEND=onnx`. Use `DOCULENS_GEMINI_MODEL` to specify a model available to the key. Leave the compatible provider key blank to use Gemini exclusively. Questions and selected passages are sent to the configured provider. Only use documents you have permission to send there.

Run `uv run doculens start` after installing the locked dependencies. On first start the app creates a local administrator credential in `var/admin-token.txt` if none was configured. Use the account icon to connect. With the same environment, `uv run doculens doctor` checks model and provider availability without generating an answer. The answer evaluator uses local Qwen 3.5 9B via Ollama for independent review. Use `--no-judge` for reference checks alone.

## Persistent local Compose

```bash
uv sync --frozen --python 3.12
# Add only an administrator token to .env if you want protected uploads/developer access.
# Generate a token with Python secrets; do not commit it.
docker compose up --build -d
curl http://127.0.0.1:8001/api/v1/readiness
docker compose ps
```

Default Compose uses explicitly labeled fixture models/answers so startup needs no model download. PostgreSQL listens only on 127.0.0.1:5433, API on 127.0.0.1:8001. Migration and sample seed are completed before API/worker start. Named `database`, `files`, `models`, and `results` volumes preserve content. `docker compose down` keeps volumes; `down -v` deletes them and must be a deliberate data-reset operation. No volume-deleting command was used in this build.

For real local models, set `DOCULENS_MODEL_BACKEND=sentence_transformer` and recreate services. Model fingerprints differ from fixtures, so seed creates new derived versions under the real pipeline before activation. The existing active fixture corpus stays available until each replacement is ready. Set local provider URL to `http://host.docker.internal:11434/v1`, generation mode to `provider`, model to `qwen2.5:7b-instruct`, placeholder key to `ollama`, timeout 120, and token parameter `max_tokens`. Start local Ollama with cloud access disabled and pull only the local model. Live generation requires admin access. CPU Torch wheels are locked for Linux, avoiding unused CUDA downloads.

The nonroot image uses Python 3.12.13 and uv 0.12.1; pgvector image is pinned by digest. The server handles SIGTERM gracefully; ingestion publication is fenced even if a worker is killed before completion. The lease expires after 300 seconds, then another worker may reclaim it subject to the three-attempt budget. To inspect state: `docker compose logs worker`, protected `/api/v1/jobs/{id}`. Actual stage timings are stored on completed jobs after migration 0002; earlier jobs have unknown timing `{}`.

Database backup example (contains potentially private data; keep it outside Git):

```bash
docker compose exec -T db pg_dump -U doculens -d doculens > var/doculens-backup.sql
```

Back up the file volume too. Restore database and raw files consistently; partial restores can leave queued jobs without original files. SQLite is supported for the small local corpus but no automatic SQLite-to-PostgreSQL private-content migration is advertised. Re-ingesting files creates new canonical versions; retaining version identities across backends would require an explicit export/import extension.

## Hosted demonstration on Render

The native Python service is configured by `render.yaml`. `requirements-render.lock` is exported from the same uv lock with Torch/SentenceTransformers pruned; `pip install --no-deps -e .` installs the application without reintroducing those large libraries. ONNX Runtime loads the upstream pinned `onnx/model_quint8_avx2.onnx` encoder/reranker. Mean pooling, normalization, input bounds and real token offsets remain explicit. Quantized vectors have a distinct fingerprint and require freshly derived versions; original float model benchmark results are not treated as this runtime's results.

Build: `pip install --require-hashes -r requirements-render.lock && pip install --no-deps -e . && python scripts/prepare_render.py`. Start: `python scripts/prepare_render.py --serve`. Python 3.12.13; Singapore; plan `free`; one process; one CPU inference slot, two public generation slots; one CPU inference thread. `HF_HOME=.render-cache` retains downloaded pinned weights in the build artifact. The seed is hashed and migrated with the same ingestion pipeline, never replaced by mock search results.

Google AI Studio is primary. Render keeps both provider credentials in its environment. Keep keys out of Git and the browser. The hosted configuration reserves 2,048 of 16,384 tokens for output, selects up to eight passages, caps each provider timeout at 15 seconds and permits one validation repair. The local tokenizer estimates request size.

Public AI generation is limited to 100 new requests per UTC day, with no delay between questions. Repeated questions can reuse a validated answer for 15 minutes within the same selection, ranking and revision. Capacity limits, model throttling and validation failures return ranked source passages with an explicit `sources_only` status. An admitted generation consumes a slot even if it fails. SQLite records reservations across restarts on the same disk. Replacing the disk resets that counter. Provider account limits apply independently.


## Validation after any deployment

Check health/readiness, list the sample documents, ask a real hosted question, open a citation, verify private/developer routes reject anonymous access, restart once and repeat. For full local operation, also upload a private fixture, wait for ready, replace it, fail a replacement, delete it and verify retrieval/evidence/traces cannot access it. See the acceptance checklist and browser smoke script. Do not claim this host's performance measurements as remote capacity.

## Public source and free CI

The public repository uses standard `ubuntu-latest` GitHub-hosted runners. Standard hosted runners are free for public repositories under the current [official runner policy](https://docs.github.com/en/actions/reference/runners/github-hosted-runners). No larger/paid runner or paid GitHub add-on is configured. CI has read-only repository permissions and requires no model-provider secret. The code is published at [cyash24f3/doculens-v2](https://github.com/cyash24f3/doculens-v2). Both hosted CI jobs passed; actual run/commit details and fresh public-clone verification are in the acceptance evidence. The earlier repository and its Render deployment remain separate, as described in `version-boundary.md`.
