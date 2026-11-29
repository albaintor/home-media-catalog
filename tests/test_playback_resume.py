"""Durable per-edition resume points must survive sync and reject stale writes."""

import json
from pathlib import Path

from home_media_catalog.store import Store


def _catalogue(tmp_path: Path) -> Store:
    store = Store(tmp_path / "catalog.db")
    store.initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO sources(id,name,type,config) VALUES(?,?,?,?)",
            ("source1", "Kodi", "kodi", "{}"),
        )
        conn.execute(
            "INSERT INTO works(id,kind,title) VALUES(?,?,?)",
            ("media1", "episode", "Episode one"),
        )
        payload = {
            "identifiers": {},
            "metadata": {"file": "smb://server/TV/Episode1.mkv", "kodi_id": 55},
            "formats": [], "collections": [],
            "kind": "episode", "title": "Episode one",
            "resume_seconds": 0, "total_seconds": 1000,
        }
        for edition in ("edition1", "edition2"):
            conn.execute(
                "INSERT INTO records(id,work_id,source_id,external_key,payload)"
                " VALUES(?,?,?,?,?)",
                (edition, "media1", "source1", edition, json.dumps(payload)),
            )
    return store


def test_resume_is_per_edition_and_newer_write_wins(tmp_path):
    store = _catalogue(tmp_path)
    first = store.save_playback_resume(
        "media1", "edition1", 120, 1000, "2026-10-31T09:00:00.000+00:00"
    )
    assert first["position_seconds"] == 120
    stale = store.save_playback_resume(
        "media1", "edition1", 10, 1000, "2026-10-31T08:00:00.000+00:00"
    )
    assert stale["position_seconds"] == 120
    second = store.save_playback_resume(
        "media1", "edition2", 400, 1000, "2026-10-31T09:01:00.000+00:00"
    )
    assert second["position_seconds"] == 400
    detail = store.detail("media1")
    editions = {e["id"]: e for e in detail["editions"]}
    assert editions["edition1"]["resume_seconds"] == 120
    assert editions["edition2"]["resume_seconds"] == 400
    assert detail["resume_seconds"] == 400
    assert not store.save_playback_resume(
        "media1", "does-not-exist", 1, 1000, "2026-10-31T09:02:00.000+00:00"
    )


def test_resume_survives_reinitialization(tmp_path):
    store = _catalogue(tmp_path)
    store.save_playback_resume(
        "media1", "edition1", 75.5, 1000, "2026-10-31T09:00:00.000+00:00"
    )
    reopened = Store(store.path)
    reopened.initialize()
    assert reopened.detail("media1")["editions"][0]["resume_seconds"] == 75.5


def test_catalogue_page_uses_newest_resume_and_keeps_it_after_restart(tmp_path):
    store = _catalogue(tmp_path)
    store.save_playback_resume(
        "media1", "edition1", 120, 1000, "2026-10-31T09:00:00.000+00:00"
    )
    store.save_playback_resume(
        "media1", "edition2", 400, 1000, "2026-10-31T09:01:00.000+00:00"
    )
    item = store.media(kind="episode")["items"][0]
    assert item["resume_seconds"] == 400
    assert item["total_seconds"] == 1000
    assert item["watch_status"] == "in_progress"
    assert item["playback_updated_at"] == "2026-10-31T09:01:00.000+00:00"
    store.save_playback_resume(
        "media1", "edition2", 1, 1000, "2026-10-31T08:00:00.000+00:00"
    )
    assert store.media(kind="episode")["items"][0]["resume_seconds"] == 400
    reopened = Store(store.path)
    reopened.initialize()
    assert reopened.media(kind="episode")["items"][0]["resume_seconds"] == 400


def test_series_poster_shows_partially_played_first_episode(tmp_path):
    store = _catalogue(tmp_path)
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO works(id,kind,title) VALUES(?,?,?)",
            ("show1", "tvshow", "Show"),
        )
        conn.execute(
            "UPDATE works SET parent_id=? WHERE id=?",
            ("show1", "media1"),
        )
    store.save_playback_resume(
        "media1", "edition1", 250, 1000, "2026-10-31T09:00:00.000+00:00"
    )
    show = store.media(kind="tvshow")["items"][0]
    assert show["watch_status"] == "in_progress"
    assert show["series_resume_progress"] == 0.25
    assert store.detail("show1")["series_resume_progress"] == 0.25


def test_in_progress_filter_includes_local_resume_without_kodi_scan(tmp_path):
    store = _catalogue(tmp_path)
    with store.connect() as conn:
        conn.execute("UPDATE works SET watch_status='unwatched' WHERE id='media1'")
    store.save_playback_resume(
        "media1", "edition1", 150, 1000, "2026-10-31T09:00:00.000+00:00"
    )
    assert [item["id"] for item in store.media(
        kind="episode", watch_status="in_progress"
    )["items"]] == ["media1"]
    assert not store.media(kind="episode", watch_status="unwatched")["items"]


def _set_kodi_played(store: Store, last_played: str, resume: float) -> None:
    """Simulate a Kodi re-import after Kodi itself played the episode."""
    with store.connect() as conn:
        conn.execute(
            "UPDATE works SET last_played=?,resume_seconds=?,watch_status='in_progress'"
            " WHERE id='media1'", (last_played, resume),
        )
        for (record_id, raw) in conn.execute("SELECT id,payload FROM records").fetchall():
            payload = json.loads(raw)
            if record_id == "edition1":
                payload["last_played"] = last_played
                payload["resume_seconds"] = resume
            conn.execute("UPDATE records SET payload=? WHERE id=?",
                         (json.dumps(payload), record_id))


def test_newer_kodi_playback_supersedes_app_bookmark(tmp_path):
    store = _catalogue(tmp_path)
    store.save_playback_resume(
        "media1", "edition1", 60, 1000, "2026-10-31T09:00:00.000+00:00"
    )
    # Naive Kodi times are read in the server's local time zone; one day
    # later is unambiguously newer whatever that zone is.
    _set_kodi_played(store, "2026-11-01T09:00:00", 900)
    detail = store.detail("media1")
    edition = {e["id"]: e for e in detail["editions"]}["edition1"]
    assert edition["resume_seconds"] == 900
    assert detail["resume_seconds"] == 900
    assert detail["playback_updated_at"] > "2026-10-31T09:00:00.000+00:00"
    assert edition["playback_updated_at"] == detail["playback_updated_at"]


def test_app_bookmark_newer_than_kodi_playback_still_wins(tmp_path):
    store = _catalogue(tmp_path)
    _set_kodi_played(store, "2026-10-30T09:00:00", 900)
    store.save_playback_resume(
        "media1", "edition1", 60, 1000, "2026-10-31T09:00:00.000+00:00"
    )
    detail = store.detail("media1")
    assert detail["resume_seconds"] == 60
    assert detail["playback_updated_at"] == "2026-10-31T09:00:00.000+00:00"


def test_series_ignores_episode_bookmark_superseded_by_kodi(tmp_path):
    store = _catalogue(tmp_path)
    with store.connect() as conn:
        conn.execute("INSERT INTO works(id,kind,title) VALUES('show1','tvshow','Show')")
        conn.execute("UPDATE works SET parent_id='show1' WHERE id='media1'")
    store.save_playback_resume(
        "media1", "edition1", 250, 1000, "2026-10-31T09:00:00.000+00:00"
    )
    assert store.media(kind="tvshow")["items"][0]["watch_status"] == "in_progress"
    with store.connect() as conn:
        conn.execute("UPDATE works SET last_played='2026-11-01T09:00:00' WHERE id='media1'")
    show = store.media(kind="tvshow")["items"][0]
    assert show.get("playback_updated_at") is None


def test_kodi_resume_point_wins_over_watched_play_count(tmp_path):
    """Kodi counts a play from 90 % but keeps the resume point until the
    last 8 %: such a title (play count 1 + resume) is still in progress."""
    from home_media_catalog.connectors.base import Record

    store = Store(tmp_path / "catalog.db")
    store.initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO sources(id,name,type,config) VALUES('kodi1','Kodi','kodi','{}')"
        )
    store.apply_snapshot("kodi1", [
        Record("movie:1", "movie", "Forgotten Island", watched=True, play_count=1,
               resume_seconds=6164.113, total_seconds=6766.976,
               last_played="2026-11-29T11:10:44"),
        Record("movie:2", "movie", "Finished", watched=True, play_count=1),
    ])
    items = {i["title"]: i for i in store.media(kind="movie")["items"]}
    assert items["Forgotten Island"]["watch_status"] == "in_progress"
    assert items["Forgotten Island"]["resume_seconds"] == 6164.113
    assert items["Finished"]["watch_status"] == "watched"


def _kodi_movie(tmp_path, last_played="2026-01-10T20:00:00"):
    from home_media_catalog.connectors.base import Record

    store = Store(tmp_path / "catalog.db")
    store.initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO sources(id,name,type,config) VALUES('kodi1','Kodi','kodi','{}')"
        )
    store.apply_snapshot("kodi1", [
        Record("movie:1", "movie", "Forgotten Island", watched=True, play_count=1,
               resume_seconds=6164.0, total_seconds=6767.0, last_played=last_played),
    ])
    return store, store.media(kind="movie")["items"][0]["id"]


def test_undated_legacy_unwatched_mark_yields_to_kodi_playback(tmp_path):
    store, work_id = _kodi_movie(tmp_path)
    with store.connect() as conn:
        conn.execute("INSERT INTO personal(work_id,watched) VALUES(?,0)", (work_id,))
        store._rebuild(conn, work_id)
    item = store.media(kind="movie")["items"][0]
    assert item["watch_status"] == "in_progress"
    assert item["resume_seconds"] == 6164.0


def test_mark_newer_than_kodi_playback_still_wins(tmp_path):
    store, work_id = _kodi_movie(tmp_path)
    assert store.update_personal(work_id, {"watched": False})
    item = store.media(kind="movie")["items"][0]
    assert item["watch_status"] == "unwatched"
    assert item["resume_seconds"] == 0


def test_startup_applies_playback_rules_to_unchanged_kodi_works(tmp_path):
    """A Kodi sync only rebuilds changed records: upgrade rebuilds once."""
    store, work_id = _kodi_movie(tmp_path)
    with store.connect() as conn:
        conn.execute("INSERT INTO personal(work_id,watched) VALUES(?,0)", (work_id,))
        # State written by an older release, before the new precedence rules.
        conn.execute(
            "UPDATE works SET watch_status='unwatched',resume_seconds=0 WHERE id=?",
            (work_id,),
        )
        conn.execute("DELETE FROM catalogue_meta WHERE key='kodi_playback_precedence_v1'")
    store.initialize()
    item = store.media(kind="movie")["items"][0]
    assert item["watch_status"] == "in_progress"
    assert item["resume_seconds"] == 6164.0
