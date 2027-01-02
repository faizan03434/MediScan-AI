from threading import BoundedSemaphore

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from starlette.datastructures import UploadFile
from fastapi.concurrency import run_in_threadpool

from config import get_settings
from services.five_class_skin_inference import (
    FiveClassPredictionResponse,
    FiveClassSkinInferenceError,
)
from utils.auth_utils import verify_api_key
from utils.research_input import MODEL_UNAVAILABLE, require_research_input
from utils.image_utils import pil_from_bytes, validate_image_size

router = APIRouter(prefix="/api/v1/research/skin", tags=["Skin Research Five-Class"])


# Limit concurrent decoded buffers and CPU inference per worker.
_slots = BoundedSemaphore(2)


def _predict(service, raw):
    try:
        image = pil_from_bytes(raw)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(422, "Image could not be decoded") from None
    with image:
        # Resize scales the short edge to 320. Bound the intermediate long edge too.
        if max(image.size) > 10 * min(image.size):
            raise HTTPException(413, "Unsupported image aspect ratio")
        return FiveClassPredictionResponse.model_validate(service.predict(image))


@router.post("/five-class", response_model=FiveClassPredictionResponse, openapi_extra={
    "requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
        "type": "object", "required": ["image"],
        "properties": {"image": {"type": "string", "format": "binary"}},
    }}}},
})
async def predict_five_class(
    request: Request,
    response: Response,
    _: str = Depends(verify_api_key),
) -> dict:
    require_research_input(request)
    service = getattr(request.app.state, "five_class_skin_inference", None)
    if service is None or not service.ready:
        status = (
            service.readiness_status()
            if service is not None
            else {"ready": False, "reason": "not_initialized"}
        )
        raise HTTPException(
            status_code=503,
            headers=MODEL_UNAVAILABLE,
            detail={
                "error": "Five-class skin model is not loaded",
                "reason": status.get("reason"),
                "clinical_approved": False,
                "research_only": True,
            },
        )

    settings = get_settings()
    # Authenticate before multipart parsing. The gateway sends a known length.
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
                str(value).split(";", 1)[0].strip().lower()
                for value in settings.allowed_content_types
            }
            media_type = (image.content_type or "").split(";", 1)[0].strip().lower()
            if media_type not in allowed:
                raise HTTPException(415, "Upload a JPEG, PNG or WebP image")
            raw = await image.read(limit * 1024 * 1024 + 1)
            validate_image_size(raw, limit)
        response.headers["Cache-Control"] = "no-store"
        try:
            return await run_in_threadpool(_predict, service, raw)
        except (FiveClassSkinInferenceError, ValueError):
            raise HTTPException(503, detail={
                "error": "Five-class skin inference failed closed",
                "clinical_approved": False,
                "research_only": True,
            }) from None
    finally:
        _slots.release()
