"""
MediScan AI Server — FastAPI Application
─────────────────────────────────────────────────────────────────
AI inference engine for all 6 medical detection modules.
Called exclusively by the .NET API gateway.
─────────────────────────────────────────────────────────────────
"""
import time
import structlog
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import JSONResponse

from config import docs_enabled, get_settings, is_development, strong_internal_key, validate_runtime_settings
from routers import (
    screening_preview,
    document_ocr,
    model_status,
    capture_guidance,
    image_storage,
    research_skin,
    five_class_skin,
    anemia_conjunctiva_research,
    wound,
)
from services.five_class_skin_inference import FiveClassSkinInferenceService
from services.skin_inference import SkinInferenceService
from utils.auth_utils import verify_api_key

logger = structlog.get_logger()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events."""
    settings = get_settings()
    # Fails startup outside development when AI_API_KEY is weak or the dev default.
    validate_runtime_settings(settings)
    if is_development(settings) and "internal-dev" in settings.api_key:
        logger.warning("Using the DEV-ONLY internal-dev AI key; do not expose this server")
    logger.info("MediScan AI Server starting", version=settings.app_version,
                environment=settings.environment)

    # Pre-warm models directory check
    import os
    os.makedirs(settings.models_dir, exist_ok=True)
    logger.info("Models directory ready")

    skin_version = os.getenv("SKIN_MODEL_VERSION") or settings.skin_model_version
    skin_mode = os.getenv("SKIN_MODEL_MODE") or settings.skin_model_mode
    skin_service = SkinInferenceService(version=skin_version, mode=skin_mode)
    skin_service.load()
    app.state.skin_inference = skin_service
    logger.info(
        "Skin research triage readiness",
        ready=skin_service.ready,
        state=skin_service.readiness_status()["state"],
        version=skin_service.model_version,
        mode=skin_service.model_mode,
        requested_mode=skin_service.mode,
        integrity_status=skin_service.integrity_status,
        reason=skin_service.reason,
    )

    checkpoint_setting = (settings.five_class_skin_checkpoint_path or "").strip()
    five_class_service = FiveClassSkinInferenceService(
        checkpoint_path=Path(checkpoint_setting) if checkpoint_setting else None
    )
    if checkpoint_setting and not strong_internal_key(settings):
        five_class_service.reason = "strong_internal_key_required"
    else:
        five_class_service.load()
    app.state.five_class_skin_inference = five_class_service
    logger.info(
        "Five-class skin research model readiness",
        ready=five_class_service.ready,
        state=five_class_service.readiness_status()["state"],
        reason=five_class_service.reason,
    )

    app.state.anemia_conjunctiva_roi = None
    path = settings.anemia_conjunctiva_checkpoint_path.strip()
    pin = settings.anemia_conjunctiva_checkpoint_sha256.strip()
    if path and pin and strong_internal_key(settings):
        try:
            from anemia_research.conjunctiva_service import ConjunctivaRoiService

            app.state.anemia_conjunctiva_roi = ConjunctivaRoiService(
                Path(path), expected_sha256=pin
            )
        except Exception as exc:
            logger.warning("Anaemia ROI disabled", reason=type(exc).__name__)

    app.state.wound_research = None
    try:
        app.state.wound_research = wound.initialize(settings)
    except Exception as exc:
        logger.warning("Wound research disabled", reason=type(exc).__name__)

    yield  # App running

    logger.info("MediScan AI Server shutting down")


app = FastAPI(
    title="MediScan AI Inference Server",
    description=(
        "Internal image service for the MediScan AI research preview. "
        "Clinical inference is disabled: every scan module returns "
        "'Inconclusive — clinical model not validated'. Printed-English document OCR, "
        "capture guidance, image normalisation and model-readiness reporting are available."
    ),
    version="1.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)
app.include_router(capture_guidance.router)
app.include_router(image_storage.router)

# ── CORS ────────────────────────────────────────────────────────
# Only the .NET API should call this; restrict in production
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5000", "http://localhost:5001"],
    allow_methods=["POST", "GET"],
    allow_headers=["Authorization", "Content-Type"],
)

# ── Request timing middleware ───────────────────────────────────
@app.middleware("http")
async def add_process_time(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    duration = time.perf_counter() - start
    response.headers["X-Process-Time-Ms"] = f"{duration * 1000:.2f}"
    logger.info(
        "request",
        method=request.method,
        path=request.url.path,
        status=response.status_code,
        duration_ms=round(duration * 1000, 2),
    )
    return response

# ── Global exception handler ────────────────────────────────────
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error("unhandled_exception", path=request.url.path, error_type=type(exc).__name__)
    return JSONResponse(
        status_code=500,
        content={
            "result": "Error",
            "confidence": 0.0,
            "details": {"error": "Internal server error. Please try again."},
            "recommendation": None,
            "next_scan_days": None,
            "disclaimer": "An error occurred during analysis.",
        }
    )

# ── Routers ─────────────────────────────────────────────────────
app.include_router(screening_preview.router)
app.include_router(research_skin.router)
app.include_router(five_class_skin.router)
app.include_router(anemia_conjunctiva_research.router)
app.include_router(wound.router)
app.include_router(document_ocr.router)
app.include_router(model_status.router)

# ── Health & Info endpoints ─────────────────────────────────────
@app.get("/", tags=["Info"])
async def root():
    return {
        "name": "MediScan AI Inference Server",
        "version": "1.0.0",
        "status": "running",
        "mode": "research_preview",
        "clinical_inference_enabled": False,
        # Only routes actually mounted above; legacy per-disease routers are not served.
        "endpoints": {
            "scan_preview":       "/api/v1/detect/{module}",
            "skin_research_triage": "/api/v1/research/skin/triage",
            "skin_five_class": "/api/v1/research/skin/five-class",
            "anemia_conjunctiva_roi_research": "/api/v1/research/anemia/conjunctiva-roi",
            "scan_modules":       sorted(screening_preview.MODULES),
            "scan_result":        "Inconclusive — clinical model not validated",
            "capture_guidance":   "/api/v1/capture/{module}",
            "image_normalize":    "/api/v1/images/normalize",
            "document_ocr":       "/api/v1/documents/ocr",
            "model_status":       "/api/v1/models/status",
            "liveness":           "/health/live",
            "readiness":          "/health/ready",
        }
    }


@app.get("/health/live", tags=["Info"])
async def live():
    # No model/GPU import on an availability probe.
    return {"status": "running", "clinical_inference_enabled": False}


@app.get("/openapi.json", include_in_schema=False)
async def custom_openapi():
    if not docs_enabled(get_settings()):
        raise HTTPException(status_code=404, detail="Not Found")
    return app.openapi()


@app.get("/docs", include_in_schema=False)
async def custom_swagger_ui():
    if not docs_enabled(get_settings()):
        raise HTTPException(status_code=404, detail="Not Found")
    return get_swagger_ui_html(openapi_url="/openapi.json", title=f"{app.title} - Docs")


@app.get("/redoc", include_in_schema=False)
async def custom_redoc_ui():
    if not docs_enabled(get_settings()):
        raise HTTPException(status_code=404, detail="Not Found")
    return get_redoc_html(openapi_url="/openapi.json", title=f"{app.title} - ReDoc")


@app.get("/health", tags=["Info"])
async def health(request: Request, _: str = Depends(verify_api_key)):
    try:
        import torch
    except ImportError:
        gpu_available = False
    else:
        gpu_available = torch.cuda.is_available()
    skin_service = getattr(request.app.state, "skin_inference", None)
    skin_status = (
        skin_service.readiness_status()
        if skin_service is not None
        else {
            "status": "not_ready",
            "state": "not_loaded",
            "ready": False,
            "clinical_approved": False,
            "reason": "not_initialized",
        }
    )
    five_class_service = getattr(request.app.state, "five_class_skin_inference", None)
    five_class_status = (
        five_class_service.readiness_status()
        if five_class_service is not None
        else {
            "status": "not_ready",
            "state": "not_loaded",
            "ready": False,
            "clinical_approved": False,
            "reason": "not_initialized",
        }
    )
    return {
        "status": "healthy",
        "ready": bool(skin_status.get("ready")),
        "clinical_inference_enabled": False,
        "gpu_available": gpu_available,
        "gpu_name": torch.cuda.get_device_name(0) if gpu_available else None,
        "skin_triage": skin_status,
        "skin_five_class_research": five_class_status,
    }


@app.get("/health/ready", tags=["Info"])
async def readiness_probe(request: Request, _: str = Depends(verify_api_key)):
    skin_service = getattr(request.app.state, "skin_inference", None)
    if skin_service is None:
        payload = {
            "status": "not_ready",
            "state": "not_loaded",
            "ready": False,
            "clinical_approved": False,
            "reason": "not_initialized",
        }
    else:
        payload = skin_service.readiness_status()
    return JSONResponse(status_code=200 if payload.get("ready") else 503, content=payload)


@app.get("/models/status", tags=["Info"])
async def models_status(request: Request, _: str = Depends(verify_api_key)):
    """Check which legacy trained model files exist and report the active research service."""
    import os
    settings = get_settings()
    skin_service = getattr(request.app.state, "skin_inference", None)
    active_skin_research = (
        skin_service.readiness_status()
        if skin_service is not None
        else {
            "status": "not_ready",
            "state": "not_loaded",
            "ready": False,
            "clinical_approved": False,
            "reason": "not_initialized",
        }
    )
    model_files = {
        "anemia_yolo":          "anemia_yolo.pt",
        "anemia_classifier":    "anemia_efficientnet_b4.pt",
        "skin_yolo":            "skin_yolo.pt",
        "skin_classifier":      "skin_efficientnet_b3.pt",
        "eye_yolo_seg":         "eye_yolo_seg.pt",
        "wound_yolo_seg":       "wound_yolo_seg.pt",
        "tongue_yolo":          "tongue_yolo.pt",
        "posture_yolo":         "posture_yolo_pose.pt",
    }
    status = {}
    for name, filename in model_files.items():
        path = os.path.join(settings.models_dir, filename)
        exists = os.path.exists(path)
        status[name] = {
            "exists": exists,
            "filename": filename,
            "status": "present_unvalidated" if exists else "not_trained_yet"
        }
    five_class_service = getattr(request.app.state, "five_class_skin_inference", None)
    active_five_class_research = (
        five_class_service.readiness_status()
        if five_class_service is not None
        else {
            "status": "not_ready",
            "state": "not_loaded",
            "ready": False,
            "clinical_approved": False,
            "reason": "not_initialized",
        }
    )
    return {
        "models": status,
        "active_skin_research": active_skin_research,
        "skin_five_class_research": active_five_class_research,
        "clinical_inference_enabled": False,
        "mode": "research_preview",
    }
