"""The Streaming Availability key is shared between paired iOS devices."""

import stat

from conftest import ADMIN, READ
from fastapi.testclient import TestClient

from home_media_catalog.app import create_app
from home_media_catalog.device_secrets import secret_revision
from home_media_catalog.settings import Settings

PATH = "/api/v1/streaming/availability/device-credentials"
ADMIN_HEADERS = {"Authorization": f"Bearer {ADMIN}"}
READ_HEADERS = {"Authorization": f"Bearer {READ}"}
KEY = "streaming-key-not-a-real-secret"


def test_streaming_key_requires_https_admin_bearer(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, api_token=ADMIN, read_token=READ))
    with TestClient(app, base_url="http://testserver") as client:
        assert client.get(PATH, headers=ADMIN_HEADERS).status_code == 403
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get(PATH).status_code == 401
        assert client.get(PATH, headers=READ_HEADERS).status_code == 403
        assert client.put(PATH, headers=READ_HEADERS, json={
            "api_key": KEY, "expected_revision": secret_revision("")}).status_code == 403
        assert "streaming/availability/device-credentials" not in client.get(
            "/api/v1/openapi.json", headers=ADMIN_HEADERS).text


def test_streaming_key_round_trip_with_revision(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, api_token=ADMIN, read_token=READ))
    path = tmp_path / "streaming-availability-key"
    with TestClient(app, base_url="https://testserver") as client:
        empty = client.get(PATH, headers=ADMIN_HEADERS)
        assert empty.json() == {"api_key": None, "revision": secret_revision("")}
        assert "no-store" in empty.headers["cache-control"]
        assert client.put(PATH, headers=ADMIN_HEADERS,
                          json={"api_key": KEY}).status_code == 422
        saved = client.put(PATH, headers=ADMIN_HEADERS, json={
            "api_key": KEY, "expected_revision": secret_revision("")})
        assert saved.json() == {"api_key": KEY, "revision": secret_revision(KEY)}
        assert path.read_text() == KEY
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert client.put(PATH, headers=ADMIN_HEADERS, json={
            "api_key": "other", "expected_revision": secret_revision("")}).status_code == 409
        assert client.put(PATH, headers=ADMIN_HEADERS, json={
            "api_key": "with space", "expected_revision": secret_revision(KEY)}).status_code == 422
        removed = client.put(PATH, headers=ADMIN_HEADERS, json={
            "api_key": "", "expected_revision": secret_revision(KEY)})
        assert removed.json() == {"api_key": None, "revision": secret_revision("")}
        assert not path.exists()
