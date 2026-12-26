"""Integration tests for Kodi's remote scan and guarded MariaDB fallback."""

import asyncio
import time
from unittest.mock import AsyncMock, patch

from home_media_catalog.connectors.base import ConnectorError, Record
from home_media_catalog.players import KodiUnavailable


def kodi_fixture(client, admin):
    source = client.post(
        "/api/v1/sources",
        headers=admin,
        json={
            "name": "Kodi NAS",
            "type": "kodi",
            "config": {
                "host": "nas",
                "database": "MyVideos131",
                "username": "reader",
                "password": "a-nonempty-private-password",
                "mariadb_write_enabled": True,
            },
        },
    )
    assert source.status_code == 201, source.text
    sid = source.json()["id"]
    client.app.state.store.apply_snapshot(
        sid,
        [
            Record(
                "movie:11",
                "movie",
                "Film",
                identifiers={"tmdb": "123"},
                metadata={"kodi_id": 11},
            )
        ],
    )
    mid = client.get("/api/v1/media", headers=admin).json()["items"][0]["id"]
    player = client.post(
        "/api/v1/players",
        headers=admin,
        json={"name": "Salon", "source_id": sid, "host": "kodi", "websocket_port": 9091},
    )
    assert player.status_code == 201
    return sid, mid


def test_fallback_is_used_only_on_unavailable_jsonrpc_and_audited(client, admin):
    sid, mid = kodi_fixture(client, admin)
    with (
        patch(
            "home_media_catalog.writeback._write_kodi",
            new_callable=AsyncMock,
            side_effect=KodiUnavailable("JSON-RPC indisponible"),
        ),
        patch(
            "home_media_catalog.writeback.write_kodi_mariadb",
            return_value="Écriture MariaDB effectuée",
        ) as sql,
    ):
        response = client.patch(
            f"/api/v1/media/{mid}/personal", json={"watched": True}, headers=admin
        )
    assert response.status_code == 200
    result = response.json()["writeback"][0]
    assert result["status"] == "updated"
    assert result["method"] == "mariadb"
    assert result["attempts"] == ["jsonrpc:unavailable", "mariadb:updated"]
    sql.assert_called_once()
    audit = client.get(f"/api/v1/sources/{sid}/writeback", headers=admin).json()
    assert len(audit) == 1
    assert audit[0]["method"] == "mariadb"
    assert audit[0]["fields"] == ["watched"]
    assert "a-nonempty-private-password" not in str(audit)


def test_mariadb_fallback_runs_after_global_jsonrpc_deadline(client, admin):
    """Exhausting the per-source JSON-RPC budget must not skip enabled SQL fallback."""
    sid, mid = kodi_fixture(client, admin)
    another = client.post(
        "/api/v1/players",
        headers=admin,
        json={"name": "Chambre", "source_id": sid, "host": "other-kodi"},
    )
    assert another.status_code == 201, another.text

    async def stalled_jsonrpc(*args, **kwargs):
        await asyncio.sleep(2)

    with (
        patch("home_media_catalog.writeback._write_kodi", side_effect=stalled_jsonrpc),
        patch(
            "home_media_catalog.writeback.write_kodi_mariadb",
            return_value="Repli MariaDB appliqué",
        ) as sql,
    ):
        response = client.patch(
            f"/api/v1/media/{mid}/personal",
            json={"watched": True},
            headers=admin,
        )
    assert response.status_code == 200, response.text
    result = response.json()["writeback"][0]
    assert result["status"] == "updated"
    assert result["method"] == "mariadb"
    assert "jsonrpc:unavailable" in result["attempts"]
    assert result["attempts"][-1] == "mariadb:updated"
    sql.assert_called_once()
    assert sql.call_args.args[0]["config"]["mariadb_write_enabled"] is True
    assert sql.call_args.args[0]["config"]["password"] == "a-nonempty-private-password"
    assert client.get("/api/v1/writebacks/status", headers=admin).json()["pending_count"] == 0


def test_explicitly_enabled_mariadb_fallback_handles_kodi_write_rejection(client, admin):
    sid, mid = kodi_fixture(client, admin)
    with (
        patch(
            "home_media_catalog.writeback._write_kodi",
            new_callable=AsyncMock,
            side_effect=ConnectorError("UpdateData refusé"),
        ),
        patch(
            "home_media_catalog.writeback.write_kodi_mariadb",
            return_value="Repli SQL appliqué",
        ) as sql,
    ):
        response = client.patch(
            f"/api/v1/media/{mid}/personal", json={"user_rating": 9}, headers=admin
        )
    assert response.status_code == 200, response.text
    result = response.json()["writeback"][0]
    assert result["status"] == "updated"
    assert result["method"] == "mariadb"
    assert result["attempts"] == ["jsonrpc:rejected", "mariadb:updated"]
    assert response.json()["writeback_state"][0]["status"] == "updated"
    sql.assert_called_once()
    assert client.get("/api/v1/writebacks/status", headers=admin).json()["pending_count"] == 0


def test_ios_state_replication_does_not_trigger_server_writeback(client, admin):
    _sid, mid = kodi_fixture(client, admin)
    headers = {**admin, "X-HMC-State-Replication": "1"}
    with patch("home_media_catalog.app.propagate_personal", new_callable=AsyncMock) as propagate:
        response = client.patch(
            f"/api/v1/media/{mid}/personal", json={"watched": True}, headers=headers
        )
    assert response.status_code == 200, response.text
    assert response.json()["personal"]["watched"] is True
    assert response.json()["writeback"] == []
    propagate.assert_not_awaited()
    assert client.get("/api/v1/writebacks/status", headers=admin).json()["pending_count"] == 0


def test_server_allows_automatic_myvideos_with_enabled_writeback(client, admin):
    response = client.post(
        "/api/v1/sources",
        headers=admin,
        json={"name": "Auto Kodi", "type": "kodi",
              "config": {"host": "nas", "username": "reader",
                         "database": "", "mariadb_write_enabled": True}},
    )
    assert response.status_code == 201, response.text
    assert response.json()["config"]["mariadb_write_enabled"] is True
    assert response.json()["config"]["database"] == ""
    source_id = response.json()["id"]
    edited = client.put(
        f"/api/v1/sources/{source_id}", headers=admin,
        json={"name": "Auto Kodi", "type": "kodi",
              "config": {"host": "nas", "username": "reader",
                         "database": "", "mariadb_write_enabled": True}},
    )
    assert edited.status_code == 200, edited.text


def test_kodi_scan_finished_triggers_local_sync(client, admin):
    sid, _mid = kodi_fixture(client, admin)
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def reachable(_config, **_kwargs):
        async def rpc(method, _params):
            assert method == "JSONRPC.Ping"
            return "pong"

        yield rpc

    with (
        patch("home_media_catalog.sync.connection", reachable),
        patch(
            "home_media_catalog.sync.scan_until_finished",
            new_callable=AsyncMock,
            return_value="websocket",
        ) as scan,
        patch(
            "home_media_catalog.sync.KodiConnector.fetch",
            return_value=[
                Record(
                    "movie:11",
                    "movie",
                    "Film",
                    identifiers={"tmdb": "123"},
                    metadata={"kodi_id": 11},
                )
            ],
        ) as fetch,
    ):
        response = client.post(f"/api/v1/sources/{sid}/scan", headers=admin)
        assert response.status_code == 202, response.text
        job_id = response.json()["id"]
        for _ in range(200):
            job = client.get(f"/api/v1/jobs/{job_id}", headers=admin).json()
            if job["status"] in ("completed", "failed"):
                break
            time.sleep(0.01)
        assert job["status"] == "completed", job
        assert job["result"]["kodi_scan"] == "finished"
        scan.assert_awaited_once()
        assert scan.call_args.args[0]["websocket_port"] == 9091
        fetch.assert_called_once()


def test_kodi_scan_disconnection_never_resynchronizes(client, admin):
    sid, _mid = kodi_fixture(client, admin)
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def reachable(_config, **_kwargs):
        async def rpc(method, _params):
            assert method == "JSONRPC.Ping"
            return "pong"

        yield rpc

    with (
        patch("home_media_catalog.sync.connection", reachable),
        patch(
            "home_media_catalog.sync.scan_until_finished",
            new_callable=AsyncMock,
            side_effect=ConnectorError("WebSocket disconnected"),
        ),
        patch("home_media_catalog.sync.KodiConnector.fetch") as fetch,
    ):
        response = client.post(f"/api/v1/sources/{sid}/scan", headers=admin)
        assert response.status_code == 202
        for _ in range(200):
            job = client.get(f"/api/v1/jobs/{response.json()['id']}", headers=admin).json()
            if job["status"] in ("completed", "failed"):
                break
            time.sleep(0.01)
        assert job["status"] == "failed"
        fetch.assert_not_called()


def test_mariadb_writer_secret_redacted(client, admin):
    sid, _ = kodi_fixture(client, admin)
    response = client.get("/api/v1/sources", headers=admin)
    assert "a-nonempty-private-password" not in response.text
    source = next(value for value in response.json() if value["id"] == sid)
    assert source["config"]["has_password"] is True
    assert "has_write_password" not in source["config"]
    assert source["config"]["mariadb_write_enabled"] is True




def test_auto_retry_registered_when_server_mariadb_settings_change(client, admin):
    sid, mid = kodi_fixture(client, admin)
    with patch(
        "home_media_catalog.writeback._write_kodi", new_callable=AsyncMock,
        side_effect=KodiUnavailable("Kodi offline"),
    ), patch(
        "home_media_catalog.writeback.write_kodi_mariadb",
        side_effect=ConnectorError("MariaDB offline"),
    ):
        response = client.patch(
            f"/api/v1/media/{mid}/personal", headers=admin, json={"watched": True}
        )
    assert response.status_code == 200
    assert response.json()["writeback_state"][0]["status"] == "pending"
    with patch(
        "home_media_catalog.writeback._write_kodi", new_callable=AsyncMock,
        side_effect=KodiUnavailable("Kodi offline"),
    ), patch(
        "home_media_catalog.writeback.write_kodi_mariadb",
        return_value="Repli MariaDB appliqué",
    ) as sql:
        updated = client.put(
            f"/api/v1/sources/{sid}", headers=admin,
            json={"name": "Kodi NAS", "type": "kodi",
                  "config": {"host": "nas", "database": "MyVideos131",
                             "username": "reader", "password": None,
                             "mariadb_write_enabled": True, "port": 3307}},
        )
    assert updated.status_code == 200, updated.text
    assert sql.call_count == 1
    assert client.get("/api/v1/writebacks/status", headers=admin).json()["pending_count"] == 0



def test_server_mariadb_fallback_clears_pending_for_watch_and_personal_rating(client, admin):
    sid, mid = kodi_fixture(client, admin)
    with (
        patch(
            "home_media_catalog.writeback._write_kodi",
            new_callable=AsyncMock,
            side_effect=KodiUnavailable("Kodi n'est plus joignable"),
        ),
        patch(
            "home_media_catalog.writeback.write_kodi_mariadb",
            return_value="Écriture MyVideos confirmée",
        ) as sql,
    ):
        response = client.patch(
            f"/api/v1/media/{mid}/personal",
            json={"watched": True, "user_rating": 8},
            headers=admin,
        )
    assert response.status_code == 200, response.text
    assert response.json()["writeback"][0]["method"] == "mariadb"
    assert response.json()["writeback"][0]["status"] == "updated"
    assert response.json()["writeback_state"][0]["status"] == "updated"
    assert client.get("/api/v1/writebacks/status", headers=admin).json()["pending_count"] == 0
    assert sql.call_count == 1
    args = sql.call_args.args
    assert args[0]["id"] == sid
    assert args[3] == {"watched": True, "user_rating": 8}
