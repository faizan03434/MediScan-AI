from pydantic_settings import BaseSettings
from functools import lru_cache


class Settings(BaseSettings):
    # App
    app_name: str = "MediScan AI Server"
    app_version: str = "1.0.0"
    debug: bool = False
    # AI_ENVIRONMENT: "development" (default for local runs/tests) or anything else,
    # e.g. "production". Outside development the API key must be a generated secret.
    environment: str = "development"
    api_key: str = "internal-dev-key"  # DEV-ONLY default; override via AI_API_KEY

    # Models directory
    models_dir: str = "models"
    skin_model_version: str = "4class"
    skin_model_mode: str = "auto"
    # Set via AI_FIVE_CLASS_SKIN_CHECKPOINT_PATH; empty keeps the endpoint disabled.
    allow_authorized_images: bool = False
    five_class_skin_checkpoint_path: str = ""

    # Optional private checkpoint for the research-only conjunctiva ROI segmenter.
    # Left empty by default so the endpoint stays fail-closed.
    anemia_conjunctiva_checkpoint_path: str = ""
    anemia_conjunctiva_checkpoint_sha256: str = ""

    wound_checkpoint_path: str = ""
    wound_checkpoint_sha256: str = ""

    # Confidence thresholds
    anemia_confidence_threshold: float = 0.5
    skin_confidence_threshold: float = 0.5
    eye_confidence_threshold: float = 0.5
    posture_confidence_threshold: float = 0.4
    wound_confidence_threshold: float = 0.5
    tongue_confidence_threshold: float = 0.5

    # Image settings
    max_image_size_mb: int = 10
    allowed_content_types: list[str] = ["image/jpeg", "image/png", "image/webp"]

    # .NET API (for callbacks if needed)
    dotnet_api_url: str = "http://localhost:5000"

    class Config:
        env_file = ".env"
        env_prefix = "AI_"


MIN_PRODUCTION_KEY_LENGTH = 32


def is_development(settings: Settings) -> bool:
    return settings.environment.strip().lower() == "development"


def docs_enabled(settings: Settings) -> bool:
    """Serve /docs, /redoc and /openapi.json only in development with AI_DEBUG=true."""
    return is_development(settings) and settings.debug


def strong_internal_key(settings: Settings) -> bool:
    key = settings.api_key.strip()
    return len(key) >= MIN_PRODUCTION_KEY_LENGTH and "internal-dev" not in key.lower()


def validate_runtime_settings(settings: Settings) -> None:
    """Refuse to start outside development with a weak or well-known key.

    Mirrors the .NET ProductionConfiguration rule for AiServer:ApiKey so both
    sides of the internal call reject the same development defaults.
    """
    if is_development(settings):
        return
    if not strong_internal_key(settings):
        raise RuntimeError(
            f"AI_ENVIRONMENT={settings.environment!r} requires AI_API_KEY to be a separately "
            f"generated secret of at least {MIN_PRODUCTION_KEY_LENGTH} characters "
            "(not the internal-dev default). Set AI_ENVIRONMENT=development for local use."
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
