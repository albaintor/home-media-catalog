"""Regression coverage for parent IDs surviving in legacy edition JSON."""

import json

from home_media_catalog.connectors.base import Record
from home_media_catalog.store import Store


def test_startup_repairs_stale_episode_parent_without_losing_personal_data(tmp_path):
    store = Store(tmp_path / "catalogue.db")
    store.initialize()
    source_id = store.save_source({"name": "Kodi", "type": "kodi"})["id"]
    store.apply_snapshot(
        source_id,
        [
            Record("tvshow:1", "tvshow", "Series", identifiers={"tmdb": "123"}),
            Record(
                "episode:1", "episode", "Recoverable", parent_key="tvshow:1",
                season=1, episode=1, watched=False, resume_seconds=60,
            ),
            Record(
                "episode:2", "episode", "Unlinked", parent_key="tvshow:missing",
                season=1, episode=2, watched=False, resume_seconds=120,
            ),
        ],
    )
    with store.connect() as conn:
        ids = {
            row["external_key"]: row["work_id"]
            for row in conn.execute("SELECT external_key,work_id FROM records")
        }
        parent = ids["tvshow:1"]
        linked = ids["episode:1"]
        unlinked = ids["episode:2"]
        for work_id in (linked, unlinked):
            conn.execute(
                "UPDATE records SET payload=json_set(payload,'$.parent_id','removed-series') "
                "WHERE work_id=?",
                (work_id,),
            )
            conn.execute("UPDATE works SET parent_id=NULL WHERE id=?", (work_id,))
            conn.execute(
                "INSERT INTO personal(work_id,user_rating,watched) VALUES(?,8,1)",
                (work_id,),
            )
        conn.execute(
            "DELETE FROM catalogue_meta WHERE key IN "
            "('episode_parent_repair_v1','kodi_playback_precedence_v1')"
        )

    # Re-run the exact startup migration that failed on existing NAS databases.
    store.initialize()
    store.initialize()
    with store.connect() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT parent_id FROM works WHERE id=?", (linked,)).fetchone()[0] == parent
        assert conn.execute("SELECT parent_id FROM works WHERE id=?", (unlinked,)).fetchone()[0] is None
        assert conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM personal WHERE user_rating=8 AND watched=1").fetchone()[0] == 2
        payload = json.loads(conn.execute(
            "SELECT payload FROM records WHERE work_id=?", (linked,)
        ).fetchone()[0])
        assert payload["parent_id"] == parent
        assert payload["parent_key"] == "tvshow:1"
        assert conn.execute(
            "SELECT COUNT(*) FROM catalogue_meta WHERE key IN "
            "('episode_parent_repair_v1','kodi_playback_precedence_v1')"
        ).fetchone()[0] == 2


def test_streaming_episode_parent_resolves_by_unique_tmdb_id(tmp_path):
    store = Store(tmp_path / "catalogue.db")
    store.initialize()
    source_id = store.save_source({"name": "Kodi", "type": "kodi"})["id"]
    store.apply_snapshot(
        source_id, [Record("tvshow:1", "tvshow", "Series", identifiers={"tmdb": "123"})]
    )
    with store.connect() as conn:
        parent = conn.execute("SELECT id FROM works").fetchone()[0]
        record = {"kind": "episode", "parent_id": "removed-series",
                  "metadata": {"streaming_parent_tmdb": 123}}
        assert store._resolve_record_parent(conn, "internal", record) == parent
        conn.execute("INSERT INTO works(id,kind) VALUES('another-series','tvshow')")
        conn.execute("INSERT INTO identifiers VALUES('another-series','tvshow','tmdb','123')")
        assert store._resolve_record_parent(conn, "internal", record) is None
