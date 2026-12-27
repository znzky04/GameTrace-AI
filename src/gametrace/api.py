import json
import logging
from collections.abc import Callable, Generator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from gametrace.config import Settings, get_settings
from gametrace.database import build_session_factory, create_schema
from gametrace.lab_runtime import LabRuntime
from gametrace.lab_web import attach_lab
from gametrace.llm import DiagnosisClient, OpenAICompatibleDiagnosisClient
from gametrace.log_models import LogComparison, LogTimelineItem
from gametrace.metering import MeteredTransport
from gametrace.parser import LogValidationError, parse_jsonl
from gametrace.reports import pretty_json_report, report_markdown
from gametrace.repository import NotFoundError, Repository
from gametrace.rule_template import template_diagnosis
from gametrace.schemas import (
    AnalyzeRequest,
    AnalyzeResponse,
    ComparisonRequest,
    FeedbackRequest,
    FindingRead,
    HealthResponse,
    RunRead,
)
from gametrace.service import COMPARABLE_STATES, AnalysisService, ComparisonNotReadyError

PACKAGE_DIR = Path(__file__).resolve().parent
logger = logging.getLogger("gametrace.request")


class AppContainer:
    def __init__(
        self,
        settings: Settings,
        session_factory: sessionmaker[Session],
        llm_client: DiagnosisClient | None,
    ):
        self.settings = settings
        self.session_factory = session_factory
        self.llm_client = llm_client
        self.analyzing_runs: set[str] = set()


def create_app(
    settings: Settings | None = None,
    *,
    llm_client: DiagnosisClient | None = None,
    lab_workspace: Path | None = None,
    lab_runner: Callable[[], dict] | None = None,
    lab_runtime: LabRuntime | None = None,
) -> FastAPI:
    app_settings = settings or get_settings()
    session_factory = build_session_factory(app_settings.database_url)
    if llm_client is None and app_settings.llm_base_url and app_settings.llm_model:
        llm_client = OpenAICompatibleDiagnosisClient(
            app_settings, MeteredTransport(session_factory, app_settings)
        )
    container = AppContainer(app_settings, session_factory, llm_client)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        create_schema(session_factory)
        try:
            yield
        finally:
            if lab_runtime is not None:
                await run_in_threadpool(lab_runtime.close)

    app = FastAPI(
        title="GameTrace AI",
        version="0.1.0",
        description="Evidence-grounded game service log diagnosis and release regression analysis.",
        lifespan=lifespan,
    )
    app.state.container = container
    app.mount("/static", StaticFiles(directory=PACKAGE_DIR / "static"), name="static")
    templates = Jinja2Templates(directory=PACKAGE_DIR / "templates")
    attach_lab(app, templates, lab_workspace, lab_runner, lab_runtime)

    def get_session() -> Generator[Session, None, None]:
        session = container.session_factory()
        try:
            yield session
        finally:
            session.close()

    def get_repository(session: Session = Depends(get_session)) -> Repository:
        return Repository(session)

    @app.exception_handler(NotFoundError)
    async def not_found_handler(_: Request, exc: NotFoundError):
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(ComparisonNotReadyError)
    async def comparison_not_ready(_: Request, exc: ComparisonNotReadyError):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(LogValidationError)
    async def validation_handler(_: Request, exc: LogValidationError):
        return JSONResponse(
            status_code=422,
            content={"detail": [item.model_dump(mode="json") for item in exc.issues]},
        )

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or f"web-{id(request):x}"
        started = perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        logger.info(
            json.dumps(
                {
                    "event": "request_completed",
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": response.status_code,
                    "duration_ms": round((perf_counter() - started) * 1000, 2),
                }
            )
        )
        return response

    @app.get("/health", response_model=HealthResponse)
    def health(session: Session = Depends(get_session)) -> HealthResponse:
        session.execute(text("SELECT 1"))
        return HealthResponse(
            status="ok",
            database="ok",
            llm_configured=app_settings.llm_configured,
            timestamp=datetime.now(UTC),
        )

    @app.get("/api/v1/runs", response_model=list[RunRead])
    def list_runs(repository: Repository = Depends(get_repository)) -> list[RunRead]:
        return repository.list_runs()

    @app.post("/api/v1/runs", response_model=RunRead, status_code=201)
    async def create_run(
        release_version: str = Form(min_length=1, max_length=64),
        description: str = Form(default="", max_length=500),
        log_file: UploadFile = File(),
        repository: Repository = Depends(get_repository),
    ) -> RunRead:
        content = await log_file.read(app_settings.max_upload_bytes + 1)
        events = parse_jsonl(
            content,
            max_upload_bytes=app_settings.max_upload_bytes,
            max_events=app_settings.max_events_per_run,
        )
        return repository.create_run(release_version, description, events)

    @app.get("/api/v1/runs/{run_id}", response_model=RunRead)
    def get_run(run_id: str, repository: Repository = Depends(get_repository)) -> RunRead:
        return repository.get_run(run_id)

    @app.post("/api/v1/runs/{run_id}/analyze", response_model=AnalyzeResponse)
    async def analyze_run(
        run_id: str,
        payload: AnalyzeRequest,
        repository: Repository = Depends(get_repository),
    ) -> AnalyzeResponse:
        # This local app runs a single event loop. Keep one analysis per run across model awaits.
        if run_id in container.analyzing_runs:
            raise HTTPException(status_code=409, detail="Analysis for this run is in progress.")
        service = AnalysisService(repository, app_settings, container.llm_client)
        container.analyzing_runs.add(run_id)
        try:
            return await service.analyze(run_id, use_llm=payload.use_llm)
        finally:
            container.analyzing_runs.discard(run_id)

    @app.get("/api/v1/runs/{run_id}/findings", response_model=list[FindingRead])
    def get_findings(
        run_id: str, repository: Repository = Depends(get_repository)
    ) -> list[FindingRead]:
        return repository.list_findings(run_id)

    @app.get(
        "/api/v1/findings/{finding_id}/timeline",
        response_model=list[LogTimelineItem],
    )
    def get_finding_timeline(
        finding_id: str, repository: Repository = Depends(get_repository)
    ) -> list[LogTimelineItem]:
        return repository.get_evidence_timeline(finding_id)

    @app.patch("/api/v1/findings/{finding_id}", response_model=FindingRead)
    def set_feedback(
        finding_id: str,
        payload: FeedbackRequest,
        repository: Repository = Depends(get_repository),
    ) -> FindingRead:
        service = AnalysisService(repository, app_settings, container.llm_client)
        return service.set_feedback(finding_id, payload.review_status)

    @app.post("/api/v1/comparisons", response_model=LogComparison)
    def compare_runs(
        payload: ComparisonRequest,
        repository: Repository = Depends(get_repository),
    ) -> LogComparison:
        service = AnalysisService(repository, app_settings, container.llm_client)
        return service.compare(payload.baseline_run_id, payload.candidate_run_id)

    @app.get("/comparisons", response_class=HTMLResponse, include_in_schema=False)
    def comparison_page(
        request: Request,
        baseline_run_id: str | None = None,
        candidate_run_id: str | None = None,
        repository: Repository = Depends(get_repository),
    ):
        comparison = None
        comparison_error = None
        baseline_run = None
        candidate_run = None
        if baseline_run_id and candidate_run_id:
            service = AnalysisService(repository, app_settings, container.llm_client)
            try:
                comparison = service.compare(baseline_run_id, candidate_run_id)
            except ComparisonNotReadyError as exc:
                comparison_error = exc
            else:
                baseline_run = repository.get_run(baseline_run_id)
                candidate_run = repository.get_run(candidate_run_id)
        return templates.TemplateResponse(
            request=request,
            name="comparison.html",
            status_code=409 if comparison_error else 200,
            context={
                "runs": repository.list_runs(),
                "comparison": comparison,
                "comparison_error": comparison_error,
                "comparable_states": COMPARABLE_STATES,
                "baseline_run": baseline_run,
                "candidate_run": candidate_run,
                "baseline_run_id": baseline_run_id,
                "candidate_run_id": candidate_run_id,
            },
        )

    @app.get("/api/v1/runs/{run_id}/report")
    def export_report(
        run_id: str,
        format: str = "markdown",
        repository: Repository = Depends(get_repository),
    ):
        run = repository.get_run(run_id)
        findings = repository.list_findings(run_id)
        headers = {"Content-Disposition": f'attachment; filename="gametrace-{run_id}.{format}"'}
        if format == "json":
            return PlainTextResponse(
                pretty_json_report(run, findings), media_type="application/json", headers=headers
            )
        if format != "markdown":
            raise HTTPException(status_code=400, detail="format must be markdown or json")
        return PlainTextResponse(
            report_markdown(run, findings), media_type="text/markdown", headers=headers
        )

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def home(request: Request, repository: Repository = Depends(get_repository)):
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={"runs": repository.list_runs(), "llm_configured": app_settings.llm_configured},
        )

    @app.get("/runs/{run_id}", response_class=HTMLResponse, include_in_schema=False)
    def run_page(
        request: Request,
        run_id: str,
        repository: Repository = Depends(get_repository),
    ):
        findings = repository.list_findings(run_id)
        return templates.TemplateResponse(
            request=request,
            name="run.html",
            context={
                "run": repository.get_run(run_id),
                "findings": findings,
                "rule_templates": {item.id: template_diagnosis(item) for item in findings},
                "finding_timelines": {
                    finding.id: repository.get_evidence_timeline(finding.id) for finding in findings
                },
                "llm_configured": app_settings.llm_configured,
            },
        )

    return app


def __getattr__(name: str):
    """Preserve uvicorn gametrace.api:app without loading .env on factory imports."""
    if name != "app":
        raise AttributeError(name)
    default = create_app()
    globals()["app"] = default
    return default
