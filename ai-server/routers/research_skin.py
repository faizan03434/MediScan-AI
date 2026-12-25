from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool

from config import get_settings
from services.skin_inference import (
    MetadataValidationError,
    SkinInferenceError,
    SkinTriageResponse,
)
from utils.auth_utils import verify_api_key
from utils.image_utils import pil_from_bytes, validate_image_size

router = APIRouter(prefix="/api/v1/research/skin", tags=["Skin Research Triage"])


@router.post("/triage", response_model=SkinTriageResponse)
async def skin_research_triage(
    request: Request,
    image: UploadFile = File(...),
    age: str | None = Form(None),
    sex: str | None = Form(None),
    lesion_location: str | None = Form(None),
    _: str = Depends(verify_api_key),
) -> dict:
    service = getattr(request.app.state, "skin_inference", None)
    if service is None or not service.ready:
        status = service.readiness_status() if service is not None else {"ready": False, "reason": "not_initialized"}
        raise HTTPException(
            status_code=503,
            detail={
                "error": "Skin research triage model is not loaded",
                "clinical_approved": False,
                "reason": status.get("reason"),
                "missing_files": status.get("missing_files", []),
                "hint": "Run: python scripts/fetch_research_models.py --version 4class",
            },
        )

    settings = get_settings()
    if image.content_type not in settings.allowed_content_types:
        raise HTTPException(status_code=415, detail="Upload a JPEG, PNG or WebP image")

    raw = await image.read(settings.max_image_size_mb * 1024 * 1024 + 1)
    validate_image_size(raw, settings.max_image_size_mb)
    try:
        pil_img = pil_from_bytes(raw)
    except Exception:
        raise HTTPException(status_code=422, detail="Image could not be decoded")

    try:
        return await run_in_threadpool(
            service.predict,
            pil_img,
            age,
            sex,
            lesion_location,
        )
    except MetadataValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "Invalid patient metadata",
                "field": exc.field,
                "message": str(exc),
                "clinical_approved": False,
            },
        )
    except SkinInferenceError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "Skin research inference failed closed",
                "message": str(exc),
                "clinical_approved": False,
            },
        )
