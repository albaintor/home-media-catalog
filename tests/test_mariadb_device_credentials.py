"""MariaDB credentials follow the Kodi credential sync contract."""

from conftest import ADMIN, READ

from home_media_catalog.device_secrets import secret_revision


def test_mariadb_credentials_are_admin_only_uncached_and_not_in_source_list(client):
    admin = {"Authorization": f"Bearer {ADMIN}"}
    readonly = {"Authorization": f"Bearer {READ}"}
    source = client.post(
        "/api/v1/sources",
        headers=admin,
        json={"name": "Kodi - NAS", "type": "kodi", "config": {
            "host": "192.168.1.10", "username": "kodi", "password": "sql-secret",
        }},
    )
    assert source.status_code == 201
    source_id = source.json()["id"]
    path = f"/api/v1/sources/{source_id}/device-credentials"

    assert "sql-secret" not in client.get("/api/v1/sources", headers=admin).text
    assert client.get(path).status_code == 401
    assert client.get(path, headers=readonly).status_code == 403
    missing = "/api/v1/sources/00000000-0000-0000-0000-000000000000/device-credentials"
    assert client.get(missing, headers=admin).status_code == 404

    response = client.get(path, headers=admin)
    assert response.status_code == 200
    assert set(response.headers["cache-control"].replace(" ", "").split(",")) == {
        "no-store", "private",
    }
    assert response.json() == {
        "source_id": source_id, "username": "kodi", "password": "sql-secret",
        "revision": secret_revision("sql-secret"),
    }
    assert client.put(path, headers=admin, json={
        "password": "", "expected_revision": secret_revision("other"),
    }).status_code == 409
    assert client.put(path, headers=admin, json={
        "password": "sql-new", "expected_revision": secret_revision("sql-secret"),
    }).json() == {"revision": secret_revision("sql-new")}
    assert client.get(path, headers=admin).json()["password"] == "sql-new"
    assert client.put(missing, headers=admin, json={
        "password": "x", "expected_revision": secret_revision(""),
    }).status_code == 404
    schema = client.get("/api/v1/openapi.json", headers=admin).json()
    assert "/api/v1/sources/{source_id}/device-credentials" not in schema["paths"]
