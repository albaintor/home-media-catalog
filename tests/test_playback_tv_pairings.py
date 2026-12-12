import base64
import json

from conftest import READ


def pairing_payload():
    record = {
        "identity": {
            "pairingIdentifier": "8F893178-D13F-4F72-9B33-70E25C83B514",
            "rapportIdentifier": "0123456789ab",
            "deviceID": "01:23:45:67:89:AB",
        },
        "credentials": {
            "ltpk": "cHVibGlj",
            "ltsk": "cHJpdmF0ZQ==",
            "atvIdentifier": "YXBwbGV0dg==",
            "clientIdentifier": "Y2xpZW50",
        },
    }
    return {
        "id": "apple|living-room",
        "kind": "apple",
        "name": "Apple TV Living Room",
        "host": "appletv.local",
        "port": 49153,
        "credential": base64.b64encode(
            json.dumps(record, separators=(",", ":")).encode()
        ).decode(),
    }


def android_pairing_payload():
    record = {
        "privateKey": base64.b64encode(b"k" * 1024).decode(),
        "certificate": base64.b64encode(b"c" * 512).decode(),
        "fingerprint": base64.b64encode(bytes(range(32))).decode(),
    }
    return {
        "id": "android|living-room._androidtvremote2._tcp.local.",
        "kind": "android",
        "name": "Android TV Living Room",
        "host": "androidtv.local",
        "port": 6466,
        "credential": base64.b64encode(
            json.dumps(record, separators=(",", ":")).encode()
        ).decode(),
    }


def secure_admin(admin):
    return {**admin, "X-Forwarded-Proto": "https"}


def test_tv_pairing_requires_https_admin_bearer(client, admin):
    route = "/api/v1/playback/tv-pairings"
    payload = pairing_payload()
    assert client.get(route).status_code == 401
    assert client.get(route, headers=admin).status_code == 403
    assert client.get(
        route, headers={"Authorization": f"Bearer {READ}", "X-Forwarded-Proto": "https"}
    ).status_code == 403

    # TestClient's base URL controls Request.url.scheme; forwarded headers are
    # intentionally ignored by the production trust check.
    with client.app.state.store.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM playback_tv_pairings").fetchone()[0] == 0
    response = client.put(route + "/" + payload["id"], headers=admin, json=payload)
    assert response.status_code == 403


def test_tv_pairing_encrypted_roundtrip_and_status(client, admin):
    # Build a separate HTTPS client because the route deliberately ignores
    # caller-controlled forwarding headers.
    from fastapi.testclient import TestClient

    with TestClient(client.app, base_url="https://testserver") as https:
        payload = pairing_payload()
        route = "/api/v1/playback/tv-pairings"
        saved = https.put(route + "/" + payload["id"], headers=admin, json=payload)
        assert saved.status_code == 200, saved.text
        assert "credential" not in saved.json()

        with client.app.state.store.connect() as connection:
            row = connection.execute(
                "SELECT credential_cipher FROM playback_tv_pairings WHERE id=?",
                (payload["id"],),
            ).fetchone()
        assert row is not None
        assert payload["credential"] not in row["credential_cipher"]

        fetched = https.get(route, headers=admin)
        assert fetched.status_code == 200, fetched.text
        assert fetched.json()[0]["credential"] == payload["credential"]
        assert "no-store" in fetched.headers["cache-control"]

        status = https.get(route + "/status", headers=admin)
        assert status.status_code == 200
        assert "credential" not in status.text

        removed = https.delete(route + "/" + payload["id"], headers=admin)
        assert removed.status_code == 204
        assert https.get(route, headers=admin).json() == []


def test_tv_pairing_rejects_malformed_credentials(client, admin):
    from fastapi.testclient import TestClient

    with TestClient(client.app, base_url="https://testserver") as https:
        payload = pairing_payload()
        payload["credential"] = base64.b64encode(b'{"identity":{}}').decode()
        response = https.put(
            "/api/v1/playback/tv-pairings/" + payload["id"],
            headers=admin, json=payload,
        )
        assert response.status_code == 422


def test_android_pairing_roundtrip_without_identifier_in_path(client, admin):
    from fastapi.testclient import TestClient

    with TestClient(client.app, base_url="https://testserver") as https:
        payload = android_pairing_payload()
        response = https.put(
            "/api/v1/playback/tv-pairings", headers=admin, json=payload
        )
        assert response.status_code == 200, response.text
        fetched = https.get("/api/v1/playback/tv-pairings", headers=admin)
        assert fetched.status_code == 200
        assert fetched.json()[0] | {"updated_at": None} == payload | {"updated_at": None}
