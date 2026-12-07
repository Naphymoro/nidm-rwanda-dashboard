from datetime import datetime, timezone
from contextlib import asynccontextmanager
from html import escape as html_escape
import os
import time
from fastapi import FastAPI, UploadFile, File, Depends, HTTPException, Header, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from typing import Any, Dict, List, Optional
from sqlalchemy.orm import Session

from .schemas import EncodingMode, NarrativeRecord, SimulationRequest, SimulationResult, EncodedNarrative, InoculationEncoding
from .ingestion import normalize_text_input, normalize_csv, normalize_pdf
from .encoding import encode_narrative, llm_provider_status, supported_llm_providers
from .inoculation import diagnose_inoculation
from .database import Base, engine, get_db
from . import models
from .evaluation import evaluate_encoding, evaluate_simulation, EncodingEvaluationRequest, SimulationEvaluationRequest
from .modelling import model_assumptions, run_digital_twin
from .pipeline import run_experiment_pipeline
from .security import access_refusal, cors_options, validate_upload_file
from .storage import app_paths, diagnostics, ensure_app_dirs, make_full_backup, make_support_bundle, resource_path
from .validation import VALIDATION_DATASET, evaluate_encoder_against_validation, validation_status
from .cloud_repository import google_repository_status
from .workspaces import (
    WorkspaceCreateRequest,
    WorkspaceUpdateRequest,
    create_workspace,
    duplicate_workspace,
    ensure_default_workspaces,
    export_workspace,
    get_active_workspace,
    get_workspace,
    import_workspace,
    list_workspaces,
    set_active_workspace,
    update_workspace,
)
from .publication_ui import get_publication_html
from .workflow_ui import ACADEMY_HTML, MANUAL_HTML, WORKFLOW_UI_HTML
from .research_ui import RESEARCH_UI_HTML
from .research import router as research_router
from .engine_harness import router as engine_router, harness
from .journey import router as journey_router
from .agent import router as agent_router
from .transcription import router as transcription_router
from .engine_ui import engine_html, ASSETS
from . import durable_mirror
from . import identity
from . import private_rooms
from .sentiment import status as sentiment_status

if os.getenv("NDIM_DESKTOP") == "1" or os.getenv("NDIM_DATA_DIR"):
    ensure_app_dirs()
# On hosts that discard the disk, the host restores the data folder through /__mirror/restore and the default
# workspaces are created after it (see durable_mirror); everywhere else nothing changes.
if not durable_mirror.enabled():
    ensure_default_workspaces()

STRESS_TEST_INSTRUCTIONS_PATH = resource_path("docs", "ndim_stress_test_corpus_instructions.html")
DEMO_VIDEO_HTML_PATH = resource_path("docs", "demo_video", "ndim_engine_demo_video.html")
DEMO_VIDEO_GIF_PATH = resource_path("docs", "demo_video", "ndim_engine_stage_demo.gif")
DEMO_VIDEO_SLIDES_DIR = resource_path("docs", "demo_video", "slides")

try:
    from .api_routes import router as analytics_router
    analytics_import_error = None
except ImportError as exc:
    analytics_router = None
    analytics_import_error = str(exc)

try:
    import multipart  # type: ignore  # noqa: F401
    multipart_available = True
except ImportError:
    multipart_available = False

Base.metadata.create_all(bind=engine)

@asynccontextmanager
async def engine_lifespan(app):
    harness.start()
    durable_mirror.start()
    try:
        yield
    finally:
        harness.stop()


app = FastAPI(title="NDIM Engine API", version=os.getenv("NDIM_VERSION", "0.10.0-alpha.1"), lifespan=engine_lifespan)
app.include_router(research_router)
app.include_router(engine_router)
app.include_router(journey_router)
app.include_router(agent_router)
app.include_router(transcription_router)
from .validation_workshop import router as validation_workshop_router  # guests validate the readers (GET /validate)
app.include_router(validation_workshop_router)
from .sandbox import router as sandbox_router  # counterfactual sandbox (POST /engine/sandbox/counterfactual)
app.include_router(sandbox_router)
from .narrative_lab import router as narrative_lab_router  # narrative coding, clusters of people, graphs
app.include_router(narrative_lab_router)
from .counter_generator import router as counter_generator_router  # POST /engine/sandbox/narratives
app.include_router(counter_generator_router)
from .journey_workflow import router as journey_workflow_router  # human coding, recipes, repeat runs
app.include_router(journey_workflow_router)
app.include_router(private_rooms.router)  # private validation rooms


@app.middleware("http")
async def signed_in_user(request, call_next):
    """Behind Cloudflare Access: the verified email of the person signed in, for this request (identity.py)."""
    email = identity.verify(request.headers.get("cf-access-jwt-assertion")) if identity.configured() else None
    reset = identity.current_email.set(email)
    try:
        refusal = private_rooms.refusal_for_path(request.url.path)
        if refusal:
            return JSONResponse({"detail": refusal[1]}, status_code=refusal[0])
        return await call_next(request)
    finally:
        identity.current_email.reset(reset)


class NameChange(BaseModel):
    name: str = Field(min_length=1, max_length=60)


@app.get("/me")
def who_am_i():
    """The signed-in person (Cloudflare Access), or signed_in false where there are no identities."""
    email = identity.current_email.get()
    if not email:
        return {"signed_in": False, "logout_url": None}
    return {"signed_in": True, **identity.profile(email), "logout_url": "/cdn-cgi/access/logout"}


@app.post("/me/name")
def change_name(body: NameChange):
    email = identity.current_email.get()
    if not email:
        raise HTTPException(404, "No signed-in person here.")
    return {"signed_in": True, **identity.set_name(email, " ".join(body.name.split())), "logout_url": "/cdn-cgi/access/logout"}


@app.middleware("http")
async def hosted_access_lock(request, call_next):
    """Hosted engine with an access token: every route that reads or changes field data needs it (security.access_refusal).
    Added before CORS so a refusal still carries CORS headers and the Studio can show it."""
    refusal = access_refusal(request.method, request.url.path, request.headers)
    if refusal:
        return JSONResponse({"detail": refusal[1]}, status_code=refusal[0],
                            headers={"WWW-Authenticate": "Bearer"} if refusal[0] == 401 else None)
    return await call_next(request)


app.add_middleware(CORSMiddleware, **cors_options())


@app.middleware("http")
async def wait_for_restore(request, call_next):
    """Until the host has restored the data folder, nothing reads it."""
    path = request.url.path
    if durable_mirror.enabled() and not durable_mirror.ready.is_set() and path != "/health" and not path.startswith("/__mirror/"):
        return JSONResponse({"detail": "Restoring saved data. Try again in a few seconds."}, status_code=503,
                            headers={"Retry-After": "5"})
    return await call_next(request)


@app.middleware("http")
async def time_request(request, call_next):
    """The engine's own share of a request, as Server-Timing (the Cloudflare Worker adds its steps in front)."""
    start = time.perf_counter()
    response = await call_next(request)
    response.headers["Server-Timing"] = f"engine;dur={(time.perf_counter() - start) * 1000:.0f}"
    return response


class MirrorRestore(BaseModel):
    files: dict[str, str] = {}
    done: bool = False


class MirrorAck(BaseModel):
    id: str


# The host's routes for keeping the data folder (durable_mirror). The token keeps them private; the Cloudflare Worker
# also refuses /__mirror/ from visitors.
@app.post("/__mirror/restore", include_in_schema=False)
def mirror_restore(payload: MirrorRestore, x_ndim_mirror_token: str | None = Header(default=None)):
    durable_mirror.authorize(x_ndim_mirror_token)
    return durable_mirror.restore_batch(payload.files, payload.done, ensure_default_workspaces)


@app.get("/__mirror/changes", include_in_schema=False)
def mirror_changes(x_ndim_mirror_token: str | None = Header(default=None)):
    durable_mirror.authorize(x_ndim_mirror_token)
    return durable_mirror.changes()


@app.post("/__mirror/ack", include_in_schema=False)
def mirror_ack(payload: MirrorAck, x_ndim_mirror_token: str | None = Header(default=None)):
    durable_mirror.authorize(x_ndim_mirror_token)
    return durable_mirror.ack(payload.id)

if analytics_router:
    app.include_router(analytics_router, prefix="/analytics", tags=["analytics"])

@app.get("/", response_class=HTMLResponse)
def root():
    return HTMLResponse(
        engine_html('studio'),
        headers={
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
        },
    )

@app.get("/workbench", response_class=HTMLResponse)
def research_workbench():
    return HTMLResponse(engine_html('workbench'), headers={"Cache-Control": "no-store"})


@app.get("/engine/assets/{filename}")
def engine_asset(filename: str):
    if filename not in {"engine.css", "engine.js", "engine-overrides.css", "engine-theme.css", "chat.css", "chat.js", "workflow.js"}:
        raise HTTPException(404, "Asset not found")
    return FileResponse(ASSETS / filename, media_type="text/css" if filename.endswith('.css') else "text/javascript",
                        headers={"Cache-Control": "no-store"})


@app.get("/classic-studio", response_class=HTMLResponse)
def classic_studio():
    return HTMLResponse(RESEARCH_UI_HTML, headers={"Cache-Control": "no-store"})


@app.get("/classic-workbench", response_class=HTMLResponse)
def classic_workbench():
    return HTMLResponse(WORKFLOW_UI_HTML, headers={"Cache-Control": "no-store"})

@app.get("/api/status")
def api_status():
    return {
        "message": "NDIM Engine backend running",
        "version": app.version,
        "offline_ready": True,
        "desktop_mode": os.getenv("NDIM_DESKTOP") == "1",
        "database_mode": "environment" if os.getenv("DATABASE_URL") else "local_sqlite",
        "deployment_mode": os.getenv("NDIM_DEPLOYMENT_MODE", "local"),
        "internet_required": False,
    }


@app.get("/health")
def health_check():
    provider_status = llm_provider_status("deterministic")
    return {
        "status": "ok",
        "offline_ready": True,
        "local_storage": diagnostics(create_dirs=True),
        "multipart_uploads": multipart_available,
        "analytics_available": bool(analytics_router),
        "llm_fallback": provider_status,
        "deployment_mode": os.getenv("NDIM_DEPLOYMENT_MODE", "local"),
        "database_required": os.getenv("NDIM_REQUIRE_DATABASE") == "1",
        "mirror": durable_mirror.status(),
        "sentiment": sentiment_status(),
        "warnings": [] if multipart_available else ["CSV/PDF upload parser is unavailable."],
    }


@app.get("/offline/status")
def offline_status():
    return {
        "mode": "offline-first",
        "internet_required": False,
        "local_functions": [
            "text_ingestion",
            "csv_ingestion",
            "pdf_ingestion",
            "deterministic_encoding",
            "ledger",
            "backup",
            "restore_validation",
            "simulation",
            "policy_export",
            "stress_test_corpus",
        ],
        "optional_online_functions": ["user-selected remote LLM providers", "configured Google Drive/Sheets repository links", "future master repository sync"],
    }


@app.get("/repository/google/status")
def repository_google_status():
    return google_repository_status()


@app.get("/workspaces")
def workspaces_list():
    return {"workspaces": private_rooms.visible(list_workspaces())}


@app.post("/workspaces")
def workspaces_create(payload: WorkspaceCreateRequest):
    return create_workspace(payload)


@app.get("/workspaces/active")
def workspaces_active():
    return get_active_workspace()


@app.post("/workspaces/{workspace_id}/set-active")
def workspaces_set_active(workspace_id: str):
    return set_active_workspace(workspace_id)


@app.get("/workspaces/{workspace_id}")
def workspaces_get(workspace_id: str):
    return get_workspace(workspace_id)


@app.put("/workspaces/{workspace_id}")
def workspaces_update(workspace_id: str, payload: WorkspaceUpdateRequest):
    return update_workspace(workspace_id, payload)


@app.put("/workspaces/{workspace_id}/settings")
def workspaces_update_settings(workspace_id: str, settings: Dict[str, Any]):
    return update_workspace(workspace_id, WorkspaceUpdateRequest(settings=settings))


@app.post("/workspaces/{workspace_id}/duplicate")
def workspaces_duplicate(workspace_id: str, payload: Optional[Dict[str, Any]] = None):
    return duplicate_workspace(workspace_id, (payload or {}).get("name"))


@app.get("/workspaces/{workspace_id}/export")
def workspaces_export(
    workspace_id: str,
    mode: str = Query(default="template_only", pattern="^(template_only|template_with_stress_test|full_backup)$"),
):
    package = export_workspace(workspace_id, mode)  # type: ignore[arg-type]
    return FileResponse(package, media_type="application/zip", filename=package.name)


if multipart_available:
    @app.post("/workspaces/import")
    def workspaces_import(file: UploadFile = File(...)):
        return import_workspace(file)
else:
    @app.post("/workspaces/import")
    def workspaces_import_unavailable():
        raise HTTPException(status_code=503, detail="Workspace import requires python-multipart.")


@app.get("/desktop/paths")
def desktop_paths():
    return {
        "paths": {key: str(value) for key, value in app_paths().items()},
        "diagnostics": diagnostics(create_dirs=False),
    }


@app.get("/desktop/support-bundle")
def desktop_support_bundle():
    bundle = make_support_bundle()
    return FileResponse(bundle, media_type="application/zip", filename=bundle.name)


@app.get("/desktop/full-backup")
def desktop_full_backup():
    bundle = make_full_backup()
    return FileResponse(bundle, media_type="application/zip", filename=bundle.name)

@app.get("/manual", response_class=HTMLResponse)
def manual():
    return HTMLResponse(
        MANUAL_HTML,
        headers={
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
        },
    )

@app.get("/manual.html", response_class=HTMLResponse)
def manual_html_alias():
    return manual()

@app.get("/function-coverage", response_class=HTMLResponse)
def function_coverage():
    path = resource_path("docs", "NIDM_FUNCTION_COVERAGE.md")
    if not path.exists():
        raise HTTPException(status_code=404, detail="Function coverage inventory is unavailable.")
    body = html_escape(path.read_text(encoding="utf-8"))
    return HTMLResponse(
        f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>NIDM function coverage</title><style>body{{margin:0;background:#f4f6f9;color:#172c40;font:14px/1.6 system-ui,sans-serif}}main{{max-width:1100px;margin:32px auto;padding:0 24px}}pre{{white-space:pre-wrap;background:#fff;border:1px solid #dce3ea;border-radius:12px;padding:24px;overflow:auto}}a{{color:#006d77}}</style></head><body><main><p><a href='/'>← Return to Research Studio</a></p><pre>{body}</pre></main></body></html>",
        headers={"Cache-Control": "no-store"},
    )

@app.get("/academy", response_class=HTMLResponse)
def academy():
    return HTMLResponse(
        engine_html('academy'),
        headers={
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
        },
    )

@app.get("/academy.html", response_class=HTMLResponse)
def academy_html_alias():
    return academy()


@app.get("/academy/reference", response_class=HTMLResponse)
def academy_reference():
    return HTMLResponse(ACADEMY_HTML, headers={"Cache-Control": "no-store"})

@app.get("/publication", response_class=HTMLResponse)
def publication():
    return HTMLResponse(
        get_publication_html(),
        headers={
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
        },
    )

@app.get("/publication.html", response_class=HTMLResponse)
def publication_html_alias():
    return publication()

@app.get("/index.html", response_class=HTMLResponse)
def index_html_alias():
    return root()

@app.get("/stress-test-corpus")
def stress_test_corpus():
    return RedirectResponse(url="/manual#stress-test-corpus", status_code=307)


@app.get("/demo-video", response_class=HTMLResponse)
def demo_video():
    if not DEMO_VIDEO_HTML_PATH.exists():
        raise HTTPException(status_code=404, detail="Demo video has not been generated yet.")
    return HTMLResponse(
        DEMO_VIDEO_HTML_PATH.read_text(encoding="utf-8"),
        headers={
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
        },
    )


@app.get("/demo-video/ndim_engine_stage_demo.gif")
def demo_video_gif():
    if not DEMO_VIDEO_GIF_PATH.exists():
        raise HTTPException(status_code=404, detail="Demo video GIF has not been generated yet.")
    return FileResponse(DEMO_VIDEO_GIF_PATH, media_type="image/gif", filename=DEMO_VIDEO_GIF_PATH.name)


@app.get("/demo-video/slides/{filename}")
def demo_video_slide(filename: str):
    if "/" in filename or "\\" in filename or not filename.endswith(".png"):
        raise HTTPException(status_code=400, detail="Invalid slide filename.")
    path = DEMO_VIDEO_SLIDES_DIR / filename
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Demo slide not found.")
    return FileResponse(path, media_type="image/png", filename=path.name)

@app.get("/analytics/status")
def analytics_status():
    if analytics_router:
        return {"available": True}
    return {
        "available": False,
        "reason": analytics_import_error or "advanced analytics dependencies are unavailable",
    }


@app.get("/llm/providers")
def llm_providers(provider: str = "openai"):
    return {
        "providers": supported_llm_providers(),
        "status": llm_provider_status(provider),
        "secret_policy": "API keys may be supplied per request via X-NDIM-LLM-Key. Secrets are not returned by this endpoint.",
    }


def _now():
    return datetime.now(timezone.utc).isoformat()


@app.post("/ledger/sync")
def sync_ledger(payload: Dict[str, Any], db: Session = Depends(get_db)):
    records = payload.get("records", [])
    ledger = payload.get("ledger", [])
    project = payload.get("project", {})
    settings = payload.get("settings", {})
    workspace_id = payload.get("workspace_id") or project.get("workspace_id") or get_active_workspace().get("workspace_id")
    synced = 0
    for item in records:
        narrative_id = item.get("narrative_id")
        if not narrative_id:
            continue
        route_metadata = {
            key: item.get(key)
            for key in [
                "question_id",
                "knowledge_type",
                "knowledge_holder",
                "community_validation",
                "attribution",
                "location_precision",
                "contributor_type",
                "feed_sources",
                "citizen_confidence",
                "validation_status",
            ]
            if item.get(key) not in (None, "")
        }
        existing = db.get(models.EvidenceLedgerRecord, narrative_id)
        uncommit_history = existing.uncommit_history if existing and isinstance(existing.uncommit_history, list) else []
        governance = {
            "workspace_id": workspace_id,
            "scan": item.get("scan"),
            "reviewer_signature": item.get("reviewer_signature"),
            "repository_mode": item.get("repository_mode"),
            "batch_digest": payload.get("batch_digest"),
            "master_repository": {
                "status": item.get("master_repository_status"),
                "anchor_hash": item.get("master_anchor_hash"),
                "event_hash": item.get("master_event_hash"),
                "decision_hash": item.get("master_decision_hash"),
                "reviewer": item.get("master_reviewer"),
                "reviewed_at": item.get("master_reviewed_at"),
                "blockchain_status": item.get("master_blockchain_status"),
                "package": payload.get("master_repository"),
            },
        }
        record = models.EvidenceLedgerRecord(
            narrative_id=narrative_id,
            text=item.get("text") or "",
            evidence_route=item.get("evidence_mode") or project.get("evidence_mode"),
            evidence_route_label=item.get("evidence_mode_label") or project.get("evidence_mode_label"),
            country=item.get("country") or project.get("country"),
            admin_unit=item.get("admin_unit") or project.get("admin_unit"),
            admin_path=project.get("admin_unit"),
            source_type=project.get("source_type"),
            source_name=item.get("source_name") or project.get("source_name"),
            language=project.get("language"),
            period=project.get("period"),
            consent_tier=item.get("consent") or settings.get("consent"),
            visibility_tier=item.get("visibility") or settings.get("visibility"),
            sensitivity_level=item.get("sensitivity"),
            content_hash=item.get("content_hash"),
            evidence_hash=item.get("evidence_hash"),
            review_status=item.get("status") or "pending_review",
            reviewer_name=item.get("reviewer") or settings.get("reviewer"),
            reviewer_role=settings.get("reviewer_role"),
            review_reason=item.get("review_reason"),
            repository_bucket=item.get("repository_bucket"),
            committed_at=item.get("committed_at"),
            uncommit_history=uncommit_history,
            route_metadata=route_metadata,
            governance=governance,
            created_at=existing.created_at if existing and existing.created_at else _now(),
            updated_at=_now(),
        )
        if existing and item.get("status") == "pending_review" and existing.review_status in {"accepted_committed", "rejected_committed"}:
            uncommit_history.append({"at": _now(), "from_status": existing.review_status, "reason": "synced uncommit"})
            record.uncommit_history = uncommit_history
        db.merge(record)
        synced += 1
    for event in ledger:
        event_hash = event.get("event_hash")
        if not event_hash or db.query(models.GovernanceLedgerEvent).filter_by(event_hash=event_hash).first():
            continue
        db.add(
            models.GovernanceLedgerEvent(
                event_hash=event_hash,
                previous_hash=event.get("previous_hash"),
                action=event.get("action"),
                detail=event.get("detail"),
                target_hash=event.get("target_hash"),
                actor=event.get("actor"),
                role=event.get("role"),
                occurred_at=event.get("at") or _now(),
                payload=event,
            )
        )
    db.commit()
    counts = {
        "active_review": db.query(models.EvidenceLedgerRecord).filter(~models.EvidenceLedgerRecord.review_status.in_(["approved_pending_commit", "rejected_pending_commit", "accepted_committed", "rejected_committed"])).count(),
        "pending_commit": db.query(models.EvidenceLedgerRecord).filter(models.EvidenceLedgerRecord.review_status.in_(["approved_pending_commit", "rejected_pending_commit"])).count(),
        "accepted": db.query(models.EvidenceLedgerRecord).filter_by(review_status="accepted_committed").count(),
        "rejected": db.query(models.EvidenceLedgerRecord).filter_by(review_status="rejected_committed").count(),
    }
    return {"synced_records": synced, "repository_counts": counts}


@app.get("/ledger/records")
def ledger_records(workspace_id: Optional[str] = None, db: Session = Depends(get_db)):
    rows = db.query(models.EvidenceLedgerRecord).order_by(models.EvidenceLedgerRecord.updated_at.desc()).all()
    output = []
    for row in rows:
        master = {}
        row_workspace_id = None
        if isinstance(row.governance, dict):
            master = row.governance.get("master_repository") or {}
            row_workspace_id = row.governance.get("workspace_id")
        if workspace_id and row_workspace_id != workspace_id:
            continue
        output.append(
            {
                "workspace_id": row_workspace_id,
                "narrative_id": row.narrative_id,
                "evidence_route": row.evidence_route,
                "evidence_route_label": row.evidence_route_label,
                "country": row.country,
                "admin_unit": row.admin_unit,
                "source_name": row.source_name,
                "review_status": row.review_status,
                "repository_bucket": row.repository_bucket,
                "evidence_hash": row.evidence_hash,
                "consent_tier": row.consent_tier,
                "visibility_tier": row.visibility_tier,
                "sensitivity_level": row.sensitivity_level,
                "master_repository_status": master.get("status"),
                "master_anchor_hash": master.get("anchor_hash"),
                "master_decision_hash": master.get("decision_hash"),
                "master_blockchain_status": master.get("blockchain_status"),
                "updated_at": row.updated_at,
            }
        )
    return output


@app.get("/validation/status")
def get_validation_status():
    return validation_status()


@app.get("/validation/dataset")
def get_validation_dataset():
    return {"records": VALIDATION_DATASET}


@app.post("/validation/evaluate")
def evaluate_validation(predictions: List[Dict[str, Any]]):
    return evaluate_encoder_against_validation(predictions)


@app.post("/ingest/text", response_model=List[NarrativeRecord])
def ingest_text(narrative: str, db: Session = Depends(get_db)):
    records = normalize_text_input(narrative)
    for r in records:
        db.add(models.Narrative(
            id=r.narrative_id,
            text=r.text,
            country=r.metadata.country,
            admin_unit=r.metadata.admin_unit,
            source_type=r.metadata.source_type,
        ))
    db.commit()
    return records

if multipart_available:
    @app.post("/ingest/csv", response_model=List[NarrativeRecord])
    def ingest_csv(file: UploadFile = File(...), db: Session = Depends(get_db)):
        validate_upload_file(file, [".csv"], "CSV narrative import")
        records = normalize_csv(file)
        for r in records:
            db.add(models.Narrative(
                id=r.narrative_id,
                text=r.text,
                country=r.metadata.country,
                admin_unit=r.metadata.admin_unit,
                source_type=r.metadata.source_type,
            ))
        db.commit()
        return records

    @app.post("/ingest/pdf", response_model=List[NarrativeRecord])
    def ingest_pdf(file: UploadFile = File(...), db: Session = Depends(get_db)):
        validate_upload_file(file, [".pdf"], "PDF narrative import")
        records = normalize_pdf(file)
        for r in records:
            db.add(models.Narrative(
                id=r.narrative_id,
                text=r.text,
                country=r.metadata.country,
                admin_unit=r.metadata.admin_unit,
                source_type=r.metadata.source_type,
            ))
        db.commit()
        return records
else:
    @app.post("/ingest/csv")
    def ingest_csv_unavailable():
        raise HTTPException(
            status_code=503,
            detail="CSV upload requires python-multipart. Use the React SDMX upload gate or install backend requirements.",
        )

    @app.post("/ingest/pdf")
    def ingest_pdf_unavailable():
        raise HTTPException(
            status_code=503,
            detail="PDF upload requires python-multipart. Use text ingestion or install backend requirements.",
        )

@app.post("/encode", response_model=List[EncodedNarrative])
def encode(
    records: List[NarrativeRecord],
    mode: EncodingMode = EncodingMode.ai,
    provider: str = "openai",
    x_ndim_llm_key: Optional[str] = Header(default=None, alias="X-NDIM-LLM-Key"),
    x_ndim_llm_provider: Optional[str] = Header(default=None, alias="X-NDIM-LLM-Provider"),
    x_ndim_llm_base_url: Optional[str] = Header(default=None, alias="X-NDIM-LLM-Base-URL"),
    x_ndim_llm_model: Optional[str] = Header(default=None, alias="X-NDIM-LLM-Model"),
    db: Session = Depends(get_db),
):
    selected_provider = x_ndim_llm_provider or provider
    encoded = [
        encode_narrative(
            r,
            mode=mode,
            provider=selected_provider,
            api_key=x_ndim_llm_key,
            base_url=x_ndim_llm_base_url,
            model=x_ndim_llm_model,
        )
        for r in records
    ]
    for e in encoded:
        db.add(models.Encoding(
            narrative_id=e.narrative_id,
            themes=e.themes,
            sentiment=e.sentiment,
            adoption_barrier_score=e.adoption_barrier_score,
            trust_score=e.trust_score,
            confidence=e.confidence,
        ))
    db.commit()
    return encoded

@app.post("/inoculate", response_model=List[InoculationEncoding])
def inoculate(
    records: List[NarrativeRecord],
    provider: str = "openai",
    x_ndim_llm_key: Optional[str] = Header(default=None, alias="X-NDIM-LLM-Key"),
    x_ndim_llm_provider: Optional[str] = Header(default=None, alias="X-NDIM-LLM-Provider"),
    x_ndim_llm_base_url: Optional[str] = Header(default=None, alias="X-NDIM-LLM-Base-URL"),
    x_ndim_llm_model: Optional[str] = Header(default=None, alias="X-NDIM-LLM-Model"),
    db: Session = Depends(get_db),
):
    selected_provider = x_ndim_llm_provider or provider
    diagnoses = [
        diagnose_inoculation(
            record,
            provider=selected_provider,
            api_key=x_ndim_llm_key,
            base_url=x_ndim_llm_base_url,
            model=x_ndim_llm_model,
        )
        for record in records
    ]
    for item in diagnoses:
        db.add(
            models.InoculationDiagnosis(
                narrative_id=item.narrative_id,
                diagnosis_mode=item.diagnosis_mode,
                threat_type=item.threat_type,
                misinformation_mechanism=item.misinformation_mechanism,
                source_actor=item.source_actor,
                susceptible_group=item.susceptible_group,
                trusted_messenger=item.trusted_messenger,
                scores={
                    "threat_recognition": item.threat_recognition_score,
                    "misinformation_risk": item.misinformation_risk_score,
                    "identity_threat": item.identity_threat_score,
                    "reactance_risk": item.reactance_risk_score,
                    "cultural_sensitivity": item.cultural_sensitivity_score,
                    "refutability": item.refutability_score,
                    "trusted_messenger_fit": item.trusted_messenger_fit_score,
                    "narrative_resilience": item.narrative_resilience_score,
                },
                intervention_parameters=item.intervention_parameters,
                evidence_spans=item.evidence_spans,
                counter_narrative=item.counter_narrative,
                booster_strategy=item.booster_strategy,
                booster_needed="yes" if item.booster_needed else "no",
                confidence=item.confidence,
            )
        )
    db.commit()
    return diagnoses

@app.post("/simulate", response_model=SimulationResult)
def simulate(req: SimulationRequest, db: Session = Depends(get_db)):
    trajectory = run_digital_twin(req.model_mode, req.horizon_days, req.parameters)
    result = SimulationResult(
        model_mode=req.model_mode,
        trajectory=trajectory,
        assumptions=model_assumptions(req.model_mode, req.parameters),
    )
    db.add(models.SimulationRun(
        model_mode=req.model_mode,
        parameters=req.parameters,
        result=trajectory,
    ))
    db.commit()
    return result

@app.post("/pipeline/run")
def run_pipeline(
    records: List[NarrativeRecord],
    mode: EncodingMode = EncodingMode.ai,
    provider: str = "openai",
    x_ndim_llm_key: Optional[str] = Header(default=None, alias="X-NDIM-LLM-Key"),
    x_ndim_llm_provider: Optional[str] = Header(default=None, alias="X-NDIM-LLM-Provider"),
    x_ndim_llm_base_url: Optional[str] = Header(default=None, alias="X-NDIM-LLM-Base-URL"),
    x_ndim_llm_model: Optional[str] = Header(default=None, alias="X-NDIM-LLM-Model"),
):
    return run_experiment_pipeline(
        records,
        encoding_mode=mode,
        provider=x_ndim_llm_provider or provider,
        api_key=x_ndim_llm_key,
        base_url=x_ndim_llm_base_url,
        model=x_ndim_llm_model,
    )

@app.post("/evaluate/encoding")
def eval_encoding(req: EncodingEvaluationRequest):
    return evaluate_encoding(req)

@app.post("/evaluate/simulation")
def eval_simulation(req: SimulationEvaluationRequest):
    return evaluate_simulation(req)

@app.get("/narratives")
def get_narratives(db: Session = Depends(get_db)):
    return db.query(models.Narrative).all()

@app.get("/encodings")
def get_encodings(db: Session = Depends(get_db)):
    return db.query(models.Encoding).all()

@app.get("/inoculations")
def get_inoculations(db: Session = Depends(get_db)):
    return db.query(models.InoculationDiagnosis).all()

@app.get("/simulations")
def get_simulations(db: Session = Depends(get_db)):
    return db.query(models.SimulationRun).all()
