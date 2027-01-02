import pytest
from fastapi import HTTPException, Request

from config import Settings
from utils import research_input


@pytest.mark.parametrize("values,enabled,environment,strong,allowed", [
    ([], True, "development", True, False),
    (["synthetic"], False, "development", False, True),
    (["authorized-research"], False, "development", True, False),
    (["authorized-research"], True, "development", False, False),
    (["authorized-research"], True, "development", True, True),
    (["authorized-research", "synthetic"], True, "development", True, False),
    (["authorized-research"], True, "production", True, False),
    (["synthetic"], True, "production", True, False),
])
def test_research_input(monkeypatch, values, enabled, environment, strong, allowed):
    settings = Settings(environment=environment, allow_authorized_images=enabled,
                        api_key="x" * 64 if strong else "internal-dev-key")
    monkeypatch.setattr(research_input, "get_settings", lambda: settings)
    request = Request({"type": "http", "headers": [
        (b"x-research-input", value.encode()) for value in values
    ]})
    if allowed:
        research_input.require_research_input(request)
    else:
        with pytest.raises(HTTPException) as error:
            research_input.require_research_input(request)
        assert error.value.status_code == 403
