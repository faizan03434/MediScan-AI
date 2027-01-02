"""Declarations are operator attestations. The gateway owns user access and audit."""
from fastapi import HTTPException, Request

from config import get_settings, is_development, strong_internal_key


def require_research_input(request: Request) -> None:
    declaration = request.headers.getlist("X-Research-Input")
    settings = get_settings()
    if is_development(settings):
        if declaration == ["synthetic"]:
            return
        if (declaration == ["authorized-research"] and settings.allow_authorized_images
                and strong_internal_key(settings)):
            return
    raise HTTPException(403, "Research input is not enabled")


MODEL_UNAVAILABLE = {"X-Research-Error": "model-unavailable"}
