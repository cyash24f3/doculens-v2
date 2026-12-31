import logging
import threading
import time
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, File, Form, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select, text

from doculens.api.auth import authenticate, bearer, permitted, require_admin
from doculens.api.contracts import AnswerResponse, SearchRequest, SearchResponse, UploadResponse
from doculens.api.public_answers import PublicAnswers
from doculens.config import Settings
from doculens.errors import DomainError
from doculens.generation.service import Answerer
from doculens.ingestion.worker import Worker
from doculens.observability.telemetry import Metrics, configure
from doculens.retrieval.models import Models
from doculens.retrieval.search import METHODS, Retriever
from doculens.storage.database import Database
from doculens.storage.models import Experiment, Job, Trace, uid
from doculens.storage.repository import Repository

log = logging.getLogger(__name__)
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
WEB = Path(__file__).parents[1] / "web"


def create_app(
    settings: Settings | None = None, database=None, models=None, answerer=None
) -> FastAPI:
    settings = settings or Settings()
    db = database or Database(settings)
    model_manager = models or Models(settings)
    repo = Repository(db, settings)
    retriever = Retriever(settings, model_manager, repo=repo)
    generator = answerer or Answerer(settings)
    metrics = Metrics()
    public_answers = PublicAnswers(settings)
    configure(settings.log_level)
    worker_stop = threading.Event()
    worker_thread = None

    def process_jobs():
        worker = Worker(repo, model_manager)
        while not worker_stop.is_set():
            try:
                if worker.run_once():
                    continue
            except Exception:
                log.warning("embedded_worker_iteration_failed")
            worker_stop.wait(1)

    @asynccontextmanager
    async def lifespan(app):
        nonlocal worker_thread
        # Heavy initialization runs in a worker thread, never on the event loop.
        from starlette.concurrency import run_in_threadpool

        await run_in_threadpool(model_manager.initialize)
        with db.transaction() as session:
            session.execute(text("SELECT revision FROM workspaces LIMIT 1"))
        worker_stop.clear()
        if settings.embedded_worker:
            worker_thread = threading.Thread(
                target=process_jobs, name="doculens-worker", daemon=True
            )
            worker_thread.start()
        try:
            yield
        finally:
            worker_stop.set()
            if worker_thread:
                await run_in_threadpool(worker_thread.join, 30)
            if generator.provider is not None and hasattr(generator.provider, "close"):
                generator.provider.close()
            db.engine.dispose()

    app = FastAPI(
        title="FolioLens",
        version="0.1.0",
        lifespan=lifespan,
        description="Evidence-grounded retrieval and generation. Fixture responses are scripted demo behavior.",
    )
    if settings.public_provider_enabled and not settings.admin_token:
        # The public Pages client never sends credentials or accesses private data.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["https://cyash24f3.github.io"],
            allow_methods=["GET", "POST"],
            allow_headers=["Content-Type"],
        )
    app.state.settings, app.state.repo, app.state.models = settings, repo, model_manager
    app.state.retriever, app.state.answerer = retriever, generator
    app.mount("/static", StaticFiles(directory=WEB / "static"), name="static")
    templates = Jinja2Templates(directory=WEB / "templates")

    @app.exception_handler(DomainError)
    async def domain_error(request, exc):
        return JSONResponse(
            status_code=exc.status,
            headers={"Retry-After": str(exc.retry_after)} if exc.retry_after else None,
            content={
                "error": {"code": exc.code, "message": exc.message},
                "request_id": request.state.request_id,
            },
        )

    @app.middleware("http")
    async def bounded_requests(request: Request, call_next):
        request.state.request_id = uid()
        started = time.perf_counter()
        if request.method in {"POST", "PUT", "PATCH"}:
            limit = (
                settings.upload_bytes + 65536 if request.url.path == "/api/v1/documents" else 16384
            )
            parts, size = [], 0
            async for part in request.stream():
                size += len(part)
                if size > limit:
                    return JSONResponse(
                        status_code=413,
                        content={
                            "error": {
                                "code": "request_too_large",
                                "message": "Request body exceeds limit",
                            }
                        },
                    )
                parts.append(part)
            request._body = b"".join(parts)
        response = await call_next(request)
        elapsed = (time.perf_counter() - started) * 1000
        metrics.observe(response.status_code, elapsed)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        log.info(
            "request_completed",
            extra={
                "request_id": request.state.request_id,
                "status": response.status_code,
                "total_ms": elapsed,
            },
        )
        return response

    def identity(request: Request, credentials: Credentials) -> bool:
        return authenticate(request, credentials)

    Admin = Annotated[bool, Depends(identity)]

    @app.api_route(
        "/", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False
    )
    def index(request: Request):
        return templates.TemplateResponse(request=request, name="index.html", context={})

    @app.get("/api/v1/health")
    def health():
        return {"status": "ok", "service": "doculens"}

    @app.get("/api/v1/readiness")
    def ready():
        try:
            with db.transaction() as session:
                session.execute(text("SELECT revision FROM workspaces LIMIT 1"))
        except Exception:
            return JSONResponse(
                status_code=503, content={"status": "not_ready", "database": "unavailable"}
            )
        diagnostics = (
            generator.provider.diagnostics()
            if generator.provider is not None and hasattr(generator.provider, "diagnostics")
            else []
        )
        states = [item["status"] for item in diagnostics]
        connectivity = (
            "available"
            if "available" in states
            else "unavailable"
            if states and all(s == "unavailable" for s in states)
            else "unverified"
        )
        payload = {
            "status": "ready" if model_manager.loaded else "not_ready",
            "database": "available",
            "models": "initialized" if model_manager.loaded else "not_initialized",
            "generation_mode": settings.generation_mode,
            "public_provider_enabled": settings.public_provider_enabled,
            "public_answers_per_day": settings.public_answers_per_day
            if settings.public_provider_enabled
            else None,
            "public_answer_interval_seconds": settings.public_answer_interval_seconds
            if settings.public_provider_enabled
            else None,
            "admin_enabled": bool(settings.admin_token),
            "provider_connectivity": connectivity
            if settings.generation_mode == "provider"
            else "not_applicable",
            "embedded_worker": bool(worker_thread and worker_thread.is_alive()),
        }

        return JSONResponse(status_code=200 if model_manager.loaded else 503, content=payload)

    @app.get("/api/v1/config")
    def public_configuration():
        return {
            "model_backend": settings.model_backend,
            "embedding_model": model_manager.fingerprint,
            "generation_mode": settings.generation_mode,
            "generation_model": settings.gemini_model
            if settings.gemini_api_key
            else settings.provider_model or None,
            "generation_models": [p["model"] for p in generator.provider.diagnostics()]
            if generator.provider is not None and hasattr(generator.provider, "diagnostics")
            else [],
            "public_provider_enabled": settings.public_provider_enabled,
            "public_answers_per_day": settings.public_answers_per_day,
            "public_answer_interval_seconds": settings.public_answer_interval_seconds,
            "admin_enabled": bool(settings.admin_token),
            "default_method": "adaptive",
            "upload_limit_bytes": settings.upload_bytes,
            "fixture_questions": [
                "Can I return an opened product after 20 days?",
                "Is delivery to Antarctica guaranteed?",
                "How long is the Harbor warranty?",
            ],
        }

    @app.post("/api/v1/documents", response_model=UploadResponse, status_code=202)
    async def upload(
        request: Request,
        admin: Admin,
        file: Annotated[UploadFile, File()],
        title: Annotated[str, Form(min_length=1, max_length=200)],
        corpus: Annotated[Literal["sample", "private"], Form()] = "private",
        label: Annotated[str, Form(max_length=80)] = "v1",
        document_id: Annotated[str | None, Form()] = None,
        effective_date: Annotated[date | None, Form()] = None,
        source_locator: Annotated[str | None, Form(max_length=500)] = None,
        document_type: Annotated[str, Form(max_length=50)] = "documentation",
        tags: Annotated[str, Form(max_length=500)] = "",
    ):
        require_admin(admin)
        raw = await file.read(settings.upload_bytes + 1)
        from starlette.concurrency import run_in_threadpool

        return await run_in_threadpool(
            repo.upload,
            permitted(corpus, admin),
            raw,
            file.filename or "",
            file.content_type or "",
            title.strip(),
            label,
            document_id,
            document_type,
            [t.strip() for t in tags.split(",") if t.strip()],
            effective_date.isoformat() if effective_date else None,
            source_locator,
        )

    @app.get("/api/v1/documents")
    def documents(
        admin: Admin,
        corpus: Literal["sample", "private"] = "sample",
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=100),
    ):
        return {
            "documents": repo.documents(permitted(corpus, admin), offset, limit),
            "offset": offset,
            "limit": limit,
        }

    @app.get("/api/v1/documents/{document_id}")
    def document(document_id: str, admin: Admin, corpus: Literal["sample", "private"] = "sample"):
        versions = repo.versions(permitted(corpus, admin), document_id)
        return {"document_id": document_id, "versions": versions}

    @app.get("/api/v1/documents/{document_id}/versions")
    def versions(document_id: str, admin: Admin, corpus: Literal["sample", "private"] = "sample"):
        return {"versions": repo.versions(permitted(corpus, admin), document_id)}

    @app.delete("/api/v1/documents/{document_id}", status_code=204)
    def remove(document_id: str, admin: Admin, corpus: Literal["sample", "private"] = "private"):
        require_admin(admin)
        repo.remove(permitted(corpus, admin), document_id)
        retriever.clear()
        public_answers.clear()

    @app.get("/api/v1/jobs/{job_id}")
    def job_status(job_id: str, admin: Admin, corpus: Literal["sample", "private"] = "private"):
        require_admin(admin)
        return repo.job(permitted(corpus, admin), job_id)

    @app.post("/api/v1/jobs/{job_id}/retry", status_code=202)
    def retry(job_id: str, admin: Admin, corpus: Literal["sample", "private"] = "private"):
        require_admin(admin)
        repo.retry(permitted(corpus, admin), job_id)
        return {"status": "queued"}

    def prepare_search(body: SearchRequest, admin: bool):
        scope = permitted(body.corpus, admin)
        if len(model_manager.offsets(body.question)) > model_manager.max_tokens - 2:
            raise DomainError(
                "question_model_limit", "Question exceeds embedding model input limit"
            )
        return repo.snapshot(scope, body.document_ids)

    def run_search(body: SearchRequest, admin: bool):
        snap_started = time.perf_counter()
        snapshot = prepare_search(body, admin)
        snap_ms = (time.perf_counter() - snap_started) * 1000
        result = retriever.search(snapshot, body.question, body.method, body.top_k)
        result.timings["snapshot_load_ms"] = snap_ms
        return result

    @app.post("/api/v1/search", response_model=SearchResponse)
    def search(body: SearchRequest, request: Request, admin: Admin):
        started = time.perf_counter()
        result = run_search(body, admin)
        result.timings["total_ms"] = (time.perf_counter() - started) * 1000
        response = {
            "request_id": request.state.request_id,
            "corpus_revision": result.snapshot.revision,
            "corpus_manifest": result.snapshot.manifest,
            "method": body.method,
            "decision": result.stages.get("decision"),
            "embedding_model": model_manager.fingerprint,
            "results": [h.public() for h in result.hits],
            "timings": result.timings,
        }
        repo.save_trace(
            result.snapshot, request.state.request_id, {"search": response, "stages": result.stages}
        )
        return response

    @app.post("/api/v1/developer/compare")
    def compare(body: SearchRequest, request: Request, admin: Admin):
        require_admin(admin)
        snapshot = prepare_search(body, admin)
        comparisons = []
        for method in METHODS:
            result = retriever.search(snapshot, body.question, method, body.top_k, use_cache=False)
            comparisons.append(
                {
                    "method": method,
                    "corpus_revision": snapshot.revision,
                    "results": [h.public() for h in result.hits],
                    "timings": result.timings,
                    "stages": result.stages,
                }
            )
        response = {
            "request_id": request.state.request_id,
            "corpus_revision": snapshot.revision,
            "corpus_manifest": snapshot.manifest,
            "comparisons": comparisons,
        }
        repo.save_trace(snapshot, request.state.request_id, {"comparison": response})
        return response

    @app.post("/api/v1/answers", response_model=AnswerResponse)
    def answer(body: SearchRequest, request: Request, admin: Admin):
        started = time.perf_counter()
        snap_started = time.perf_counter()
        snapshot = prepare_search(body, admin)
        snap_ms = (time.perf_counter() - snap_started) * 1000
        public = settings.generation_mode == "provider" and not admin
        if public and not settings.public_provider_enabled:
            require_admin(admin)
        result = retriever.search(snapshot, body.question, body.method, settings.candidate_limit)
        result.timings["snapshot_load_ms"] = snap_ms
        if public:
            response, trace = public_answers.answer(
                generator, body, result, request.state.request_id
            )
        else:
            response, trace = generator.answer(body.question, result, request.state.request_id)
        metrics.observe_generation(response["status"])
        response["timings"]["total_ms"] = (time.perf_counter() - started) * 1000
        repo.save_trace(result.snapshot, request.state.request_id, {"answer": response, **trace})
        return response

    @app.get("/api/v1/evidence/{chunk_id}")
    def evidence(
        chunk_id: str,
        admin: Admin,
        corpus: Literal["sample", "private"] = "sample",
        history: bool = False,
    ):
        if history:
            require_admin(admin)
        return repo.get_evidence(permitted(corpus, admin), chunk_id, history)

    @app.get("/api/v1/developer/traces/{trace_id}")
    def trace(trace_id: str, admin: Admin):
        require_admin(admin)
        with db.transaction() as session:
            trace = session.get(Trace, trace_id)
            if not trace or trace.created_at < time.time() - settings.trace_retention_days * 86400:
                raise DomainError("trace_not_found", "Trace not found or expired", 404)
            return {
                "id": trace.id,
                "created_at": trace.created_at,
                "workspace": trace.workspace,
                **trace.payload,
            }

    @app.get("/api/v1/developer/experiments")
    def experiments(admin: Admin, limit: int = Query(20, ge=1, le=100)):
        require_admin(admin)
        with db.transaction() as session:
            return {
                "experiments": [
                    {
                        "id": e.id,
                        "created_at": e.created_at,
                        "manifest": e.manifest,
                        "summary": e.summary,
                    }
                    for e in session.scalars(
                        select(Experiment).order_by(Experiment.created_at.desc()).limit(limit)
                    )
                ]
            }

    @app.get("/api/v1/developer/metrics")
    def operational_metrics(admin: Admin):
        require_admin(admin)
        with db.transaction() as session:
            states = dict(
                session.execute(select(Job.state, func.count()).group_by(Job.state)).all()
            )
        return {
            **metrics.snapshot(),
            "ingestion_job_counts": states,
            "models": model_manager.memory,
        }

    @app.get("/api/v1/developer/providers")
    def provider_status(admin: Admin):
        require_admin(admin)
        return {
            "providers": generator.provider.diagnostics()
            if generator.provider is not None and hasattr(generator.provider, "diagnostics")
            else []
        }

    return app
