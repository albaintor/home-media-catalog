"""Technical detail freshness is independent of the user-visible modification date."""
from home_media_catalog.connectors.base import Record


def seed(store):
    source = store.save_source({"name": "Kodi", "type": "kodi"})
    records = [
        Record("movie:1", "movie", "Alpha",
               identifiers={"imdb": "tt7654321"},
               date_added="2024-01-01T00:00:00+00:00",
               metadata={"kodi_id": 1, "file": "smb://nas/Alpha.mkv"}),
        Record("movie:2", "movie", "Bravo",
               identifiers={"imdb": "tt7654322"},
               date_added="2024-01-01T00:00:00+00:00",
               metadata={"kodi_id": 2, "file": "smb://nas/Bravo.mkv"}),
    ]
    store.apply_snapshot(source["id"], records)
    ids = {item["title"]: item["id"] for item in store.media(kind="movie")["items"]}
    return source["id"], records, ids


def revisions(store):
    return {item["media_id"]: item["revision"] for item in store.detail_revisions()}


def test_unchanged_source_import_preserves_technical_revision(store):
    source, records, ids = seed(store)
    before = revisions(store)
    assert set(before) == set(ids.values())
    assert all(len(value) == 64 for value in before.values())
    store.apply_snapshot(source, records)
    assert revisions(store) == before
    # Personal modification date is not a cache generation counter.
    with store.connect() as conn:
        conn.execute("UPDATE works SET date_modified=?", ("2000-01-01T00:00:00+00:00",))
    assert revisions(store) == before


def test_only_changed_edition_requires_rich_detail_download(store):
    source, records, ids = seed(store)
    before = revisions(store)
    stamp = store.detail(ids["Alpha"])["date_modified"]
    records[0].metadata["file"] = "smb://nas/Alpha-new.mkv"
    store.apply_snapshot(source, records)
    after = revisions(store)
    assert after[ids["Alpha"]] != before[ids["Alpha"]]
    assert after[ids["Bravo"]] == before[ids["Bravo"]]
    assert store.detail(ids["Alpha"])["date_modified"] == stamp
    result = {item["id"]: item for item in store.details_bulk(
        list(ids.values()), known_revisions=before, include_revisions=True)}
    assert result[ids["Alpha"]]["detail_revision"] == after[ids["Alpha"]]
    assert "people" in result[ids["Alpha"]]
    unchanged = result[ids["Bravo"]]
    assert unchanged["identity_only"] is True
    assert "people" not in unchanged
    assert unchanged["editions"][0]["metadata"]["kodi_id"] == 2
    assert unchanged["editions"][0]["metadata"]["file"] == "smb://nas/Bravo.mkv"


def test_api_keeps_legacy_response_and_supports_compact_identity(client, admin):
    store = client.app.state.store
    _, _, ids = seed(store)
    requested = list(ids.values())
    path = "/api/v1/media/details/batch"
    assert client.get("/api/v1/catalogue/detail-revisions").status_code == 401
    manifest = client.get("/api/v1/catalogue/detail-revisions", headers=admin)
    assert manifest.status_code == 200
    known = {item["media_id"]: item["revision"] for item in manifest.json()["items"]}
    first = client.post(path, headers=admin, json={
        "ids": requested, "include_revisions": True})
    assert first.status_code == 200, first.text
    assert {item["id"]: item["detail_revision"] for item in first.json()["items"]} == known
    compact = client.post(path, headers=admin, json={
        "ids": requested, "known_revisions": known})
    assert compact.status_code == 200, compact.text
    assert all(item["identity_only"] and "people" not in item
               for item in compact.json()["items"])
    legacy = client.post(path, headers=admin, json={"ids": requested})
    assert legacy.status_code == 200
    assert all("detail_revision" not in item and "identity_only" not in item
               for item in legacy.json()["items"])
    assert client.post(path, headers=admin, json={
        "ids": requested, "known_revisions": {"not-requested": "a" * 64}
    }).status_code == 422


def test_public_metrics_and_personal_state_do_not_invalidate_rich_detail(store):
    source, records, ids = seed(store)
    before = revisions(store)
    store.update_personal(ids["Alpha"], {"user_rating": 9, "watched": True})
    records[0].watched = True
    records[0].play_count = 1
    records[0].resume_seconds = 42
    records[0].total_seconds = 100
    store.apply_snapshot(source, records)
    store.save_tmdb_rating(ids["Alpha"], 8.5, 23)
    assert revisions(store) == before
    manifest = {item["media_id"]: item for item in store.detail_revisions()}
    alpha = manifest[ids["Alpha"]]
    detail = store.detail(ids["Alpha"])
    assert alpha["personal"] == {"user_rating": 9, "watched": True}
    assert alpha["edition_playback"][0]["resume_seconds"] == detail["editions"][0]["resume_seconds"]
    assert alpha["edition_playback"][0]["play_count"] == detail["editions"][0]["play_count"]
