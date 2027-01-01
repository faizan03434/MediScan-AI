from fastapi.testclient import TestClient
from main import app


def test_anemia_status_requires_key_and_stays_disabled():
    client = TestClient(app)
    url = "/api/v1/models/anemia/status"
    assert client.get(url).status_code in (401, 403)
    response = client.get(url, headers={"Authorization": "Bearer internal-dev-key"})
    assert response.status_code == 200
    assert response.json() == dict(
        ready=False,
        research_only=True,
        clinical_approved=False,
        accepts_uploads=False,
        reason="no_validated_capture_pipeline",
    )
    assert client.post(url).status_code == 405
