"""Lightweight Kodi identity index for paired local-first iPhones."""
from home_media_catalog.connectors.base import Record

from conftest import READ


def seed(store):
    kodi = store.save_source({"name": "Kodi", "type": "kodi"})["id"]
    store.apply_snapshot(kodi, [
        Record("movie:1", "movie", "Alpha",
               metadata={"kodi_id": 1, "file": "smb://nas/Alpha.mkv"}),
        Record("movie:2", "movie", "Bravo",
               metadata={"kodi_id": 2, "file": "smb://nas/Bravo.mkv"}),
    ])
    other = store.save_source({"name": "CLZ", "type": "clz"})["id"]
    store.apply_snapshot(other, [Record("disc", "movie", "Disc only")])
    return kodi, other


def test_identities_cover_only_the_kodi_source(store):
    kodi, _ = seed(store)
    items = store.kodi_source_identities(kodi)
    ids = {item["title"]: item["id"] for item in store.media(kind="movie")["items"]}
    assert {(item["media_id"], item["kind"], item["kodi_id"], item["file"]) for item in items} == {
        (ids["Alpha"], "movie", 1, "smb://nas/Alpha.mkv"),
        (ids["Bravo"], "movie", 2, "smb://nas/Bravo.mkv"),
    }
    assert {item["external_key"] for item in items} == {"movie:1", "movie:2"}
    assert all(item["edition_id"] for item in items)


def test_identity_route_rejects_non_kodi_sources(client):
    store = client.app.state.store
    kodi, other = seed(store)
    headers = {"Authorization": f"Bearer {READ}"}
    response = client.get(f"/api/v1/sources/{kodi}/kodi-identities", headers=headers)
    assert response.status_code == 200
    assert len(response.json()["items"]) == 2
    assert client.get(f"/api/v1/sources/{other}/kodi-identities", headers=headers).status_code == 404
    assert client.get("/api/v1/sources/missing/kodi-identities", headers=headers).status_code == 404
