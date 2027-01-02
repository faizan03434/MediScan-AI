"""Restricted segmentation demo. Ordinary wound submissions stay in screening_preview."""

from threading import BoundedSemaphore
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from config import get_settings
from utils.auth_utils import verify_api_key
from utils.research_input import MODEL_UNAVAILABLE, require_research_input
from utils.image_utils import pil_from_bytes, validate_image_size

router = APIRouter(prefix="/api/v1/research/wound", tags=["Wound research"])
_slot = BoundedSemaphore(1)
FLAGS = dict(
    research_only=True, clinical_approved=False, stage=None, stage_status="unavailable"
)


def initialize(settings):
    from config import strong_internal_key, is_development

    path = settings.wound_checkpoint_path.strip()
    pin = settings.wound_checkpoint_sha256.strip()
    if (
        not path
        or not pin
        or not strong_internal_key(settings)
        or not is_development(settings)
    ):
        return None
    from wound_research.model import load

    return load(path, pin), pin


@router.get("/status")
async def status(request: Request, _: str = Depends(verify_api_key)):
    engine = getattr(request.app.state, "wound_research", None)
    return dict(
        FLAGS,
        segmentation_ready=engine is not None,
        area_cm2=None,
        status="uncalibrated",
    )


def predict(engine, raw):
    from wound_research.model import segment
    from wound_research.measurement import summarize

    model, pin = engine
    with pil_from_bytes(raw) as image:
        try:
            mask = segment(model, image)
            return dict(FLAGS, checkpoint_sha256=pin, **summarize(mask))
        except (ValueError, RuntimeError):
            raise HTTPException(422, "Cannot segment image") from None


@router.post("/segment")
async def segment_demo(
    request: Request, response: Response, _: str = Depends(verify_api_key)
):
    require_research_input(request)
    engine = getattr(request.app.state, "wound_research", None)
    if engine is None:
        raise HTTPException(503, "Research model unavailable", headers=MODEL_UNAVAILABLE)
    settings = get_settings()
    limit = min(10, max(0, settings.max_image_size_mb))
    length = request.headers.get("content-length", "")
    if not length.isdecimal() or "transfer-encoding" in request.headers:
        raise HTTPException(411, "Content-Length required")
    if len(length) > 10 or int(length) > (limit + 1) * 1024 * 1024:
        raise HTTPException(413, "Request too large")
    if not _slot.acquire(blocking=False):
        raise HTTPException(503, "Research worker busy")
    try:
        async with request.form(max_files=1, max_fields=0) as form:
            image = form.get("image")
            if not isinstance(image, UploadFile):
                raise HTTPException(422, "Image required")
            media = (image.content_type or "").split(";", 1)[0].strip().lower()
            if media not in settings.allowed_content_types:
                raise HTTPException(415, "Unsupported image type")
            raw = await image.read(limit * 1024 * 1024 + 1)
            validate_image_size(raw, limit)
        response.headers["Cache-Control"] = "no-store"
        return await run_in_threadpool(predict, engine, raw)
    finally:
        _slot.release()
