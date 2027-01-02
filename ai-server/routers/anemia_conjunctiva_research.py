"""Research-only conjunctiva ROI endpoint. Never emits Hb, anaemia labels or advice."""

from __future__ import annotations

import base64

from threading import BoundedSemaphore
from starlette.datastructures import UploadFile
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool

from config import get_settings
from utils.auth_utils import verify_api_key
from utils.research_input import MODEL_UNAVAILABLE, require_research_input
from utils.image_utils import validate_image_size

_slots = BoundedSemaphore(1)

router = APIRouter(
    prefix="/api/v1/research/anemia", tags=["Anaemia Conjunctiva ROI Research"]
)

DISCLAIMER = (
    "Research-only conjunctiva segmentation; not clinically validated, "
    "not a haemoglobin estimate, anaemia diagnosis or medical advice."
)


def _service(request: Request):
    return getattr(request.app.state, "anemia_conjunctiva_roi", None)


@router.get("/conjunctiva-roi/status")
async def conjunctiva_roi_status(
    request: Request, _: str = Depends(verify_api_key)
) -> dict:
    service = _service(request)
    if service is None or not service.ready:
        return {
            "ready": False,
            "reason": "not_configured",
            "research_only": True,
            "clinical_approved": False,
            "disclaimer": DISCLAIMER,
        }
    return service.status()


@router.post("/conjunctiva-roi")
async def conjunctiva_roi_extract(
    request: Request,
    response: Response,
    summary: bool = False,
    _: str = Depends(verify_api_key),
) -> dict:
    require_research_input(request)
    service = _service(request)
    if service is None or not service.ready:
        raise HTTPException(
            status_code=503,
            headers=MODEL_UNAVAILABLE,
            detail={
                "error": "Conjunctiva ROI segmentation model is not configured",
                "research_only": True,
                "clinical_approved": False,
            },
        )
    settings = get_settings()
    limit = min(10, max(0, settings.max_image_size_mb))
    length = request.headers.get("content-length", "")
    if not length.isdecimal() or "transfer-encoding" in request.headers:
        raise HTTPException(411, "Content-Length required")
    if len(length) > 10 or int(length) > (limit + 1) * 1024 * 1024:
        raise HTTPException(413, "Request too large")
    if not _slots.acquire(blocking=False):
        raise HTTPException(503, "Research worker busy")
    try:
        async with request.form(max_files=1, max_fields=0) as form:
            image = form.get("image")
            if not isinstance(image, UploadFile):
                raise HTTPException(422, "Image required")
            allowed = {
                str(v).split(";", 1)[0].strip().lower()
                for v in settings.allowed_content_types
            }
            media_type = (image.content_type or "").split(";", 1)[0].strip().lower()
            if media_type not in allowed:
                raise HTTPException(415, "Upload a JPEG, PNG or WebP image")
            raw = await image.read(limit * 1024 * 1024 + 1)
            validate_image_size(raw, limit)
        response.headers["Cache-Control"] = "no-store"
        return await run_in_threadpool(_extract, service, raw, summary)
    finally:
        _slots.release()


def _extract(service, raw, summary=False):
    from anemia_research.conjunctiva_service import ConjunctivaRoiError

    try:
        roi = service.extract_roi(raw)
    except ConjunctivaRoiError:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "Image rejected by ROI checks",
                "research_only": True,
                "clinical_approved": False,
                "disclaimer": DISCLAIMER,
            },
        )
    if summary:
        # The mobile gateway needs geometry only. Never serialize pixels or image IDs here.
        return {
            "research_only": True,
            "clinical_approved": False,
            "input_size": list(roi.input_size),
            "bbox": list(roi.bbox),
            "foreground_fraction": roi.foreground_fraction,
            "checkpoint_sha256": roi.model_sha256,
        }
    return {
        "research_only": True,
        "clinical_approved": False,
        "disclaimer": DISCLAIMER,
        "provenance": roi.provenance(),
        "crop_png_base64": base64.b64encode(roi.crop_png()).decode("ascii"),
    }
