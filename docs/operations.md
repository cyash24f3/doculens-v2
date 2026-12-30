# Current local and hosted operation

Updated 2026-12-30. Earlier evidence is retained with its original model and
prompt version; it is not a measurement of this update.

## Local server

Install with `uv sync --frozen --python 3.12`. Keep credentials in the ignored
`.env` file with mode 0600. Recommended settings are:

```dotenv
GEMINI_API_KEY=<your free-tier Google AI Studio key>
DOCULENS_MODEL_BACKEND=onnx
DOCULENS_GENERATION_MODE=provider
DOCULENS_CONTEXT_TOKENS=16384
DOCULENS_ANSWER_TOKENS=2048
DOCULENS_CONTEXT_CHUNKS=8
DOCULENS_PROVIDER_TIMEOUT=60
DOCULENS_PUBLIC_PROVIDER_ENABLED=true
```

Run `uv run doculens start`, then open http://127.0.0.1:8000. This runs migrations,
seeding, the API and an ingestion worker. Public access covers sample documents;
private ingestion, replacement, deletion and diagnostics require the administrator
token. Set `DOCULENS_ADMIN_TOKEN` or use the generated private
`var/admin-token.txt`. Keep the HTTP listener on loopback unless protected by TLS.

`uv run doculens doctor` checks database/model setup and provider credentials.
Model-list access does not prove available generation capacity. Protected
`GET /api/v1/developer/providers` shows recent provider outcomes. Health checks
never call external generators or consume their quotas.

## Generator selection and free limits

With `GEMINI_API_KEY`, the order is Gemini 3.5 Flash-Lite, Gemini 3.1 Flash-Lite,
Gemini 3.6 Flash and then the configured compatible provider. Set
`DOCULENS_GEMINI_MODEL` or `DOCULENS_GEMINI_FALLBACK_MODELS` (a JSON list) to change
the Gemini models. A compatible fallback uses the existing
`DOCULENS_PROVIDER_URL`, `DOCULENS_PROVIDER_MODEL` and
`DOCULENS_PROVIDER_API_KEY` settings. Without a Gemini key, that compatible
provider remains the only configured generator.

Gemini uses its native generateContent JSON mode, uppercase LOW thinking level,
bounded responses, and application-side Pydantic/citation validation. This avoids
the nested-schema rejection observed through the compatibility endpoint. Groq
and Ollama retain the compatible chat-completions adapter. No credential is
returned through public configuration or stored in a trace.

Authentication, capacity and quota failures can fall back to the next configured
provider. A quota rejection establishes a cooldown using its retry information.
Malformed generated answers receive one bounded repair, rather than being
silently accepted. The actual model is returned and displayed.

Account limits apply independently of the app budget. The public sample has
no mandatory delay between questions. After 100 new generation requests per
UTC day, it continues serving cached answers and source passages. A provider
cooldown, a full queue or an invalid response also leaves source search available.
The browser handles an upstream HTTP 429 on the answer endpoint by trying
source search once. Keep private data out of the public demo.

## Answer reliability

Context selection preserves retrieval rank, removes strong overlap and obeys the
chunk/token budget; it no longer drops a third necessary passage solely because
it belongs to the same document. This can let one document dominate a request,
so evaluate broad multi-document questions separately.

For provider answers, every claim needs a verbatim quote per cited ID. Numeric values and time units are checked against those quotes. Targeted checks flag unsupported named entities and time guarantees. For answered proposals, explicit provided/only-if/unless/except-when/subject-to
qualifications in cited passages must be preserved in claim text. A valid quote
alone cannot make an incomplete claim pass. This is a conservative wording check
with bounded repair, not a semantic entailment judge. Other omissions and wrong
interpretations can still occur.

## Docker and PostgreSQL

`docker compose up --build -d` starts persistent PostgreSQL/pgvector, migration,
seed, API and a separate worker. Open http://127.0.0.1:8001. Compose passes Gemini,
provider/token options and context budgets from `.env`. It uses the same admin
credential. Volumes survive normal restarts; do not use `down -v` to restart.
The CLI's embedded worker is for `start`; Compose keeps the dedicated worker.

## Public sample and recovery

Use [the Pages app](https://cyash24f3.github.io/doculens-v2/) for assessments. A Cloudflare challenge can return HTTP 429 for the entire Render domain before FastAPI runs. GitHub Pages serves the interface, versioned sample and benchmark files independently. The public client tries Render for live retrieval and generation. It sends no credentials. Document selections map by file hash and fail closed to the local selection if versions differ.

If Render is unreachable, the browser uses BM25 over local word windows for 60 seconds before trying the service on the next request. Three saved Gemini examples are available only for exact, unfiltered example questions. Other questions show source matches. These responses carry explicit labels. The fallback covers public sample text only. Browser keyword search uses a separate index from the timed ONNX runs.

The Pages workflow publishes only the generated `outputs/pages` directory. Run `uv run python scripts/build_pages.py` then `uv run python scripts/pages_smoke.py` with Playwright Chromium installed to verify the blocked-host path. The smoke test also accepts a deployed Pages URL. No provider or database access is required for the build.

## Existing public Render service

The service is https://yash-doculens-v2.onrender.com. `GEMINI_API_KEY` is a Render
secret; the existing Groq credential remains the compatible fallback. The public
service disables administration and private uploads because its free filesystem
is disposable. The sample corpus is recreated during a build. Persistent private
operation is provided by the Docker deployment, not this free public instance.
An always-on host and durable hosted uploads require different hosting resources;
the application does not purchase them.

The Blueprint specifies `/api/v1/readiness`. The existing connector-created
service currently uses Render's TCP startup check. A public-repository URL needs
a manual deploy even if its service metadata says autoDeploy is enabled. After
pushing, inspect the deploy list and trigger only if no automatic deploy began.
Wait for the intended commit to be live, then verify answers and source access.

## Verification

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy src/doculens
uv run pytest -q
uv run python scripts/hosted_smoke.py --url https://yash-doculens-v2.onrender.com --output outputs/hosted-check
```

The hosted smoke checks real generated supported/missing/conflict statuses,
required return conditions, citation resolution, anonymous access restrictions,
all retrieval methods, consecutive requests, answer reuse and mobile UI. It consumes three shared answer
slots. Browser fixture smoke output defaults to `outputs/` so it does not
overwrite historical evidence.
