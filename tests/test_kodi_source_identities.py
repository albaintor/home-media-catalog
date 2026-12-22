"""Lightweight Kodi identity index for paired local-first iPhones."""
import pytest
from conftest import READ

from home_media_catalog.connectors.base import Record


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


def test_versions_are_separate_sources_and_older_inventory_cannot_prune_newer(store):
    older = store.save_source({"name": "MyVideos131", "type": "kodi"})["id"]
    newer = store.save_source({"name": "MyVideos135", "type": "kodi"})["id"]
    def film(key, title, tmdb, database):
        return Record(key, "movie", title, identifiers={"tmdb": str(tmdb)},
                      metadata={"database": database, "file": "smb://nas/" + title + ".mkv"})
    store.apply_snapshot(newer, [film("movie:2", "Alpha", 11, "MyVideos135"),
                                 film("movie:1", "Bravo", 22, "MyVideos135")],
                         kodi_database="MyVideos135")
    original = {x["title"]: x["id"] for x in store.media(kind="movie")["items"]}
    store.apply_snapshot(older, [film("movie:1", "Alpha", 11, "MyVideos131")],
                         kodi_database="MyVideos131")
    assert {x["title"]: x["id"] for x in store.media(kind="movie")["items"]} == original
    store.apply_snapshot(older, [], kodi_database="MyVideos131")
    assert {x["title"]: x["id"] for x in store.media(kind="movie")["items"]} == original


def test_older_schema_snapshot_is_ignored(store):
    kodi = store.save_source({"name": "Kodi", "type": "kodi"})["id"]
    store.apply_snapshot(kodi, [Record("movie:1", "movie", "Alpha",
                         identifiers={"tmdb": "11"}, metadata={"database": "MyVideos135"})],
                         kodi_database="MyVideos135")
    before = store.kodi_source_identities(kodi)
    assert before[0]["identifiers"] == {"tmdb": "11"}
    assert before[0]["database"] == "MyVideos135"
    result = store.apply_snapshot(kodi, [], kodi_database="MyVideos131")
    assert result["ignored_older_database"] == "myvideos131"
    assert store.kodi_source_identities(kodi) == before


def test_newer_schema_snapshot_replaces_inventory(store):
    kodi = store.save_source({"name": "Kodi", "type": "kodi"})["id"]
    store.apply_snapshot(kodi, [Record("movie:1", "movie", "Alpha",
                         identifiers={"tmdb": "11"}, metadata={"database": "MyVideos131"})],
                         kodi_database="MyVideos131")
    original = {x["title"]: x["id"] for x in store.media(kind="movie")["items"]}
    store.apply_snapshot(kodi, [Record("movie:7", "movie", "Alpha", identifiers={"tmdb": "11"})],
                         kodi_database="MyVideos135")
    after = store.kodi_source_identities(kodi)
    assert [(item["external_key"], item["database"]) for item in after] == [("movie:7", "MyVideos135")]
    assert {x["title"]: x["id"] for x in store.media(kind="movie")["items"]} == original
    # Later imports from the old schema no longer conflict; they are ignored.
    assert "ignored_older_database" in store.apply_snapshot(kodi, [], kodi_database="MyVideos131")
    assert store.kodi_source_identities(kodi) == after


def test_mixed_previous_schemas_no_longer_block_sync(store):
    kodi = store.save_source({"name": "Kodi", "type": "kodi"})["id"]
    store.apply_snapshot(kodi, [
        Record("movie:1", "movie", "Alpha", metadata={"database": "MyVideos131"}),
        Record("movie:2", "movie", "Bravo", metadata={"database": "MyVideos135"}),
    ])
    result = store.apply_snapshot(kodi, [Record("movie:2", "movie", "Bravo")],
                                  kodi_database="MyVideos135")
    assert "ignored_older_database" not in result
    assert [item["external_key"] for item in store.kodi_source_identities(kodi)] == ["movie:2"]


def test_episode_coordinates_survive_kodi_version_changes(store):
    older = store.save_source({"name": "Old Kodi", "type": "kodi"})["id"]
    newer = store.save_source({"name": "New Kodi", "type": "kodi"})["id"]
    store.apply_snapshot(newer, [
        Record("tvshow:100", "tvshow", "Series", identifiers={"tmdb": "111"}),
        Record("episode:200", "episode", "First", parent_key="tvshow:100", season=1, episode=1),
        Record("episode:201", "episode", "Second", parent_key="tvshow:100", season=1, episode=2),
    ], kodi_database="MyVideos135")
    original = {x["title"]: x["id"] for x in store.media(kind="episode")["items"]}
    store.apply_snapshot(older, [
        Record("tvshow:1", "tvshow", "Series", identifiers={"tmdb": "111"}),
        Record("episode:2", "episode", "First", parent_key="tvshow:1", season=1, episode=1),
    ], kodi_database="MyVideos131")
    assert {x["title"]: x["id"] for x in store.media(kind="episode")["items"]} == original
