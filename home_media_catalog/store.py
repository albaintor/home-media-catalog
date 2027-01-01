"""Transactional local catalogue. SQLite never shares Kodi's schema or writes to MariaDB."""

import hashlib
import json
import math
import re
import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from .connectors.base import Record
from .connectors.collection_xml import COLLECTION_TYPES, DEVICE_COLLECTION_TYPES, SOURCE_TYPES
from .media_formats import AUDIO_FORMAT_LABELS, canonical_format, canonical_source_format
from .people import category as credit_category
from .people import person_view, youtube_url
from .utils import client_modified_at, fold, modification_time, now
from .watch_progress import effective_series_status

# Keep at most ten completed/failed writeback events in persistent history.
# Pending work is separate and must never be discarded by history retention.
WRITEBACK_AUDIT_MAX_ENTRIES = 10

SCHEMA = """
-- Streaming journal is durable domain state, not a regenerable cache.
CREATE TABLE IF NOT EXISTS streaming_state (
 key TEXT PRIMARY KEY, payload TEXT NOT NULL,
 modified_at TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sources (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 1, config TEXT NOT NULL DEFAULT '{}',
 last_sync TEXT, last_error TEXT
);
CREATE TABLE IF NOT EXISTS works (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL DEFAULT '',
 sort_title TEXT NOT NULL DEFAULT '', original_title TEXT, year INTEGER, plot TEXT,
 runtime_minutes INTEGER, rating REAL, user_rating REAL, popularity REAL, date_added TEXT, last_played TEXT,
 watch_status TEXT NOT NULL DEFAULT 'unknown', play_count INTEGER, resume_seconds REAL DEFAULT 0,
 total_seconds REAL DEFAULT 0, parent_id TEXT REFERENCES works(id) ON DELETE SET NULL,
 season INTEGER, episode INTEGER, genres TEXT DEFAULT '[]', formats TEXT DEFAULT '[]',
 collections TEXT DEFAULT '[]', source_types TEXT DEFAULT '[]', poster TEXT DEFAULT '[]',
 fanart TEXT DEFAULT '[]', search_text TEXT NOT NULL DEFAULT '',
 date_modified TEXT
);
-- Materialized collection index: provenance stays in works.collections, memberships
-- are indexed for paging and fast grouping. Covers are revisioned independently.
CREATE TABLE IF NOT EXISTS collections (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, normalized_name TEXT NOT NULL UNIQUE,
 merge_key TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
 is_manual INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS collections_merge_key ON collections(merge_key);
CREATE TABLE IF NOT EXISTS collection_items (
 collection_id TEXT NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
 work_id TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 PRIMARY KEY(collection_id,work_id)
);
CREATE INDEX IF NOT EXISTS collection_items_by_work ON collection_items(work_id,collection_id);
CREATE TABLE IF NOT EXISTS records (
 id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
 external_key TEXT NOT NULL, payload TEXT NOT NULL,
 UNIQUE(source_id,external_key)
);
CREATE INDEX IF NOT EXISTS records_work ON records(work_id);
CREATE INDEX IF NOT EXISTS records_source ON records(source_id);
-- Playback resumes belong to an edition, not a movie title or Kodi player.
-- The user position survives catalogue rescans and never edits source imports.
CREATE TABLE IF NOT EXISTS playback_resume (
 work_id TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 edition_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
 position_seconds REAL NOT NULL,
 total_seconds REAL NOT NULL,
 updated_at TEXT NOT NULL,
 PRIMARY KEY(work_id,edition_id)
);
CREATE INDEX IF NOT EXISTS playback_resume_updated ON playback_resume(updated_at);
CREATE TABLE IF NOT EXISTS identifiers (
 work_id TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 kind TEXT NOT NULL, namespace TEXT NOT NULL, value TEXT NOT NULL,
 PRIMARY KEY(work_id,namespace,value)
);
CREATE INDEX IF NOT EXISTS identifier_lookup ON identifiers(kind,namespace,value);
CREATE INDEX IF NOT EXISTS work_sort_title ON works(sort_title,id);
CREATE INDEX IF NOT EXISTS work_date ON works(date_added,id);
CREATE INDEX IF NOT EXISTS work_kind_watch ON works(kind,watch_status);
CREATE INDEX IF NOT EXISTS work_parent_kind_season ON works(parent_id,kind,season,episode);
CREATE VIRTUAL TABLE IF NOT EXISTS works_fts USING fts5(work_id UNINDEXED, search_text, tokenize='unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE IF NOT EXISTS works_title_fts USING fts5(work_id UNINDEXED, titles, tokenize='unicode61 remove_diacritics 2');
CREATE INDEX IF NOT EXISTS work_kind_year ON works(kind,year);
CREATE TABLE IF NOT EXISTS catalogue_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS players (
 id TEXT PRIMARY KEY, name TEXT NOT NULL,
 source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
 config TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
 id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
 status TEXT NOT NULL, created_at TEXT NOT NULL, finished_at TEXT, result TEXT, error TEXT,
 operation TEXT NOT NULL DEFAULT 'kodi_sync',
 progress_phase TEXT, progress_current INTEGER NOT NULL DEFAULT 0,
 progress_total INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS personal (
 work_id TEXT PRIMARY KEY REFERENCES works(id) ON DELETE CASCADE,
 user_rating REAL, watched INTEGER
);
CREATE TABLE IF NOT EXISTS work_person_ids (
 work_id TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 namespace TEXT NOT NULL, person_id TEXT NOT NULL,
 PRIMARY KEY(namespace,person_id,work_id)
);
CREATE INDEX IF NOT EXISTS work_person_ids_by_work ON work_person_ids(work_id);
CREATE TABLE IF NOT EXISTS work_person_names (
 work_id TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 name_fold TEXT NOT NULL,
 tmdb_id TEXT NOT NULL DEFAULT '',
 imdb_id TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(work_id,name_fold,tmdb_id,imdb_id)
);
CREATE INDEX IF NOT EXISTS work_person_names_by_name ON work_person_names(name_fold,work_id);
CREATE TABLE IF NOT EXISTS work_person_roles (
 work_id TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 name_fold TEXT NOT NULL, category TEXT NOT NULL,
 PRIMARY KEY(work_id,name_fold,category)
);
CREATE INDEX IF NOT EXISTS work_person_roles_by_name ON work_person_roles(name_fold,category,work_id);
CREATE TABLE IF NOT EXISTS device_tokens (
 token_hash TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL,
 created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS enrichment (
 work_id TEXT PRIMARY KEY REFERENCES works(id) ON DELETE CASCADE,
 payload TEXT NOT NULL, updated_at TEXT NOT NULL
);
-- Monotonic artwork-change cursor; other iOS devices can refresh a
-- handful of posters without downloading the entire catalogue.
CREATE TABLE IF NOT EXISTS artwork_changes (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 work_id TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
-- Monotonic public-rating cursor. Bulk TMDB rating refreshes must not bump
-- enrichment revisions, which would re-download every rich detail on iOS.
CREATE TABLE IF NOT EXISTS rating_changes (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 work_id TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS playback_locations (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
 target TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS playback_location_options (
 location_id TEXT PRIMARY KEY REFERENCES playback_locations(id) ON DELETE CASCADE,
 public_config TEXT NOT NULL DEFAULT '{}', password_cipher TEXT
);
-- Trusted-device credentials are encrypted and never part of public descriptors.
CREATE TABLE IF NOT EXISTS playback_trusted_devices (
 location_id TEXT PRIMARY KEY REFERENCES playback_locations(id) ON DELETE CASCADE,
 token_cipher TEXT NOT NULL, revision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS playback_oauth_apps (
 provider TEXT PRIMARY KEY, client_id TEXT NOT NULL,
 secret_cipher TEXT, redirect_url TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS playback_cloud_credentials (
 location_id TEXT PRIMARY KEY REFERENCES playback_locations(id) ON DELETE CASCADE,
 provider TEXT NOT NULL, token_cipher TEXT NOT NULL, updated_at TEXT NOT NULL
);
-- Native TV protocol credentials contain private pairing keys. They are
-- encrypted by the application before entering SQLite and excluded from
-- catalogue backups. The opaque payload is shared only with paired admin
-- clients over the private credential API.
CREATE TABLE IF NOT EXISTS playback_tv_pairings (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
 host TEXT NOT NULL, port INTEGER NOT NULL,
 credential_cipher TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lists (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
 revision INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS list_items (
 list_id TEXT NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
 work_id TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 position INTEGER NOT NULL, PRIMARY KEY(list_id,work_id)
);
CREATE INDEX IF NOT EXISTS list_order ON list_items(list_id,position);
-- Per-media detail queries use EXISTS (... WHERE work_id=?); without
-- this index SQLite scans list memberships for every imported detail.
CREATE INDEX IF NOT EXISTS list_items_by_work ON list_items(work_id,list_id);
-- Home favorites: catalogue works, collections and lists pinned by the user.
-- References are opaque IDs; clients hide entries that no longer resolve.
CREATE TABLE IF NOT EXISTS favorites (
 kind TEXT NOT NULL CHECK(kind IN ('media','collection','list')),
 item_id TEXT NOT NULL, added_at TEXT NOT NULL,
 position INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(kind,item_id)
);
-- People (cast and crew) liked by the user. The key is "tmdb:<id>",
-- "imdb:<id>" or "name:<folded name>"; name and portrait are kept so the
-- liked people grid resolves without any catalogue work.
CREATE TABLE IF NOT EXISTS liked_people (
 person_key TEXT PRIMARY KEY, name TEXT NOT NULL,
 tmdb_id TEXT, imdb_id TEXT, thumbnail TEXT, added_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS writeback_audit (
 id TEXT PRIMARY KEY, work_id TEXT REFERENCES works(id) ON DELETE SET NULL,
 source_id TEXT REFERENCES sources(id) ON DELETE SET NULL,
 source_name TEXT NOT NULL, source_type TEXT NOT NULL, created_at TEXT NOT NULL,
 status TEXT NOT NULL, method TEXT, attempts TEXT NOT NULL, fields TEXT NOT NULL,
 message TEXT
);
CREATE INDEX IF NOT EXISTS writeback_audit_by_work ON writeback_audit(work_id,created_at DESC);
CREATE INDEX IF NOT EXISTS writeback_audit_by_source ON writeback_audit(source_id,created_at DESC);
CREATE TABLE IF NOT EXISTS writeback_pending (
 id TEXT PRIMARY KEY,
 work_id TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
 changes TEXT NOT NULL,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 retry_count INTEGER NOT NULL DEFAULT 0,
 last_error TEXT,
 UNIQUE(work_id,source_id)
);
CREATE INDEX IF NOT EXISTS writeback_pending_by_date ON writeback_pending(updated_at DESC);
PRAGMA user_version = 2;
"""


def encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def person_ids(work_id: str, members: Any) -> list[tuple[str, str, str]]:
    """Extract person identities; never confuse media IDs with cast IDs."""
    if not isinstance(members, list):
        return []
    identities = []
    for member in members:
        if not isinstance(member, dict):
            continue
        for namespace, key, pattern in (
            ("tmdb", "tmdb_id", r"[0-9]+"),
            ("imdb", "imdb_id", r"nm[0-9]+"),
        ):
            candidate = str(member.get(key) or "")
            if re.fullmatch(pattern, candidate):
                identities.append((namespace, candidate, work_id))
    return identities


def person_names(work_id: str, members: Any) -> list[tuple[str, str, str, str]]:
    """Index credit names together with identity claims, if available."""
    if not isinstance(members, list):
        return []
    credits = []
    for member in members:
        if not isinstance(member, dict) or not isinstance(member.get("name"), str):
            continue
        name = fold(member["name"].strip())
        if not name:
            continue
        tmdb = str(member.get("tmdb_id") or "")
        imdb = str(member.get("imdb_id") or "")
        credits.append(
            (
                work_id,
                name,
                tmdb if re.fullmatch(r"[0-9]+", tmdb) else "",
                imdb if re.fullmatch(r"nm[0-9]+", imdb) else "",
            )
        )
    return credits


def person_roles(work_id: str, members: Any) -> list[tuple[str, str, str]]:
    """Extract normalized names and canonical credit categories."""
    if not isinstance(members, list):
        return []
    result = []
    for member in members:
        if not isinstance(member, dict) or not isinstance(member.get("name"), str):
            continue
        name = fold(member["name"].strip())
        if not name:
            continue
        role = str(member.get("category") or "")
        role = credit_category(
            role if role not in ("crew", "") else str(member.get("role") or role)
        )
        result.append((work_id, name, role))
    return result


class Store:
    def __init__(self, path: Path):
        self.path = path

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.parent.chmod(0o700)
        with self.connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > 2:
                raise RuntimeError(
                    "Catalogue schema is newer than this application; do not downgrade."
                )
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            if "popularity" not in {row["name"] for row in conn.execute("PRAGMA table_info(works)")}:
                conn.execute("ALTER TABLE works ADD COLUMN popularity REAL")
                conn.execute(
                    "UPDATE works SET popularity=json_extract(e.payload,'$.tmdb_popularity') "
                    "FROM enrichment e WHERE e.work_id=works.id "
                    "AND json_type(e.payload,'$.tmdb_popularity') IN ('real','integer')"
                )
            conn.execute("CREATE INDEX IF NOT EXISTS works_popularity ON works(popularity,id)")
            # Existing SQLite databases predate locally managed collections.
            if "is_manual" not in {
                row["name"] for row in conn.execute("PRAGMA table_info(collections)")
            }:
                conn.execute(
                    "ALTER TABLE collections ADD COLUMN is_manual INTEGER NOT NULL DEFAULT 0"
                )
            # Membership dates are independent of catalogue dates and cover revisions.
            # Existing memberships have no recoverable timestamp; leave NULL.
            for table, columns in (
                ("lists", ("updated_at",)),
                ("collections", ("created_at", "updated_at")),
                ("list_items", ("added_at",)),
                ("collection_items", ("added_at",)),
            ):
                existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                for column in columns:
                    if column not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
            if "position" not in {row["name"] for row in conn.execute("PRAGMA table_info(collection_items)")}:
                conn.execute("ALTER TABLE collection_items ADD COLUMN position INTEGER")
                conn.execute("""WITH ranked AS (
                        SELECT ci.collection_id,ci.work_id,ROW_NUMBER() OVER (PARTITION BY ci.collection_id ORDER BY
                                 (w.year IS NULL OR w.year<=0),w.year,w.sort_title,w.id)-1 AS pos
                        FROM collection_items ci JOIN works w ON w.id=ci.work_id
                        JOIN collections c ON c.id=ci.collection_id WHERE c.is_manual=1
                    )
                    UPDATE collection_items SET position=ranked.pos FROM ranked
                    WHERE collection_items.collection_id=ranked.collection_id AND collection_items.work_id=ranked.work_id""")
            conn.executescript("""
                CREATE INDEX IF NOT EXISTS collection_items_by_position ON collection_items(collection_id,position,work_id);
                CREATE TRIGGER IF NOT EXISTS collection_position_append AFTER INSERT ON collection_items
                WHEN NEW.position IS NULL AND EXISTS(SELECT 1 FROM collections WHERE id=NEW.collection_id AND is_manual=1)
                BEGIN
                    UPDATE collection_items SET position=(
                        SELECT COALESCE(MAX(position),-1)+1 FROM collection_items WHERE collection_id=NEW.collection_id
                    ) WHERE collection_id=NEW.collection_id AND work_id=NEW.work_id;
                END;
            """)
            # A timestamp is assigned only on actual membership changes, not
            # on cover revision bumps or ordinary metadata refreshes.
            conn.executescript("""
                CREATE TRIGGER IF NOT EXISTS list_dates_insert AFTER INSERT ON lists
                BEGIN
                    UPDATE lists SET updated_at=NEW.created_at WHERE id=NEW.id;
                END;
                CREATE TRIGGER IF NOT EXISTS collection_dates_insert AFTER INSERT ON collections
                BEGIN
                    UPDATE collections SET created_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),
                    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=NEW.id;
                END;
                CREATE TRIGGER IF NOT EXISTS list_dates_metadata AFTER UPDATE OF name,description ON lists
                WHEN OLD.name IS NOT NEW.name OR OLD.description IS NOT NEW.description
                BEGIN
                    UPDATE lists SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=NEW.id;
                END;
                CREATE TRIGGER IF NOT EXISTS collection_dates_metadata AFTER UPDATE OF name ON collections
                WHEN OLD.name IS NOT NEW.name
                BEGIN
                    UPDATE collections SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=NEW.id;
                END;
                CREATE TRIGGER IF NOT EXISTS list_dates_add AFTER INSERT ON list_items
                BEGIN
                    UPDATE list_items SET added_at=COALESCE(NEW.added_at,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                    WHERE list_id=NEW.list_id AND work_id=NEW.work_id;
                    UPDATE lists SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=NEW.list_id;
                END;
                CREATE TRIGGER IF NOT EXISTS collection_dates_add AFTER INSERT ON collection_items
                BEGIN
                    UPDATE collection_items SET added_at=COALESCE(NEW.added_at,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                    WHERE collection_id=NEW.collection_id AND work_id=NEW.work_id;
                    UPDATE collections SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=NEW.collection_id;
                END;
                CREATE TRIGGER IF NOT EXISTS list_dates_remove AFTER DELETE ON list_items
                BEGIN
                    UPDATE lists SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=OLD.list_id;
                END;
                CREATE TRIGGER IF NOT EXISTS collection_dates_remove AFTER DELETE ON collection_items
                BEGIN
                    UPDATE collections SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=OLD.collection_id;
                END;
                CREATE TRIGGER IF NOT EXISTS list_dates_reorder AFTER UPDATE OF position ON list_items
                WHEN OLD.position IS NOT NEW.position
                BEGIN
                    UPDATE lists SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=NEW.list_id;
                END;
            """)
            # Last user-visible change (edition, metadata, watch status, rating).
            # Never derived from sources, so rebuilds and rescans preserve it.
            if "date_modified" not in {
                row["name"] for row in conn.execute("PRAGMA table_info(works)")
            }:
                conn.execute("ALTER TABLE works ADD COLUMN date_modified TEXT")
            # When the user last marked a work watched/unwatched. A later Kodi
            # playback supersedes that mark (NULL: mark predating this column).
            if "watched_at" not in {
                row["name"] for row in conn.execute("PRAGMA table_info(personal)")
            }:
                conn.execute("ALTER TABLE personal ADD COLUMN watched_at TEXT")
            # Favorites gained a user-defined order: keep the previous
            # display (most recently added first) for existing rows.
            if "position" not in {
                row["name"] for row in conn.execute("PRAGMA table_info(favorites)")
            }:
                conn.execute(
                    "ALTER TABLE favorites ADD COLUMN position INTEGER NOT NULL DEFAULT 0"
                )
                conn.execute(
                    "UPDATE favorites SET position=(SELECT COUNT(*) FROM favorites f "
                    "WHERE f.added_at>favorites.added_at)"
                )
            # Music tables are additive and independent from video works.
            from .music import MusicCatalogue

            MusicCatalogue.initialize(conn)
            # Enforce retention once for databases created by older releases.
            self._prune_writeback_audit(conn)
            # Remove obsolete separate-writer secrets on existing installations.
            for row in conn.execute("SELECT id,config FROM sources WHERE type='kodi'"):
                saved = json.loads(row["config"])
                if "write_username" in saved or "write_password" in saved:
                    saved.pop("write_username", None)
                    saved.pop("write_password", None)
                    conn.execute(
                        "UPDATE sources SET config=? WHERE id=?", (encode(saved), row["id"])
                    )
            # Backfill persisted collection memberships without a source re-import.
            # The marker avoids JSON scans on every server startup.
            if not conn.execute(
                "SELECT 1 FROM catalogue_meta WHERE key='collections_index_v1'"
            ).fetchone():
                for row in conn.execute(
                    "SELECT id FROM works WHERE kind IN ('movie','tvshow')"
                ).fetchall():
                    self._sync_collections(conn, row["id"])
                conn.execute(
                    "INSERT INTO catalogue_meta(key,value) VALUES('collections_index_v1',?)",
                    (now(),),
                )
            # Backfill the new title-only index for existing installations without
            # requiring users to reimport their Kodi or CLZ data.
            if not conn.execute("SELECT 1 FROM works_title_fts LIMIT 1").fetchone():
                conn.executemany(
                    "INSERT INTO works_title_fts(work_id,titles) VALUES(?,?)",
                    (
                        (
                            row["id"],
                            fold(" ".join(filter(None, (row["title"], row["original_title"])))),
                        )
                        for row in conn.execute("SELECT id,title,original_title FROM works")
                    ),
                )
            # Populate the indexed person identities once for existing NAS catalogues.
            # This avoids rescanning Kodi/TMDB and preserves manually imported credits.
            if not conn.execute(
                "SELECT 1 FROM catalogue_meta WHERE key='person_ids_index_v1'"
            ).fetchone():
                for record in conn.execute("SELECT work_id,payload FROM records"):
                    metadata = json.loads(record["payload"]).get("metadata", {})
                    if not isinstance(metadata, dict):
                        continue
                    for key in ("people", "cast"):
                        conn.executemany(
                            "INSERT OR IGNORE INTO work_person_ids(namespace,person_id,work_id)"
                            " VALUES(?,?,?)",
                            person_ids(record["work_id"], metadata.get(key)),
                        )
                for record in conn.execute("SELECT work_id,payload FROM enrichment"):
                    conn.executemany(
                        "INSERT OR IGNORE INTO work_person_ids(namespace,person_id,work_id)"
                        " VALUES(?,?,?)",
                        person_ids(record["work_id"], json.loads(record["payload"]).get("people")),
                    )
                conn.execute(
                    "INSERT INTO catalogue_meta(key,value) VALUES('person_ids_index_v1',?)",
                    (now(),),
                )
            # Rebuild the small normalized credit-name index once for databases
            # populated before name-assisted searches were introduced.
            if not conn.execute(
                "SELECT 1 FROM catalogue_meta WHERE key='person_names_index_v1'"
            ).fetchone():
                for record in conn.execute("SELECT work_id,payload FROM records"):
                    metadata = json.loads(record["payload"]).get("metadata", {})
                    if isinstance(metadata, dict):
                        for key in ("people", "cast"):
                            conn.executemany(
                                "INSERT OR IGNORE INTO work_person_names"
                                "(work_id,name_fold,tmdb_id,imdb_id) VALUES(?,?,?,?)",
                                person_names(record["work_id"], metadata.get(key)),
                            )
                for record in conn.execute("SELECT work_id,payload FROM enrichment"):
                    conn.executemany(
                        "INSERT OR IGNORE INTO work_person_names"
                        "(work_id,name_fold,tmdb_id,imdb_id) VALUES(?,?,?,?)",
                        person_names(
                            record["work_id"], json.loads(record["payload"]).get("people")
                        ),
                    )
                conn.execute(
                    "INSERT INTO catalogue_meta(key,value) VALUES('person_names_index_v1',?)",
                    (now(),),
                )
            # Backfill role-aware names without requiring a Kodi resynchronization.
            if not conn.execute(
                "SELECT 1 FROM catalogue_meta WHERE key='person_roles_index_v1'"
            ).fetchone():
                for record in conn.execute("SELECT work_id,payload FROM records"):
                    metadata = json.loads(record["payload"]).get("metadata") or {}
                    if not isinstance(metadata, dict):
                        continue
                    for field in ("people", "cast"):
                        conn.executemany(
                            "INSERT OR IGNORE INTO work_person_roles VALUES(?,?,?)",
                            person_roles(record["work_id"], metadata.get(field)),
                        )
                    directors = metadata.get("director") or ""
                    if isinstance(directors, str):
                        conn.executemany(
                            "INSERT OR IGNORE INTO work_person_roles VALUES(?,?,?)",
                            (
                                (record["work_id"], fold(name.strip()), "director")
                                for name in directors.split(" / ")
                                if name.strip()
                            ),
                        )
                for record in conn.execute("SELECT work_id,payload FROM enrichment"):
                    conn.executemany(
                        "INSERT OR IGNORE INTO work_person_roles VALUES(?,?,?)",
                        person_roles(
                            record["work_id"], json.loads(record["payload"]).get("people")
                        ),
                    )
                conn.execute(
                    "INSERT INTO catalogue_meta(key,value) VALUES('person_roles_index_v1',?)",
                    (now(),),
                )
            # Compatible migration for existing NAS installations (schema v2).
            job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
            for column, definition in (
                ("progress_phase", "TEXT"),
                ("progress_current", "INTEGER NOT NULL DEFAULT 0"),
                ("progress_total", "INTEGER NOT NULL DEFAULT 0"),
                ("operation", "TEXT NOT NULL DEFAULT 'kodi_sync'"),
            ):
                if column not in job_columns:
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {column} {definition}")
            # Label pre-migration collection jobs correctly, without changing their history.
            conn.execute(
                "UPDATE jobs SET operation='collection_import' WHERE operation='kodi_sync' "
                "AND source_id IN (SELECT id FROM sources WHERE type!='kodi')"
            )
            conn.execute(
                "UPDATE jobs SET status='failed',finished_at=?,error='Application restarted before the job completed' WHERE status IN ('pending','running')",
                (now(),),
            )
            # Reconcile pre-existing separate Kodi/CLZ works once when upgrading.
            # v2 includes strong ID matches even when titles or years differ.
            if not conn.execute(
                "SELECT 1 FROM catalogue_meta WHERE key='identity_matching_v2'"
            ).fetchone():
                self._reconcile_titles(conn)
                conn.execute(
                    "INSERT OR REPLACE INTO catalogue_meta(key,value) VALUES('identity_matching_v2',?)",
                    (now(),),
                )
            # Rebuild affected works from their CLZ source records once, so an
            # existing NAS database gets physical 4K UHD disc badges on upgrade.
            if not conn.execute(
                "SELECT 1 FROM catalogue_meta WHERE key='uhd_disc_formats_v1'"
            ).fetchone():
                old_uhd_works = [
                    row["work_id"]
                    for row in conn.execute(
                        "SELECT DISTINCT r.work_id FROM records r "
                        "JOIN sources s ON s.id=r.source_id "
                        "WHERE s.type='clz' AND r.payload LIKE '%4K UHD%'"
                    )
                ]
                for work_id in old_uhd_works:
                    self._rebuild(conn, work_id)
                conn.execute(
                    "INSERT INTO catalogue_meta(key,value) VALUES('uhd_disc_formats_v1',?)",
                    (now(),),
                )
            # Repair legacy parent IDs left in record JSON after a series was
            # deleted or merged. The relational FK was cleared automatically,
            # but rebuilding an episode used to restore the obsolete ID.
            if not conn.execute(
                "SELECT 1 FROM catalogue_meta WHERE key='episode_parent_repair_v1'"
            ).fetchone():
                stale_parents = [
                    row[0]
                    for row in conn.execute(
                        "SELECT DISTINCT r.work_id FROM records r "
                        "JOIN works w ON w.id=r.work_id "
                        "LEFT JOIN works p ON p.id=json_extract(r.payload,'$.parent_id') "
                        "WHERE w.kind='episode' "
                        "AND json_extract(r.payload,'$.parent_id') IS NOT NULL "
                        "AND (p.id IS NULL OR p.kind!='tvshow')"
                    )
                ]
                for work_id in stale_parents:
                    self._rebuild(conn, work_id)
                conn.execute(
                    "INSERT INTO catalogue_meta(key,value) VALUES('episode_parent_repair_v1',?)",
                    (now(),),
                )
            self.apply_playback_precedence(conn)
        self.path.chmod(0o600)


    # Maintenance is intentionally scoped to the Home Media Catalog SQLite
    # catalogue. It never issues SQL DELETE against Kodi/MyVideos MariaDB.
    @staticmethod
    def _endpoint(config: dict, *, kodi: bool = False) -> str:
        host = str(config.get("host") or "").strip().lower().rstrip(".")
        if not host:
            return ""
        port = int(config.get("port") or (8080 if kodi else 3306))
        return f"{host}:{port}" + (":https" if config.get("tls") else ":http") if kodi else f"{host}:{port}"

    @classmethod
    def _duplicate_source_map(cls, conn: sqlite3.Connection) -> dict[str, str]:
        sources = [dict(r) for r in conn.execute("SELECT rowid,* FROM sources ORDER BY rowid")]
        players = [dict(r) for r in conn.execute("SELECT source_id,config FROM players")]
        endpoints = defaultdict(set)
        for row in players:
            endpoint = cls._endpoint(json.loads(row["config"]), kodi=True)
            if endpoint:
                endpoints[row["source_id"]].add(endpoint)
        duplicates = {}
        canonical: list[dict] = []
        for source in sources:
            kind = source["type"]
            config = json.loads(source["config"])
            matched = []
            for existing in canonical:
                if existing["type"] != kind:
                    continue
                if kind != "kodi":
                    matched.append(existing)
                    continue
                maria = cls._endpoint(config)
                other_maria = cls._endpoint(json.loads(existing["config"]))
                if (maria and maria == other_maria) or endpoints[source["id"]].intersection(
                    endpoints[existing["id"]]
                ):
                    matched.append(existing)
            # An ambiguous Kodi endpoint cannot be reconciled safely.
            if len(matched) == 1:
                duplicates[source["id"]] = matched[0]["id"]
            else:
                canonical.append(source)
        return duplicates

    def catalogue_maintenance_preview(self) -> dict[str, Any]:
        with self.connect() as conn:
            mappings = self._duplicate_source_map(conn)
            orphan_works = conn.execute(
                "SELECT COUNT(*) FROM works w WHERE NOT EXISTS("
                "SELECT 1 FROM records r WHERE r.work_id=w.id)"
            ).fetchone()[0]
            duplicate_records = sum(
                conn.execute(
                    "SELECT COUNT(*) FROM records r WHERE r.source_id=? "
                    "AND EXISTS(SELECT 1 FROM records k WHERE k.source_id=? "
                    "AND k.external_key=r.external_key)",
                    (old, canonical),
                ).fetchone()[0]
                for old, canonical in mappings.items()
            )
            return {
                "duplicate_sources": len(mappings),
                "duplicate_records": duplicate_records,
                "orphan_works": orphan_works,
                "orphan_players": conn.execute(
                    "SELECT COUNT(*) FROM players p WHERE NOT EXISTS "
                    "(SELECT 1 FROM sources s WHERE s.id=p.source_id)"
                ).fetchone()[0],
                "orphan_records": conn.execute(
                    "SELECT COUNT(*) FROM records r WHERE NOT EXISTS "
                    "(SELECT 1 FROM sources s WHERE s.id=r.source_id) "
                    "OR NOT EXISTS(SELECT 1 FROM works w WHERE w.id=r.work_id)"
                ).fetchone()[0],
                "sources": conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0],
                "works": conn.execute("SELECT COUNT(*) FROM works").fetchone()[0],
            }

    def maintain_catalogue(
        self, *, reset: bool = False, reset_content: bool = False
    ) -> dict[str, Any]:
        if reset and reset_content:
            raise ValueError("Choose a single catalogue maintenance operation.")
        if reset_content:
            # Retain configured sources, Kodi instances, passwords and list
            # definitions. Foreign-key cascades remove records, personal data,
            # pending writebacks and list memberships with the media works.
            # The external Kodi / MyVideos database is never modified.
            with self.connect() as conn:
                conn.execute("DELETE FROM works")
                conn.execute("DELETE FROM jobs")
                conn.execute("DELETE FROM catalogue_meta")
                conn.execute("DELETE FROM writeback_audit")
                conn.execute("DELETE FROM works_fts")
                conn.execute("DELETE FROM works_title_fts")
                conn.execute("UPDATE sources SET last_sync=NULL, last_error=NULL")
                if conn.execute("PRAGMA foreign_key_check").fetchone():
                    raise RuntimeError("Catalogue reset failed integrity checks; rolled back.")
            return {
                "status": "content_reset",
                "preserved": ["sources", "players", "lists", "device_tokens",
                              "playback_locations", "playback_cloud_credentials",
                              "playback_tv_pairings",
                              "playback_oauth_apps"],
            }
        if reset:
            with self.connect() as conn:
                # Preserve server credentials/device tokens, playback network
                # locations, cloud credentials, OAuth apps and other settings.
                for table in ("sources", "works", "lists", "jobs", "catalogue_meta"):
                    conn.execute(f"DELETE FROM {table}")
                conn.execute("DELETE FROM writeback_audit")
                conn.execute("DELETE FROM works_fts")
                conn.execute("DELETE FROM works_title_fts")
            return {"status": "reset",
                    "preserved": ["device_tokens", "playback_locations",
                                  "playback_cloud_credentials", "playback_tv_pairings",
                                  "playback_oauth_apps"]}
        removed_sources = 0
        skipped_ambiguous = 0
        collapsed_records = 0
        with self.connect() as conn:
            mappings = self._duplicate_source_map(conn)
            for old_id, keep_id in mappings.items():
                # Canonical server source configuration and UUID win.
                # Colliding external keys are duplicates of the same imported
                # source. Preserve personal values and playlist membership.
                rows = conn.execute(
                    "SELECT id,work_id,external_key FROM records WHERE source_id=?",
                    (old_id,),
                ).fetchall()
                for record in rows:
                    same = conn.execute(
                        "SELECT work_id FROM records WHERE source_id=? AND external_key=?",
                        (keep_id, record["external_key"]),
                    ).fetchone()
                    if same:
                        keep_work, drop_work = same["work_id"], record["work_id"]
                        if keep_work != drop_work:
                            current = conn.execute(
                                "SELECT user_rating,watched FROM personal WHERE work_id=?",
                                (drop_work,),
                            ).fetchone()
                            if current:
                                conn.execute(
                                    "INSERT OR IGNORE INTO personal(work_id,user_rating,watched) VALUES(?,?,?)",
                                    (keep_work, current["user_rating"], current["watched"]),
                                )
                                conn.execute(
                                    "UPDATE personal SET user_rating=COALESCE(user_rating,?),"
                                    "watched=COALESCE(watched,?) WHERE work_id=?",
                                    (current["user_rating"], current["watched"], keep_work),
                                )
                            conn.execute(
                                "INSERT OR IGNORE INTO list_items(list_id,work_id,position,added_at) "
                                "SELECT list_id,?,position,added_at FROM list_items WHERE work_id=?",
                                (keep_work, drop_work),
                            )
                        conn.execute("DELETE FROM records WHERE id=?", (record["id"],))
                        collapsed_records += 1
                    else:
                        conn.execute(
                            "UPDATE records SET source_id=? WHERE id=?", (keep_id, record["id"])
                        )
                for player in conn.execute(
                    "SELECT id,config FROM players WHERE source_id=?", (old_id,)
                ).fetchall():
                    endpoint = self._endpoint(json.loads(player["config"]), kodi=True)
                    existing = [
                        self._endpoint(json.loads(item["config"]), kodi=True)
                        for item in conn.execute(
                            "SELECT config FROM players WHERE source_id=?", (keep_id,)
                        )
                    ]
                    if endpoint and endpoint in existing:
                        conn.execute("DELETE FROM players WHERE id=?", (player["id"],))
                    else:
                        conn.execute(
                            "UPDATE players SET source_id=? WHERE id=?", (keep_id, player["id"])
                        )
                # Keep old queued writebacks when there is no corresponding
                # canonical work/source pair. A collision is retained in the
                # canonical entry, rather than replacing an already pending edit.
                for row in conn.execute(
                    "SELECT id,work_id,changes FROM writeback_pending WHERE source_id=?", (old_id,)
                ).fetchall():
                    collision = conn.execute(
                        "SELECT id,changes FROM writeback_pending WHERE work_id=? AND source_id=?",
                        (row["work_id"], keep_id),
                    ).fetchone()
                    if collision:
                        existing = json.loads(collision["changes"])
                        for key, value in json.loads(row["changes"]).items():
                            existing.setdefault(key, value)
                        conn.execute("UPDATE writeback_pending SET changes=? WHERE id=?",
                                     (encode(existing), collision["id"]))
                        conn.execute("DELETE FROM writeback_pending WHERE id=?", (row["id"],))
                    else:
                        conn.execute("UPDATE writeback_pending SET source_id=? WHERE id=?",
                                     (keep_id, row["id"]))
                conn.execute("UPDATE writeback_audit SET source_id=? WHERE source_id=?",
                             (keep_id, old_id))
                conn.execute("DELETE FROM sources WHERE id=?", (old_id,))
                removed_sources += 1
            # SQLite FK cascades clean normal orphans. Legacy databases can
            # also contain dangling rows written while FK checks were disabled.
            conn.execute("DELETE FROM records WHERE source_id NOT IN (SELECT id FROM sources) "
                         "OR work_id NOT IN (SELECT id FROM works)")
            conn.execute("DELETE FROM players WHERE source_id NOT IN (SELECT id FROM sources)")
            conn.execute("DELETE FROM list_items WHERE list_id NOT IN (SELECT id FROM lists) "
                         "OR work_id NOT IN (SELECT id FROM works)")
            self._prune(conn)
            # Make search indexes consistent after collapsing duplicate works.
            for table in ("works_fts", "works_title_fts"):
                conn.execute(f"DELETE FROM {table} WHERE work_id NOT IN (SELECT id FROM works)")
            stale = conn.execute("PRAGMA foreign_key_check").fetchall()
            if stale:
                raise RuntimeError("Foreign-key errors remain; maintenance rolled back.")
        return {
            "status": "cleaned",
            "merged_sources": removed_sources,
            "merged_records": collapsed_records,
            "ambiguous_sources_skipped": skipped_ambiguous,
        }

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _playback_location_view(conn, row):
        value = dict(row)
        option = conn.execute(
            "SELECT public_config,password_cipher FROM playback_location_options "
            "WHERE location_id=?",
            (value["id"],),
        ).fetchone()
        value.update(json.loads(option["public_config"]) if option else {})
        value["has_password"] = bool(option and option["password_cipher"])
        return value

    def playback_locations(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM playback_locations ORDER BY name COLLATE NOCASE,id"
            ).fetchall()
            return [self._playback_location_view(conn, row) for row in rows]

    def playback_location(self, location_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM playback_locations WHERE id=?", (location_id,)
            ).fetchone()
            return self._playback_location_view(conn, row) if row else None

    def save_playback_location(
        self,
        data: dict[str, Any],
        location_id: str | None = None,
        password_cipher: str | None = None,
    ) -> dict[str, Any]:
        public = {k: data.get(k) for k in ("host", "hostname", "port", "share", "username", "workgroup")}
        timestamp = now()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if location_id is None:
                location_id = str(uuid4())
                conn.execute(
                    "INSERT INTO playback_locations "
                    "(id,name,kind,target,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                    (location_id, data["name"], data["kind"], data["target"], timestamp, timestamp),
                )
            else:
                current = conn.execute(
                    "SELECT kind,target FROM playback_locations WHERE id=?", (location_id,)
                ).fetchone()
                if current is None:
                    raise KeyError(location_id)
                conn.execute(
                    "UPDATE playback_locations SET name=?,kind=?,target=?,updated_at=? WHERE id=?",
                    (data["name"], data["kind"], data["target"], timestamp, location_id),
                )
                # Descriptor-only updates from older clients must not erase mappings.
                if current["kind"] == data["kind"]:
                    previous = conn.execute(
                        "SELECT public_config FROM playback_location_options WHERE location_id=?",
                        (location_id,),
                    ).fetchone()
                    if previous:
                        old_public = json.loads(previous["public_config"])
                        fallback = old_public.get("fallback_state")
                        if fallback is not None:
                            public["fallback_state"] = fallback
                        if current["kind"] == "synology" and (
                            current["target"] != data["target"] or any(
                                old_public.get(k) != public.get(k)
                                for k in ("host", "username", "port")
                            )
                        ):
                            conn.execute(
                                "DELETE FROM playback_trusted_devices WHERE location_id=?",
                                (location_id,),
                            )
                if current["kind"] != data["kind"]:
                    conn.execute(
                        "DELETE FROM playback_trusted_devices WHERE location_id=?",
                        (location_id,),
                    )
                    conn.execute(
                        "DELETE FROM playback_cloud_credentials WHERE location_id=?",
                        (location_id,),
                    )
            conn.execute(
                "INSERT INTO playback_location_options(location_id,public_config,password_cipher) "
                "VALUES(?,?,?) ON CONFLICT(location_id) DO UPDATE SET "
                "public_config=excluded.public_config, "
                "password_cipher=COALESCE(excluded.password_cipher,"
                "playback_location_options.password_cipher)",
                (location_id, encode(public), password_cipher),
            )
            row = conn.execute(
                "SELECT * FROM playback_locations WHERE id=?", (location_id,)
            ).fetchone()
            return self._playback_location_view(conn, row)

    def playback_trusted_device(self, location_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT l.updated_at,l.kind,t.token_cipher,t.revision "
                "FROM playback_locations l LEFT JOIN playback_trusted_devices t "
                "ON l.id=t.location_id WHERE l.id=?", (location_id,),
            ).fetchone()
            if row is None or row["kind"] != "synology":
                raise KeyError(location_id)
            return dict(row)

    def replace_playback_trusted_device(
        self, location_id: str, expected_revision: str | None,
        expected_updated_at: str, token_cipher: str,
    ) -> str:
        # CAS protects a newer authorization and an edited NAS/account.
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT l.updated_at,l.kind,t.revision "
                "FROM playback_locations l LEFT JOIN playback_trusted_devices t "
                "ON l.id=t.location_id WHERE l.id=?", (location_id,),
            ).fetchone()
            if row is None or row["kind"] != "synology":
                raise KeyError(location_id)
            if row["revision"] != expected_revision or row["updated_at"] != expected_updated_at:
                raise RuntimeError("Trusted device changed.")
            revision = str(uuid4())
            conn.execute(
                "INSERT INTO playback_trusted_devices(location_id,token_cipher,revision) "
                "VALUES(?,?,?) ON CONFLICT(location_id) DO UPDATE SET "
                "token_cipher=excluded.token_cipher,revision=excluded.revision",
                (location_id, token_cipher, revision),
            )
            return revision

    def update_playback_fallback(self, location_id: str, expected_revision: int,
                                 config: dict[str, Any]) -> dict[str, Any]:
        """CAS for mapping configuration, independent of descriptor/credential edits."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT public_config FROM playback_location_options WHERE location_id=?",
                (location_id,),
            ).fetchone()
            if row is None:
                raise KeyError(location_id)
            public = json.loads(row["public_config"])
            previous = public.get("fallback_state")
            revision = previous["revision"] if previous else 0
            if revision != expected_revision:
                raise RuntimeError("Playback fallback configuration changed.")
            state = {"revision": revision + 1, "config": config}
            public["fallback_state"] = state
            conn.execute(
                "UPDATE playback_location_options SET public_config=? WHERE location_id=?",
                (encode(public), location_id),
            )
            return state

    def delete_playback_location(self, location_id: str) -> None:
        with self.connect() as conn:
            deleted = conn.execute("DELETE FROM playback_locations WHERE id=?", (location_id,))
            if deleted.rowcount == 0:
                raise KeyError(location_id)

    def set_playback_cloud_token(self, location_id: str, provider: str, encrypted: str):
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO playback_cloud_credentials(location_id,provider,token_cipher,updated_at) "
                "VALUES(?,?,?,?) ON CONFLICT(location_id) DO UPDATE SET "
                "provider=excluded.provider,token_cipher=excluded.token_cipher,"
                "updated_at=excluded.updated_at",
                (location_id, provider, encrypted, now()),
            )

    def playback_oauth_apps(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT provider,client_id,redirect_url,"
                    "(secret_cipher IS NOT NULL) AS has_secret,updated_at "
                    "FROM playback_oauth_apps ORDER BY provider"
                )
            ]

    def playback_oauth_app(self, provider: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM playback_oauth_apps WHERE provider=?", (provider,)
            ).fetchone()
            return dict(row) if row else None

    def set_playback_oauth_app(
        self,
        provider: str,
        client_id: str,
        redirect_url: str,
        secret_cipher: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO playback_oauth_apps"
                "(provider,client_id,secret_cipher,redirect_url,updated_at)"
                "VALUES(?,?,?,?,?) ON CONFLICT(provider) DO UPDATE SET "
                "client_id=excluded.client_id,redirect_url=excluded.redirect_url,"
                "secret_cipher=CASE WHEN playback_oauth_apps.client_id<>excluded.client_id "
                "THEN excluded.secret_cipher ELSE COALESCE(excluded.secret_cipher,"
                "playback_oauth_apps.secret_cipher) END,"
                "updated_at=excluded.updated_at",
                (provider, client_id, secret_cipher, redirect_url, now()),
            )

    def playback_cloud_credentials(self, location_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT provider,token_cipher FROM playback_cloud_credentials WHERE location_id=?",
                (location_id,),
            ).fetchone()
            return dict(row) if row else None

    def playback_cloud_status(self, location_id: str) -> bool:
        with self.connect() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM playback_cloud_credentials WHERE location_id=?",
                    (location_id,),
                ).fetchone()
                is not None
            )

    def delete_playback_cloud_token(self, location_id: str):
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM playback_cloud_credentials WHERE location_id=?", (location_id,)
            )

    def playback_tv_pairings(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id,kind,name,host,port,credential_cipher,updated_at "
                "FROM playback_tv_pairings ORDER BY name COLLATE NOCASE,id"
            ).fetchall()
            return [dict(row) for row in rows]

    def save_playback_tv_pairing(
        self, pairing_id: str, kind: str, name: str, host: str, port: int,
        credential_cipher: str,
    ) -> dict[str, Any]:
        updated_at = now()
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO playback_tv_pairings"
                "(id,kind,name,host,port,credential_cipher,updated_at) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET kind=excluded.kind,name=excluded.name,"
                "host=excluded.host,port=excluded.port,"
                "credential_cipher=excluded.credential_cipher,updated_at=excluded.updated_at",
                (pairing_id, kind, name, host, port, credential_cipher, updated_at),
            )
        return {
            "id": pairing_id, "kind": kind, "name": name, "host": host,
            "port": port, "updated_at": updated_at,
        }

    def delete_playback_tv_pairing(self, pairing_id: str) -> bool:
        with self.connect() as conn:
            return conn.execute(
                "DELETE FROM playback_tv_pairings WHERE id=?", (pairing_id,)
            ).rowcount == 1

    def device_tokens(self) -> list[dict[str, str]]:
        with self.connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT token_hash,name,role,created_at FROM device_tokens ORDER BY created_at DESC"
                )
            ]

    def register_device_token(self, token_hash: str, name: str, role: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO device_tokens(token_hash,name,role,created_at) VALUES(?,?,?,?)",
                (token_hash, name, role, now()),
            )

    def revoke_device_token(self, token_hash: str) -> bool:
        with self.connect() as conn:
            return bool(
                conn.execute("DELETE FROM device_tokens WHERE token_hash=?", (token_hash,)).rowcount
            )

    def sources(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT s.*,COUNT(r.id) AS item_count,"
                "(SELECT COUNT(*) FROM music_album_editions e WHERE e.source_id=s.id) AS music_count "
                "FROM sources s LEFT JOIN records r ON r.source_id=s.id GROUP BY s.id ORDER BY s.name"
            ).fetchall()
            return [self._source_view(r) for r in rows]

    @staticmethod
    def _source_view(row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        config = json.loads(value["config"])
        config["has_password"] = bool(config.pop("password", ""))
        config["has_remote_api_key"] = bool(config.pop("remote_api_key", ""))
        value["config"] = config
        value["enabled"] = bool(value["enabled"])
        return value

    def source(self, source_id: str, *, private: bool = False) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT s.*, (SELECT COUNT(*) FROM records r WHERE r.source_id=s.id) AS item_count,"
                " (SELECT COUNT(*) FROM music_album_editions e WHERE e.source_id=s.id) AS music_count"
                " FROM sources s WHERE id=?",
                (source_id,),
            ).fetchone()
            if row is None:
                return None
            if private:
                value = dict(row)
                value["config"] = json.loads(value["config"])
                value["enabled"] = bool(value["enabled"])
                return value
            return self._source_view(row)

    def save_source(self, data: dict[str, Any], source_id: str | None = None) -> dict[str, Any]:
        source_id = source_id or str(uuid4())
        config = dict(data.get("config", {}))
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT type,config FROM sources WHERE id=?", (source_id,)
            ).fetchone()
            if existing and existing["type"] != data["type"]:
                raise ValueError("The source type cannot be changed.")
            config.pop("write_username", None)
            config.pop("write_password", None)
            old_config = json.loads(existing["config"]) if existing else {}
            for secret in ("password", "remote_api_key"):
                if config.get(secret) is None:
                    config[secret] = old_config.get(secret, "")
            conn.execute(
                "INSERT INTO sources(id,name,type,enabled,config) VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,enabled=excluded.enabled,config=excluded.config",
                (
                    source_id,
                    data["name"],
                    data["type"],
                    bool(data.get("enabled", True)),
                    encode(config),
                ),
            )
        return self.source(source_id)

    def delete_source(self, source_id: str) -> None:
        with self.connect() as conn:
            # Lock the affected record set before reading it so concurrent
            # imports cannot add works between enumeration and deletion.
            conn.execute("BEGIN IMMEDIATE")
            affected = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT work_id FROM records WHERE source_id=?", (source_id,)
                )
            ]
            from .music import MusicCatalogue

            MusicCatalogue(self).remove_source(conn, source_id)
            conn.execute("DELETE FROM sources WHERE id=?", (source_id,))
            for work_id in affected:
                self._rebuild(conn, work_id)
            self._prune(conn)

    def find_barcode(self, barcode: str) -> dict[str, Any] | None:
        """Reuse scanned UPC/EAN codes imported from CLZ/MyMovies/Filmotech."""
        from .internal_catalog import barcode_variants

        variants = barcode_variants(barcode)
        slots = ",".join("?" for _ in variants)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT COALESCE(json_extract(r.payload,'$.metadata.physical_title'), w.title) AS title, "
                "w.poster AS poster, s.name AS source_name, r.source_id "
                "FROM records r JOIN works w ON w.id=r.work_id "
                "JOIN sources s ON s.id=r.source_id "
                "WHERE json_extract(r.payload,'$.metadata.barcode') IN (" + slots + ") "
                "OR json_extract(r.payload,'$.metadata.upc') IN (" + slots + ") "
                "OR json_extract(r.payload,'$.metadata.ean') IN (" + slots + ") "
                "LIMIT 5",
                variants * 3,
            ).fetchall()
        if not rows:
            return None
        items = [
            {"title": row["title"], "brand": row["source_name"], "category": "Catalog"}
            for row in rows
        ]
        return {
            "barcode": barcode, "found": True, "title": rows[0]["title"],
            "source": "catalog", "items": items,
            "image_url": next((
                url for url in json.loads(rows[0]["poster"] or "[]")
                if isinstance(url, str) and url.startswith("https://") and len(url) <= 2048
            ), None),
            "providers_checked": ["catalog"], "providers_unavailable": [],
            "status": "found",
        }

    def save_internal_media(self, data: dict[str, Any]) -> dict[str, Any]:
        """Upsert one internal edition atomically without replacing external snapshots.

        The UUID belongs to the edition, never the TMDB work. Retrying the same
        POST is a no-op; physical editions of one film share a catalogue work.
        """
        from .internal_catalog import (
            canonical_gtin,
            edition_gtin,
            physical_season_in_title,
            valid_barcode,
        )
        from .media_formats import merge_disc_formats

        barcode = data.get("barcode")
        if barcode and not valid_barcode(barcode):
            raise ValueError("Invalid barcode check digit.")
        external_key = data["id"].lower()
        kind = data.get("kind", "movie")
        title = data["title"].strip()
        physical_title = (data.get("physical_title") or title).strip()
        physical_season = data.get("physical_season")
        if kind == "tvshow":
            inferred, _ = physical_season_in_title(physical_title)
            if physical_season is None:
                physical_season = inferred
            if physical_season is None:
                physical_season, _ = physical_season_in_title(title)
            if physical_season is not None:
                # An edition title must not create a second TV-show identity.
                _, canonical = physical_season_in_title(title)
                if canonical:
                    title = canonical
        with self.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO sources(id,name,type,enabled,config) VALUES(?,?,?,?,?)",
                ("internal", "Internal catalog", "internal", 1, "{}"),
            )
            existing = conn.execute(
                "SELECT work_id FROM records WHERE source_id='internal' AND external_key=?",
                (external_key,),
            ).fetchone()
            if not existing and barcode and not data.get("allow_duplicate"):
                gtin = canonical_gtin(barcode)
                for row in conn.execute(
                    "SELECT work_id,external_key,payload FROM records WHERE source_id='internal'"
                ):
                    record = json.loads(row["payload"])
                    metadata = record.get("metadata") or {}
                    if edition_gtin(metadata) != gtin:
                        continue
                    # Do not silently identify different seasons/works as one.
                    ids = record.get("identifiers") or {}
                    if any(data.get(field) and ids.get(key) and
                           str(data[field]) != str(ids[key])
                           for field, key in (("tmdb_id", "tmdb"), ("imdb_id", "imdb"))):
                        continue
                    if record.get("kind") != kind:
                        continue
                    if physical_season is not None and metadata.get("physical_season") is not None and physical_season != metadata["physical_season"]:
                        continue
                    return {"id": row["work_id"], "item_id": row["external_key"]}
            if not existing:
                ids = {kind: value for kind, value in
                       (("tmdb", data.get("tmdb_id")), ("imdb", data.get("imdb_id")))
                       if value}
                path = data.get("poster_path")
                poster = (
                    [data["_poster_reference"]]
                    if data.get("_poster_reference")
                    else ["https://image.tmdb.org/t/p/w500" + path]
                    if path and data.get("tmdb_id") else []
                )
                backdrop = data.get("backdrop_path")
                fanart = (
                    ["https://image.tmdb.org/t/p/w1280" + backdrop]
                    if backdrop and data.get("tmdb_id") else []
                )
                record = Record(
                    external_key=external_key,
                    kind=kind,
                    title=title,
                    identifiers=ids,
                    original_title=data.get("original_title"),
                    year=data.get("year"),
                    plot=data.get("plot"),
                    rating=data.get("rating"),
                    genres=list(dict.fromkeys(data.get("genres") or [])),
                    formats=merge_disc_formats([], data.get("format", ""), data.get("technical_formats") or []),
                    date_added=now(),
                    poster=poster,
                    fanart=fanart,
                    metadata={
                        **self._physical_edition_fields(data.get("edition_details")),
                        "barcode": barcode, "internal": True,
                        **({"tmdb_popularity": data["popularity"]}
                           if self._tmdb_popularity(data.get("popularity")) is not None else {}),
                        **({"streaming_services": data["streaming_services"]}
                           if data.get("streaming_services") else {}),
                        **({"streaming_reference": True}
                           if data.get("streaming_reference") or data.get("streaming_services")
                           else {}),
                        **({"intentional_copy": True} if data.get("allow_duplicate") else {}),
                        **({
                            "physical_season": physical_season,
                            "physical_title": physical_title or title,
                            "physical_year": data.get("physical_year"),
                            "physical_episode_count": data.get("physical_episode_count") or 0,
                            "season_poster_path": data.get("season_poster_path"),
                        } if kind == "tvshow" and physical_season is not None else {}),
                    },
                )
                companion = data.get("companion_edition_id")
                if companion:
                    anchor = conn.execute(
                        "SELECT work_id,payload FROM records WHERE source_id='internal' AND external_key=?",
                        (companion.lower(),),
                    ).fetchone()
                    if not anchor:
                        raise ValueError("Companion edition not found for this barcode.")
                    previous = json.loads(anchor["payload"])
                    previous_barcode = (previous.get("metadata") or {}).get("barcode")
                    if (previous.get("kind") != kind or
                        (canonical_gtin(barcode) if barcode else None) !=
                        (canonical_gtin(previous_barcode) if previous_barcode else None)):
                        raise ValueError("Companion edition not found for this barcode.")
                    if any(ids.get(key) and (previous.get("identifiers") or {}).get(key) and
                           str(ids[key]) != str(previous["identifiers"][key]) for key in ("tmdb", "imdb")):
                        raise ValueError("Companion edition belongs to a different title.")
                    work_id = anchor["work_id"]
                else:
                    work_id, _ = self._match_work(
                        conn, record, source_type="internal",
                        preferred_id=data.get("work_id"),
                    )
                conn.execute(
                    "INSERT INTO records(id,work_id,source_id,external_key,payload) "
                    "VALUES(?,?,?,?,?)",
                    (str(uuid4()), work_id, "internal", external_key, encode(asdict(record))),
                )
                if data.get("_poster_reference"):
                    # An explicitly photographed/selected cover must take
                    # precedence over a TMDB poster, including after refresh.
                    enrichment = self._editor_payload(conn, work_id)
                    previous = enrichment.get("poster")
                    if isinstance(previous, str) and not previous.startswith("hmc-poster://"):
                        enrichment["poster_fallback"] = previous
                    enrichment["poster"] = data["_poster_reference"]
                    self._save_editor_payload(conn, work_id, enrichment)
                    conn.execute(
                        "UPDATE collections SET revision=revision+1 WHERE id IN "
                        "(SELECT collection_id FROM collection_items WHERE work_id=?)",
                        (work_id,),
                    )
                    conn.execute(
                        "UPDATE lists SET revision=revision+1 WHERE id IN "
                        "(SELECT list_id FROM list_items WHERE work_id=?)",
                        (work_id,),
                    )
                    conn.execute(
                        "INSERT INTO artwork_changes(work_id,updated_at) VALUES(?,?)",
                        (work_id, now()),
                    )
                self._rebuild(conn, work_id)
                self._reconcile_titles(conn)
            current = conn.execute(
                "SELECT work_id FROM records WHERE source_id='internal' AND external_key=?",
                (external_key,),
            ).fetchone()
            if not current:
                raise RuntimeError("Internal edition was not saved.")
            work_id = current["work_id"]
            if not existing:
                self._touch(conn, [work_id])
        return {"id": work_id, "item_id": external_key}

    @staticmethod
    def streaming_episode_work_id(parent_id: str, tmdb_id: int, season: int, number: int) -> str:
        """Stable reference identity shared by the NAS and local-first clients."""
        external_key = f"streaming-tv-{tmdb_id}-s{season}-e{number}"
        return str(uuid5(NAMESPACE_URL, f"hmc:{parent_id}:{external_key}"))

    def resolve_legacy_streaming_episode_id(self, media_id: str) -> str | None:
        """Accept queued personal edits created by older iOS catalogues.

        Resolve only the old deterministic reference hash, never a title or a
        guessed episode. A real catalogue episode at the same coordinate is
        already canonical; ambiguous matches are deliberately rejected.
        """
        if not re.fullmatch(r"streaming-episode-[0-9a-f]{32}", media_id):
            return None
        with self.connect() as conn:
            matches = []
            for row in conn.execute(
                "SELECT id,parent_id,season,episode FROM works "
                "WHERE kind='episode' AND parent_id IS NOT NULL "
                "AND season IS NOT NULL AND episode IS NOT NULL"
            ):
                identity = f"streaming-episode:{row['parent_id']}:{row['season']}:{row['episode']}"
                legacy = "streaming-episode-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
                if legacy == media_id:
                    matches.append(row["id"])
            return matches[0] if len(matches) == 1 else None

    def import_streaming_episodes(
        self, parent_id: str, tmdb_id: int, episodes: list[dict[str, Any]],
    ) -> dict[str, int]:
        """Create reference-only TV episodes for watch tracking.

        Never create fake playback files and never replace existing Kodi or
        collection episodes with the same season/episode coordinates.
        """
        if not 0 < tmdb_id < 1_000_000_000 or len(episodes) > 1500:
            raise ValueError("Invalid TMDB series or episode count")
        imported = updated = 0
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            parent = conn.execute(
                "SELECT kind FROM works WHERE id=?", (parent_id,)
            ).fetchone()
            if not parent or parent["kind"] != "tvshow":
                raise ValueError("Unknown TV series")
            ids = {
                row["value"] for row in conn.execute(
                    "SELECT value FROM identifiers WHERE work_id=? AND namespace='tmdb'",
                    (parent_id,),
                )
            }
            if ids and str(tmdb_id) not in ids:
                raise ValueError("TMDB series ID differs from catalogue work")
            conn.execute(
                "INSERT OR IGNORE INTO sources(id,name,type,enabled,config) VALUES(?,?,?,?,?)",
                ("internal", "Internal catalog", "internal", 1, "{}"),
            )
            occupied = {
                (row["season"], row["episode"])
                for row in conn.execute(
                    "SELECT season,episode FROM works WHERE parent_id=? AND kind='episode'",
                    (parent_id,),
                )
            }
            for entry in episodes:
                season, number = entry.get("season"), entry.get("episode")
                if (not isinstance(season, int) or isinstance(season, bool)
                        or not isinstance(number, int) or isinstance(number, bool)
                        or not 0 <= season <= 10000 or not 1 <= number <= 10000):
                    continue
                external_key = f"streaming-tv-{tmdb_id}-s{season}-e{number}"
                existing = conn.execute(
                    "SELECT id,work_id,payload FROM records "
                    "WHERE source_id='internal' AND external_key=?",
                    (external_key,),
                ).fetchone()
                if existing:
                    # TMDB titles and synopses are often published after the
                    # first import: refresh this reference-only record.
                    if self._refresh_streaming_episode_record(conn, existing, entry):
                        updated += 1
                    continue
                if (season, number) in occupied:
                    continue
                title = str(entry.get("title") or f"Episode {number}")[:300]
                work_id = self.streaming_episode_work_id(parent_id, tmdb_id, season, number)
                conn.execute("INSERT OR IGNORE INTO works(id,kind) VALUES(?, 'episode')", (work_id,))
                released = str(entry.get("air_date") or "")
                year = int(released[:4]) if re.fullmatch(r"[0-9]{4}", released[:4]) else None
                poster_path = entry.get("still_path")
                poster = (["https://image.tmdb.org/t/p/w500" + poster_path]
                          if isinstance(poster_path, str) and re.fullmatch(
                              r"/[A-Za-z0-9_.-]{1,150}", poster_path) else [])
                record = Record(
                    external_key=external_key, kind="episode", title=title,
                    identifiers={"tmdb": str(entry["tmdb_id"])}
                    if isinstance(entry.get("tmdb_id"), int) else {},
                    year=year, plot=str(entry.get("overview") or "")[:5000],
                    date_added=now(), poster=poster,
                    metadata={"streaming_reference": True, "streaming_parent_tmdb": tmdb_id},
                )
                payload = asdict(record)
                payload.update(parent_id=parent_id, season=season, episode=number)
                conn.execute(
                    "INSERT INTO records(id,work_id,source_id,external_key,payload) "
                    "VALUES(?,?,?,?,?)",
                    (str(uuid4()), work_id, "internal", external_key, encode(payload)),
                )
                self._rebuild(conn, work_id)
                self._touch(conn, [work_id], propagate=False)
                occupied.add((season, number))
                imported += 1
        return {"added": imported, "updated": updated, "total": len(episodes)}

    # TMDB names untranslated episodes "Episode N" / "Épisode N" (or nothing).
    _PLACEHOLDER_EPISODE_TITLE = re.compile(r"^[ÉEée]pisode\s*\d+$", re.IGNORECASE)

    def _refresh_streaming_episode_record(
        self, conn: sqlite3.Connection, existing: sqlite3.Row, entry: dict[str, Any],
    ) -> bool:
        """Update the title/plot of a Streaming reference episode.

        Only real titles replace the stored one: a placeholder never
        overwrites a known title. Watch state lives on the work and is kept.
        """
        payload = json.loads(existing["payload"])
        changed = False
        title = str(entry.get("title") or "").strip()[:300]
        stored = str(payload.get("title") or "")
        # A temporary English fallback (no French title on TMDB yet) only
        # replaces a placeholder, never a known localized title.
        fallback_allowed = (entry.get("title_language") != "en"
                            or self._PLACEHOLDER_EPISODE_TITLE.match(stored) is not None)
        if (title and not self._PLACEHOLDER_EPISODE_TITLE.match(title)
                and fallback_allowed and title != stored):
            payload["title"] = title
            changed = True
        plot = str(entry.get("overview") or "").strip()[:5000]
        if plot and plot != payload.get("plot"):
            payload["plot"] = plot
            changed = True
        if not changed:
            return False
        conn.execute(
            "UPDATE records SET payload=? WHERE id=?", (encode(payload), existing["id"]),
        )
        self._rebuild(conn, existing["work_id"])
        self._touch(conn, [existing["work_id"]], propagate=False)
        return True

    @staticmethod
    def _editor_payload(conn: sqlite3.Connection, work_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT payload FROM enrichment WHERE work_id=?", (work_id,)).fetchone()
        return json.loads(row["payload"]) if row else {}

    @staticmethod
    def _save_editor_payload(conn: sqlite3.Connection, work_id: str, payload: dict) -> None:
        conn.execute(
            "INSERT INTO enrichment(work_id,payload,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(work_id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at",
            (work_id, encode(payload), now()),
        )

    def update_media_metadata(self, work_id: str, changes: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT kind FROM works WHERE id=?", (work_id,)).fetchone()
            if not row:
                raise KeyError(work_id)
            if row["kind"] not in ("movie", "tvshow"):
                raise ValueError("Only movies and series can be edited.")
            payload = self._editor_payload(conn, work_id)
            overrides = dict(payload.get("metadata_overrides") or {})
            for key in ("original_title", "year", "runtime_minutes", "plot", "genres", "country", "studios", "notes"):
                if key not in changes:
                    continue
                value = changes[key]
                if isinstance(value, list):
                    if any(len(v.strip()) > 300 for v in value):
                        raise ValueError("Metadata value exceeds 300 characters.")
                    value = list(dict.fromkeys(v.strip() for v in value if v.strip()))
                elif isinstance(value, str):
                    value = value.strip()
                overrides[key] = value
            date_modified = None
            for key in ("date_added", "date_modified"):
                if changes.get(key) is None:
                    continue
                try:
                    parsed = datetime.fromisoformat(str(changes[key]).replace("Z", "+00:00"))
                except ValueError as exc:
                    raise ValueError("Invalid date.") from exc
                value = (parsed.astimezone(UTC) if parsed.tzinfo else parsed).isoformat(timespec="seconds")
                if key == "date_added":
                    overrides["date_added"] = value
                else:
                    date_modified = value
            payload["metadata_overrides"] = overrides
            if "custom_title" in changes:
                payload["custom_title"] = (changes["custom_title"] or "").strip() or None
            if changes.get("remove_poster"):
                # Imported JPEGs may be stored both as a work override and on
                # internal edition records. Remove both so a rebuild cannot
                # silently resurrect the discarded cover.
                if str(payload.get("poster") or "").startswith("hmc-poster://"):
                    payload.pop("poster", None)
                    fallback = payload.pop("poster_fallback", None)
                    if isinstance(fallback, str) and not fallback.startswith("hmc-poster://"):
                        payload["poster"] = fallback
                for record in conn.execute(
                    "SELECT id,payload FROM records WHERE work_id=?", (work_id,)
                ).fetchall():
                    record_payload = json.loads(record["payload"])
                    posters = record_payload.get("poster") or []
                    remaining = [p for p in posters if not str(p).startswith("hmc-poster://")]
                    if remaining != posters:
                        record_payload["poster"] = remaining
                        conn.execute("UPDATE records SET payload=? WHERE id=?",
                                     (encode(record_payload), record["id"]))
            elif changes.get("poster"):
                previous = payload.get("poster")
                if isinstance(previous, str) and not previous.startswith("hmc-poster://"):
                    payload["poster_fallback"] = previous
                payload["poster"] = changes["poster"]
            if changes.get("poster") or changes.get("remove_poster"):
                conn.execute(
                    "UPDATE collections SET revision=revision+1 WHERE id IN "
                    "(SELECT collection_id FROM collection_items WHERE work_id=?)", (work_id,)
                )
                conn.execute(
                    "UPDATE lists SET revision=revision+1 WHERE id IN "
                    "(SELECT list_id FROM list_items WHERE work_id=?)", (work_id,)
                )
                conn.execute("INSERT INTO artwork_changes(work_id,updated_at) VALUES(?,?)",
                             (work_id, now()))
            self._save_editor_payload(conn, work_id, payload)
            self._rebuild(conn, work_id)
            if date_modified:
                # An explicit date replaces the stamp, unlike _touch which
                # never moves it backwards.
                conn.execute("UPDATE works SET date_modified=? WHERE id=?", (date_modified, work_id))

    def set_edition_hdr(self, work_id: str, edition_id: str, formats: list[str] | None) -> None:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM records WHERE id=? AND work_id=?",
                                (edition_id, work_id)).fetchone():
                raise KeyError(edition_id)
            payload = self._editor_payload(conn, work_id)
            overrides = dict(payload.get("edition_hdr_overrides") or {})
            if formats is None:
                overrides.pop(edition_id, None)
            else:
                overrides[edition_id] = list(dict.fromkeys(formats))
            payload["edition_hdr_overrides"] = overrides
            self._save_editor_payload(conn, work_id, payload)
            self._rebuild(conn, work_id)

    def set_edition_technical_formats(
        self, work_id: str, edition_id: str, changes: dict[str, list[str] | None]
    ) -> None:
        """Override an edition's video and/or audio group.

        Each key is optional: absent leaves the group unchanged, None restores
        the detected formats and a list replaces the group.
        """
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM records WHERE id=? AND work_id=?",
                                (edition_id, work_id)).fetchone():
                raise KeyError(edition_id)
            payload = self._editor_payload(conn, work_id)
            overrides = dict(payload.get("edition_format_overrides") or {})
            edition = dict(overrides.get(edition_id) or {})
            for key, field in (("video_formats", "video_override"), ("audio_formats", "audio_override")):
                if key not in changes:
                    continue
                if changes[key] is None:
                    edition.pop(field, None)
                else:
                    edition[field] = list(dict.fromkeys(changes[key]))
            if edition:
                overrides[edition_id] = edition
            else:
                overrides.pop(edition_id, None)
            payload["edition_format_overrides"] = overrides
            self._save_editor_payload(conn, work_id, payload)
            self._rebuild(conn, work_id)

    @staticmethod
    def _edition_formats(
        formats: list[str], override: list[str] | None, technical: dict | None = None
    ) -> list[str]:
        """Rebuild visible formats from source formats and manual overrides.

        Mirrors EditionTechnicalFormats.formats on iOS.
        """
        technical = technical or {}
        if override is None and not technical:
            return formats
        def is_hdr(value: str) -> bool:
            normalized = re.sub(r"[\s_-]", "", value.casefold())
            return normalized in {"hdr", "hdr10", "hdr10+", "hdr10plus", "dolbyvision", "dv", "dovi", "hlg"}
        def is_video(value: str) -> bool:
            name = value.strip().casefold()
            return (name in {"4k", "8k", "uhd", "full hd", "fhd", "hd", "sd", "3d"}
                    or re.fullmatch(r"[0-9]{3,4}[pi]", name) is not None)
        def is_audio(value: str) -> bool:
            return value.strip().casefold() in AUDIO_FORMAT_LABELS
        result = list(formats)
        if override is not None:
            result = [v for v in result if not is_hdr(v)] + override
        if (video := technical.get("video_override")) is not None:
            result = [v for v in result if not is_video(v)] + video
        if (audio := technical.get("audio_override")) is not None:
            result = [v for v in result if not is_audio(v)] + audio
        return list(dict.fromkeys(result))

    def convert_source_to_internal(self, source_id: str, remove_source: bool = False) -> dict:
        """Copy complete imported disc records onto their existing canonical work IDs."""
        from .internal_catalog import edition_gtin
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            source = conn.execute("SELECT type FROM sources WHERE id=?", (source_id,)).fetchone()
            if source is None:
                raise KeyError(source_id)
            if source["type"] not in DEVICE_COLLECTION_TYPES:
                raise ValueError("Only imported movie collection sources can be converted.")
            rows = conn.execute(
                "SELECT id,work_id,external_key,payload FROM records WHERE source_id=?", (source_id,)
            ).fetchall()
            if not rows:
                raise ValueError("The source contains no editions.")
            if any(json.loads(row["payload"]).get("kind") not in ("movie", "tvshow") for row in rows):
                raise ValueError("The source contains unsupported records. Nothing was changed.")
            conn.execute(
                "INSERT OR IGNORE INTO sources(id,name,type,enabled,config) VALUES(?,?,?,?,?)",
                ("internal", "Internal catalog", "internal", 1, "{}"),
            )
            affected = set()
            copied = 0
            for row in rows:
                key = str(uuid5(NAMESPACE_URL, "hmc:convert:" + source_id + ":" + row["external_key"]))
                existing = conn.execute(
                    "SELECT work_id FROM records WHERE source_id='internal' AND external_key=?", (key,)
                ).fetchone()
                if existing:
                    if existing["work_id"] != row["work_id"]:
                        raise ValueError("A converted edition belongs to a different work.")
                    continue
                value = json.loads(row["payload"])
                value["external_key"] = key
                metadata = value.get("metadata") or {}
                metadata.update(internal=True, converted_source_id=source_id,
                                converted_external_key=row["external_key"])
                value["metadata"] = metadata
                value["formats"] = [
                    "4K Ultra HD Blu-ray" if canonical_source_format(f, source["type"]) == "Blu-ray 4K"
                    else canonical_source_format(f, source["type"]) for f in value.get("formats", [])
                ]
                gtin = edition_gtin(metadata)
                equivalent = None
                if gtin:
                    for candidate in conn.execute(
                        "SELECT id,payload FROM records WHERE source_id='internal' AND work_id=?",
                        (row["work_id"],)
                    ):
                        previous = json.loads(candidate["payload"])
                        known = previous.get("metadata") or {}
                        season, other = metadata.get("physical_season"), known.get("physical_season")
                        if edition_gtin(known) == gtin and (season is None or other is None or season == other):
                            equivalent = (candidate["id"], previous)
                            break
                if equivalent:
                    existing_id, previous = equivalent
                    known = previous.get("metadata") or {}
                    for field, field_value in metadata.items():
                        if known.get(field) is None:
                            known[field] = field_value
                    previous["metadata"] = known
                    if not previous.get("formats"):
                        previous["formats"] = value.get("formats", [])
                    conn.execute("UPDATE records SET payload=? WHERE id=?", (encode(previous), existing_id))
                    editor = self._editor_payload(conn, row["work_id"])
                    for field in ("edition_hdr_overrides", "edition_format_overrides"):
                        copied_overrides = editor.get(field) or {}
                        if row["id"] in copied_overrides and existing_id not in copied_overrides:
                            copied_overrides[existing_id] = copied_overrides[row["id"]]
                            editor[field] = copied_overrides
                    self._save_editor_payload(conn, row["work_id"], editor)
                    affected.add(row["work_id"])
                    continue
                new_id = str(uuid4())
                conn.execute("INSERT INTO records(id,work_id,source_id,external_key,payload) VALUES(?,?,?,?,?)",
                             (new_id, row["work_id"], "internal", key, encode(value)))
                editor = self._editor_payload(conn, row["work_id"])
                for field in ("edition_hdr_overrides", "edition_format_overrides"):
                    copied_overrides = editor.get(field) or {}
                    if row["id"] in copied_overrides:
                        copied_overrides[new_id] = copied_overrides[row["id"]]
                        editor[field] = copied_overrides
                self._save_editor_payload(conn, row["work_id"], editor)
                affected.add(row["work_id"])
                copied += 1
            if remove_source:
                affected.update(row["work_id"] for row in rows)
                conn.execute("DELETE FROM sources WHERE id=?", (source_id,))
            for work_id in affected:
                self._rebuild(conn, work_id)
            return {"copied": copied, "total": len(rows), "removed_source": remove_source}

    def set_custom_title(self, work_id: str, title: str | None) -> None:
        """A display override does not replace source titles or provider identifiers."""
        title = title.strip() if title else None
        if title and len(title) > 300:
            raise ValueError("Title exceeds 300 characters.")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT kind FROM works WHERE id=?", (work_id,)).fetchone()
            if row is None:
                raise KeyError(work_id)
            if row["kind"] not in ("movie", "tvshow"):
                raise ValueError("Only movies and series support custom titles.")
            previous = conn.execute("SELECT payload FROM enrichment WHERE work_id=?",
                                    (work_id,)).fetchone()
            payload = json.loads(previous["payload"]) if previous else {}
            # Keep an explicit cleared value through reconciliation.
            payload["custom_title"] = title or None
            conn.execute(
                "INSERT INTO enrichment(work_id,payload,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(work_id) DO UPDATE SET payload=excluded.payload,"
                "updated_at=excluded.updated_at",
                (work_id, encode(payload), now()),
            )
            self._rebuild(conn, work_id)

    @staticmethod
    def _physical_edition_fields(details: dict | None) -> dict:
        """Validate bounded track facts before storing in the edition record."""
        if not details:
            return {}
        allowed = {"audio_streams": {"language", "codec", "channels", "name"},
                   "video_streams": {"resolution", "aspect", "codec", "hdr_type", "name"}}
        result = {}
        for key, keys in allowed.items():
            rows = details.get(key) or []
            if not isinstance(rows, list):
                continue
            clean = []
            for row in rows[:128]:
                if not isinstance(row, dict):
                    continue
                item = {field: val.strip()[:160] for field, val in row.items()
                        if field in keys and isinstance(val, str) and val.strip()}
                if item and item not in clean:
                    clean.append(item)
            if clean:
                result[key] = clean
        layouts = details.get("audio_layouts") or []
        if isinstance(layouts, list):
            result["audio_layouts"] = list(dict.fromkeys(
                value.strip()[:32] for value in layouts[:32]
                if isinstance(value, str) and value.strip()
            ))
            if not result["audio_layouts"]:
                result.pop("audio_layouts")
        subtitles = details.get("subtitles") or []
        if isinstance(subtitles, list):
            result["subtitles"] = list(dict.fromkeys(x.strip()[:100] for x in subtitles[:128]
                                                      if isinstance(x, str) and x.strip()))
            if not result["subtitles"]:
                result.pop("subtitles")
        for key in ("region", "disc_count", "disc_release_date", "disc_metadata_source"):
            value = details.get(key)
            if isinstance(value, str) and value.strip():
                result[key] = value.strip()[:300]
        return result

    def update_internal_edition(
        self, external_key: str, disc_format: str, barcode: str | None,
        manual: dict[str, Any] | None = None,
        technical: list[str] | None = None, fill_missing_only: bool = False,
        edition_details: dict | None = None, replace_scanned_metadata: bool = False,
    ) -> dict[str, Any]:
        """Edit the existing record, retaining its work and edition identities."""
        if replace_scanned_metadata and fill_missing_only:
            raise ValueError("Cannot replace and fill missing metadata at the same time.")
        from .internal_catalog import canonical_gtin, edition_gtin, valid_barcode

        if barcode and not valid_barcode(barcode):
            raise ValueError("Invalid barcode check digit.")
        if disc_format not in ("", "DVD", "Blu-ray", "Blu-ray 3D", "4K Ultra HD Blu-ray"):
            raise ValueError("Unsupported disc format.")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id,work_id,payload FROM records WHERE source_id='internal' AND external_key=?",
                (external_key.lower(),),
            ).fetchone()
            if row is None:
                raise KeyError(external_key)
            if manual is not None:
                title = manual["title"].strip()
                if not title:
                    raise ValueError("Enter a title.")
                records = conn.execute(
                    "SELECT id,source_id,payload FROM records WHERE work_id=?",
                    (row["work_id"],),
                ).fetchall()
                if any(r["source_id"] != "internal" or
                       json.loads(r["payload"]).get("identifiers") for r in records):
                    raise ValueError("Only an unlinked internal work can have manual metadata.")
                if conn.execute(
                    "SELECT 1 FROM identifiers WHERE work_id=? LIMIT 1", (row["work_id"],)
                ).fetchone():
                    raise ValueError("Provider-linked metadata cannot be edited manually.")
                for record in records:
                    value = json.loads(record["payload"])
                    value.update(title=title, original_title=manual.get("original_title"),
                                 year=manual.get("year"), plot=manual.get("plot"))
                    if manual.get("_poster_reference"):
                        value["poster"] = [manual["_poster_reference"]]
                    if record["id"] == row["id"]:
                        payload = value
                    else:
                        conn.execute("UPDATE records SET payload=? WHERE id=?",
                                     (encode(value), record["id"]))
                if manual.get("_poster_reference"):
                    # Replace a previous repaired poster too; the user's image wins.
                    previous = conn.execute("SELECT payload FROM enrichment WHERE work_id=?",
                                            (row["work_id"],)).fetchone()
                    enriched = json.loads(previous["payload"]) if previous else {}
                    enriched["poster"] = manual["_poster_reference"]
                    conn.execute(
                        "INSERT INTO enrichment(work_id,payload,updated_at) VALUES(?,?,?) "
                        "ON CONFLICT(work_id) DO UPDATE SET payload=excluded.payload,"
                        "updated_at=excluded.updated_at",
                        (row["work_id"], encode(enriched), now()),
                    )
                    conn.execute(
                        "UPDATE collections SET revision=revision+1 WHERE is_manual=1 AND id IN "
                        "(SELECT collection_id FROM collection_items WHERE work_id=?)",
                        (row["work_id"],),
                    )
                    conn.execute(
                        "UPDATE lists SET revision=revision+1 WHERE id IN "
                        "(SELECT list_id FROM list_items WHERE work_id=?)", (row["work_id"],),
                    )
                    conn.execute("INSERT INTO artwork_changes(work_id,updated_at) VALUES(?,?)",
                                 (row["work_id"], now()))
            else:
                payload = json.loads(row["payload"])
            from .media_formats import DISC_TECHNICAL_GROUPS, merge_disc_formats
            editor = self._editor_payload(conn, row["work_id"])
            overrides = editor.get("edition_hdr_overrides") or {}
            previous_formats = payload.get("formats", [])
            if replace_scanned_metadata:
                groups = [{label.casefold() for label in group} for group in DISC_TECHNICAL_GROUPS]
                previous_formats = [
                    value for value in previous_formats
                    if (row["id"] in overrides and value.casefold() in groups[1])
                    or not any(value.casefold() in group for group in groups)
                ]
            payload["formats"] = merge_disc_formats(
                previous_formats, disc_format, technical or [],
                fill_missing_only=fill_missing_only, hdr_override=row["id"] in overrides,
            )
            metadata = payload.get("metadata") or {}
            if not fill_missing_only and not replace_scanned_metadata:
                metadata["barcode"] = barcode or None
            elif not barcode or edition_gtin(metadata) != canonical_gtin(barcode):
                # GTIN-12 / EAN-13 / zero-padded GTIN-14 identify the same
                # disc. Reject genuine barcode changes, not representation aliases.
                raise ValueError("Edition barcode changed; refresh again.")
            if replace_scanned_metadata:
                for key in ("audio_streams", "video_streams", "subtitles", "disc_count", "disc_metadata_source"):
                    metadata.pop(key, None)
            for key, value in self._physical_edition_fields(edition_details).items():
                if fill_missing_only and key == "audio_streams":
                    raw = metadata.get(key) or []
                    if not isinstance(raw, list):
                        continue
                    existing = list(raw)
                    # Retain the original dictionaries and their unknown fields.
                    # Do not merge ordinary and accessibility tracks.
                    def same_text(a, b):
                        return str(a or "").casefold() == str(b or "").casefold()
                    for track in value:
                        if len(existing) >= 128:
                            break
                        if not any(isinstance(old, dict)
                                   and same_text(old.get("name"), track.get("name"))
                                   and all(same_text(old.get(k), v) for k, v in track.items())
                                   for old in existing):
                            existing.append(track)
                    if existing:
                        metadata[key] = existing
                elif fill_missing_only and key == "subtitles":
                    current = metadata.get(key) or []
                    if not isinstance(current, list):
                        continue
                    existing = list(current)
                    known = {x.casefold() for x in existing if isinstance(x, str)}
                    for subtitle in value:
                        if len(existing) >= 128:
                            break
                        if subtitle.casefold() not in known:
                            existing.append(subtitle)
                            known.add(subtitle.casefold())
                    if existing:
                        metadata[key] = existing
                elif not metadata.get(key):
                    metadata[key] = value
            payload["metadata"] = metadata
            conn.execute("UPDATE records SET payload=? WHERE id=?",
                         (encode(payload), row["id"]))
            self._rebuild(conn, row["work_id"])
            return {"id": row["work_id"], "item_id": external_key.lower()}

    def set_streaming_edition_services(self, external_key: str, services: list[str]) -> bool:
        """Replace the providers of a heart-created Streaming edition.

        Only editions carrying the streaming_reference marker are touched;
        physical, Kodi and CLZ editions keep their metadata.
        """
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT id,work_id,payload FROM records WHERE source_id='internal' AND external_key=?",
                (external_key.lower(),),
            ).fetchone()
            if row is None:
                return False
            payload = json.loads(row["payload"])
            metadata = dict(payload.get("metadata") or {})
            if not metadata.get("streaming_reference") or \
                    metadata.get("streaming_services") == services:
                return False
            metadata["streaming_services"] = services
            payload["metadata"] = metadata
            conn.execute("UPDATE records SET payload=? WHERE id=?",
                         (encode(payload), row["id"]))
            self._rebuild(conn, row["work_id"])
            return True

    def delete_internal_media(self, external_key: str) -> None:
        """Remove one internal edition, preserving external editions.

        A Streaming reference removed via heart or context menu explicitly
        leaves *all* lists and editable collections as well, even if the work
        also has a physical/Kodi edition. Keep other editions intact.
        """
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id,work_id,payload FROM records "
                "WHERE source_id='internal' AND external_key=?",
                (external_key.lower(),),
            ).fetchone()
            if row is None:
                raise KeyError(external_key)
            payload = json.loads(row["payload"])
            if (payload.get("metadata") or {}).get("streaming_reference") is True:
                work_id = row["work_id"]
                conn.execute(
                    "UPDATE lists SET revision=revision+1 WHERE id IN "
                    "(SELECT list_id FROM list_items WHERE work_id=?)", (work_id,),
                )
                conn.execute(
                    "UPDATE collections SET revision=revision+1 WHERE id IN "
                    "(SELECT collection_id FROM collection_items WHERE work_id=?)",
                    (work_id,),
                )
                conn.execute("DELETE FROM list_items WHERE work_id=?", (work_id,))
                conn.execute("DELETE FROM collection_items WHERE work_id=?", (work_id,))
            conn.execute("DELETE FROM records WHERE id=?", (row["id"],))
            self._rebuild(conn, row["work_id"])
            self._prune(conn)

    def has_multiple_kodi_movie_versions(self, source_id: str) -> bool:
        """Protect SQL-imported movie editions not enumerable by standard JSON-RPC."""
        with self.connect() as conn:
            keys = [
                row[0]
                for row in conn.execute(
                    "SELECT external_key FROM records WHERE source_id=? "
                    "AND external_key LIKE 'movie:%:%'",
                    (source_id,),
                )
            ]
        movies = set()
        for key in keys:
            movie_id = key.split(":")[1]
            if movie_id in movies:
                return True
            movies.add(movie_id)
        return False

    def apply_device_collection(self, source_id: str, name: str, source_type: str,
                                enabled: bool, records: list[Record] | None) -> dict[str, Any]:
        if source_type not in DEVICE_COLLECTION_TYPES or records == []:
            raise ValueError("Unsupported or empty device collection.")
        if records is None:
            # Configuration-only updates must not erase an existing source or its credentials.
            with self.connect() as conn:
                previous = conn.execute("SELECT type FROM sources WHERE id=?", (source_id,)).fetchone()
                if previous and previous["type"] != source_type:
                    raise ValueError("The source type cannot be changed.")
                conn.execute(
                    "INSERT INTO sources(id,name,type,enabled,config) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET name=excluded.name,enabled=excluded.enabled",
                    (source_id, name, source_type, enabled, "{}"),
                )
            return {"configured": True}
        return self.apply_snapshot(source_id, records, device_source=(name, source_type, enabled))

    def apply_snapshot(self, source_id: str, records: list[Record], *,
                       device_source: tuple[str, str, bool] | None = None,
                       kodi_database: str | None = None) -> dict[str, Any]:
        """Atomic replacement per source; stable edition IDs across subsequent imports."""
        with self.connect() as conn:
            if device_source is not None:
                name, source_type, enabled = device_source
                previous = conn.execute("SELECT type FROM sources WHERE id=?", (source_id,)).fetchone()
                if previous and previous["type"] != source_type:
                    raise ValueError("The source type cannot be changed.")
                conn.execute(
                    "INSERT INTO sources(id,name,type,enabled,config) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET name=excluded.name,enabled=excluded.enabled",
                    (source_id, name, source_type, enabled, "{}"),
                )
            source = conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
            if not source:
                raise ValueError("Source no longer exists.")
            old = {
                r["external_key"]: r
                for r in conn.execute("SELECT * FROM records WHERE source_id=?", (source_id,))
            }
            # Kodi numeric IDs and absence are authoritative only within one
            # database. When instances of the same source expose different
            # MyVideos schemas, the newest schema wins: its snapshot replaces
            # the inventory, while snapshots from an older schema are ignored
            # so they can never prune or rebind the newer inventory.
            if source["type"] == "kodi":
                def schema_version(name: str) -> int:
                    match = re.fullmatch(r"myvideos(\d+)", name)
                    return int(match.group(1)) if match else -1

                schema_key = "kodi_source_database:" + source_id
                saved = conn.execute("SELECT value FROM catalogue_meta WHERE key=?", (schema_key,)).fetchone()
                previous_schemas = {
                    str(db).lower() for row in old.values()
                    if (db := (json.loads(row["payload"]).get("metadata") or {}).get("database"))
                }
                if saved:
                    previous_schemas.add(saved[0].lower())
                incoming_schemas = {
                    str(db).lower() for record in records
                    if (db := record.metadata.get("database"))
                }
                if kodi_database:
                    incoming_schemas = {kodi_database.lower()}
                if incoming_schemas:
                    incoming = max(incoming_schemas, key=lambda db: (schema_version(db), db))
                    if len(incoming_schemas) > 1:
                        # A mixed snapshot keeps only the newest schema's records.
                        records = [
                            record for record in records
                            if str(record.metadata.get("database") or incoming).lower() == incoming
                        ]
                    newest_previous = max(
                        (schema_version(db) for db in previous_schemas), default=-1
                    )
                    if schema_version(incoming) < newest_previous:
                        return {
                            "imported": 0,
                            "ignored_older_database": incoming,
                            "source_records_before": len(old),
                            "source_records_after": len(old),
                        }
                    conn.execute(
                        "INSERT OR REPLACE INTO catalogue_meta(key,value) VALUES(?,?)",
                        (schema_key, incoming),
                    )
            # Compare image references only for works that existed before this
            # import. A first import must not flood the artwork-change feed with
            # thousands of already-new posters.
            previous_artwork = {
                row["id"]: (row["poster"], row["fanart"])
                for row in conn.execute("SELECT id,poster,fanart FROM works")
            }
            existing_works = previous_artwork.keys()
            source_counts_before = {}
            for row in old.values():
                key = row["work_id"]
                source_counts_before[key] = source_counts_before.get(key, 0) + 1
            source_counts_after = {}
            personal_candidates = set()
            previous_personal = {
                row["id"]: self._personal_modification_state(row)
                for row in conn.execute("SELECT id,user_rating,watch_status,play_count FROM works")
            }
            # Only changed/removed works need their metadata and FTS rebuilt.
            # A no-op snapshot must not rewrite thousands of SQLite rows.
            affected = set()
            seen = set()
            resolved = {}
            inserted = updated = unchanged = conflicts = reassigned = 0
            # Parents first ensures episode links are available in the same import.
            for record in sorted(records, key=lambda r: r.kind == "episode"):
                if record.external_key in seen:
                    raise ValueError("The source snapshot contains duplicate identifiers.")
                seen.add(record.external_key)
                payload = asdict(record)
                if kodi_database and source["type"] == "kodi":
                    payload["metadata"]["database"] = kodi_database
                parent_id = resolved.get(record.parent_key) if record.parent_key else None
                if record.parent_key and not parent_id:
                    parent = conn.execute(
                        "SELECT work_id FROM records WHERE source_id=? AND external_key=?",
                        (source_id, record.parent_key),
                    ).fetchone()
                    parent_id = parent[0] if parent else None
                existing = old.get(record.external_key)
                if existing:
                    work_id, record_id = existing["work_id"], existing["id"]
                    # Identifiers can change after a rescrape: never overwrite metadata
                    # on a previously linked CLZ work if the Kodi IDs were recycled.
                    previous = json.loads(existing["payload"])
                    changed_identity = previous["kind"] != record.kind or any(
                        k in record.identifiers and v != record.identifiers[k]
                        for k, v in previous.get("identifiers", {}).items()
                    )
                    if source["type"] == "kodi" and not changed_identity:
                        # Without a shared provider identity, a recycled Kodi
                        # number with a different file/title is not proof of
                        # continuity. Prefer a new/matched work over a false merge.
                        old_ids = previous.get("identifiers") or {}
                        shared = any(old_ids.get(k) == v for k, v in record.identifiers.items()
                                     if k in {"tmdb", "imdb"})
                        old_file = (previous.get("metadata") or {}).get("file")
                        new_file = record.metadata.get("file")
                        if record.kind == "episode" and parent_id and previous.get("parent_id"):
                            # Episode numbers belong to a canonical series, not
                            # to a MyVideos numeric row.
                            same_episode = (
                                previous["parent_id"] == parent_id
                                and previous.get("season") == record.season
                                and previous.get("episode") == record.episode
                            )
                            changed_identity = not same_episode and not shared
                        elif not shared:
                            if old_file and new_file:
                                changed_identity = old_file != new_file
                            else:
                                changed_identity = not bool(
                                    self._title_keys(previous.get("title"), previous.get("original_title"))
                                    & self._title_keys(record.title, record.original_title)
                                )
                    if changed_identity:
                        work_id, conflict = self._match_work(
                            conn, record, exclude=work_id, source_type=source["type"],
                            parent_id=parent_id,
                        )
                        conflicts += conflict
                        affected.add(existing["work_id"])
                        reassigned += work_id != existing["work_id"]
                        if source["type"] == "kodi" and work_id != existing["work_id"]:
                            # An edition ID must not redirect an old playback
                            # bookmark to a different work after ID recycling.
                            conn.execute("DELETE FROM records WHERE id=?", (record_id,))
                            record_id = str(uuid4())
                    updated += 1
                else:
                    work_id, conflict = self._match_work(
                        conn, record, source_type=source["type"], parent_id=parent_id
                    )
                    record_id = str(uuid4())
                    conflicts += conflict
                    inserted += 1
                source_counts_after[work_id] = source_counts_after.get(work_id, 0) + 1
                if existing and existing["work_id"] == work_id:
                    same_inventory = (record.kind != "tvshow" or
                        (previous.get("metadata") or {}).get("total_episodes") ==
                        record.metadata.get("total_episodes"))
                    if ((same_inventory and bool(previous.get("watched")) != bool(record.watched))
                            or (previous.get("user_rating") or None) != (record.user_rating or None)):
                        personal_candidates.add(work_id)
                resolved[record.external_key] = work_id
                if record.parent_key:
                    payload["parent_id"] = parent_id
                encoded = encode(payload)
                if existing and existing["work_id"] == work_id and existing["payload"] == encoded:
                    unchanged += 1
                    continue
                affected.add(work_id)
                conn.execute(
                    "INSERT INTO records(id,work_id,source_id,external_key,payload) VALUES(?,?,?,?,?) ON CONFLICT(source_id,external_key) DO UPDATE SET work_id=excluded.work_id,payload=excluded.payload",
                    (record_id, work_id, source_id, record.external_key, encoded),
                )
                # Register immediately so two physical editions in this same import
                # can resolve to one work. Rebuild removes obsolete identifiers.
                for namespace, value in record.identifiers.items():
                    conn.execute(
                        "INSERT OR IGNORE INTO identifiers VALUES(?,?,?,?)",
                        (work_id, record.kind, namespace, value),
                    )
            deleted = 0
            removed_work_ids = set()
            removed_titles = []
            removed_title_set = set()
            for key, row in old.items():
                if key not in seen:
                    conn.execute("DELETE FROM records WHERE id=?", (row["id"],))
                    removed_work_ids.add(row["work_id"])
                    affected.add(row["work_id"])
                    removed_payload = json.loads(row["payload"])
                    title = removed_payload.get("title") or key
                    if title not in removed_title_set:
                        removed_title_set.add(title)
                        if len(removed_titles) < 20:
                            removed_titles.append(title)
                    deleted += 1
            # Assert a complete source snapshot, including removals. A failure
            # rolls back the transaction rather than publishing a stale edition.
            actual_keys = {
                row[0]
                for row in conn.execute(
                    "SELECT external_key FROM records WHERE source_id=?", (source_id,)
                )
            }
            if actual_keys != seen:
                raise RuntimeError("Snapshot reconciliation mismatch; transaction rolled back.")
            for work_id in affected:
                self._rebuild(conn, work_id)
                old_images = previous_artwork.get(work_id)
                if old_images is None:
                    continue
                current = conn.execute(
                    "SELECT poster,fanart FROM works WHERE id=?", (work_id,)
                ).fetchone()
                if current and old_images != (current["poster"], current["fanart"]):
                    # The iOS replica and web clients invalidate only this
                    # work's stored poster/fanart, not the whole artwork cache.
                    conn.execute(
                        "INSERT INTO artwork_changes(work_id,updated_at) VALUES(?,?)",
                        (work_id, now()),
                    )
                    if old_images[0] != current["poster"]:
                        # Composite thumbnails depend on member posters.
                        # Their versioned URLs must change with the poster,
                        # even when the collection/list membership did not.
                        conn.execute(
                            "UPDATE collections SET revision=revision+1 WHERE id IN "
                            "(SELECT collection_id FROM collection_items WHERE work_id=?)",
                            (work_id,),
                        )
                        conn.execute(
                            "UPDATE lists SET revision=revision+1 WHERE id IN "
                            "(SELECT list_id FROM list_items WHERE work_id=?)",
                            (work_id,),
                        )
            # Metadata, technical formats, removals and new episode inventory
            # never change the date of an existing work.
            personal_changes = set()
            for work_id in personal_candidates & existing_works:
                current = conn.execute(
                    "SELECT user_rating,watch_status,play_count FROM works WHERE id=?", (work_id,)
                ).fetchone()
                if current and self._personal_modification_state(current) != previous_personal[work_id]:
                    personal_changes.add(work_id)
            added_editions = {work_id for work_id, count in source_counts_after.items()
                              if count > source_counts_before.get(work_id, 0)}
            self._touch(conn, (added_editions | personal_changes) & existing_works)
            self._touch(conn, affected - existing_works, propagate=False)
            if deleted or reassigned:
                self._prune(conn)
            # Includes legacy works imported before title matching existed. Only
            # perform the scan if the source snapshot has actual changes.
            if affected:
                self._reconcile_titles(conn)

            # An absent Kodi edition may have been the last source of a work,
            # or one of several editions of a film also owned in CLZ.
            removed_works = kept_clz_works = 0
            if source["type"] == "kodi":
                for work_id in removed_work_ids:
                    remaining_types = {
                        row[0]
                        for row in conn.execute(
                            "SELECT DISTINCT s.type FROM records r "
                            "JOIN sources s ON s.id=r.source_id WHERE r.work_id=?",
                            (work_id,),
                        )
                    }
                    if not remaining_types:
                        removed_works += 1
                    elif remaining_types == {"clz"}:
                        kept_clz_works += 1

            conn.execute(
                "UPDATE sources SET last_sync=?,last_error=NULL WHERE id=?", (now(), source_id)
            )
            return {
                "imported": len(records),
                "created_editions": inserted,
                "updated_editions": updated,
                "unchanged_editions": unchanged,
                "rebuilt_works": len(affected),
                "removed_editions": deleted,
                "removed_titles": removed_titles,
                "removed_titles_total": len(removed_title_set),
                "removed_works": removed_works,
                "kept_clz_works": kept_clz_works,
                "source_records_before": len(old),
                "source_records_after": len(actual_keys),
                "matching_conflicts": conflicts,
            }

    @staticmethod
    def _title_keys(title: str | None, original: str | None = None) -> set[str]:
        return {
            key
            for name in (title, original)
            if name and (key := " ".join(re.findall(r"\w+", fold(name))))
        }

    @staticmethod
    def _ids_compatible(first: dict[str, set[str]], second: dict[str, set[str]]) -> bool:
        return not any(
            namespace in second and not values.intersection(second[namespace])
            for namespace, values in first.items()
        )

    @staticmethod
    def _work_ids(conn: sqlite3.Connection, work_id: str) -> dict[str, set[str]]:
        result: dict[str, set[str]] = defaultdict(set)
        for row in conn.execute(
            "SELECT namespace,value FROM identifiers WHERE work_id=?", (work_id,)
        ):
            result[row["namespace"]].add(row["value"])
        return result

    @classmethod
    def _match_work(
        cls,
        conn: sqlite3.Connection,
        record: Record,
        exclude: str | None = None,
        source_type: str | None = None,
        preferred_id: str | None = None,
        parent_id: str | None = None,
    ) -> tuple[str, int]:
        candidates = set()
        for namespace, value in record.identifiers.items():
            candidates.update(
                r[0]
                for r in conn.execute(
                    "SELECT work_id FROM identifiers WHERE kind=? AND namespace=? AND value=?",
                    (record.kind, namespace, value),
                )
                if r[0] != exclude
            )
        new_ids = {key: {value} for key, value in record.identifiers.items()}
        if len(candidates) == 1:
            candidate = next(iter(candidates))
            if cls._ids_compatible(new_ids, cls._work_ids(conn, candidate)):
                return candidate, 0

        # No episode-level provider ID? A uniquely resolved parent and
        # coordinates are a strong fallback across independent Kodi sources.
        if (not candidates and source_type == "kodi" and record.kind == "episode"
                and parent_id and record.season is not None and record.episode is not None):
            matches = [
                row["id"] for row in conn.execute(
                    "SELECT id FROM works WHERE kind='episode' AND parent_id=? AND season=? AND episode=?",
                    (parent_id, record.season, record.episode),
                )
                if row["id"] != exclude and cls._ids_compatible(new_ids, cls._work_ids(conn, row["id"]))
            ]
            if len(matches) == 1:
                return matches[0], 0

        # Existing works from ALL sources (Kodi, CLZ, My Movies, Filmotech,
        # manual additions) can gain another edition without a second poster.
        # Prefer a strong identifier; otherwise require an unambiguous,
        # compatible exact title and release year. Do not merge remakes.
        if not candidates and source_type in SOURCE_TYPES and (
            (source_type == "internal" and record.kind in {"movie", "tvshow"})
            or (source_type != "internal" and record.kind == "movie" and record.year is not None)
        ):
            keys = cls._title_keys(record.title, record.original_title)
            matches = []
            if keys:
                for row in conn.execute(
                    "SELECT id,title,original_title,year FROM works WHERE kind=?",
                    (record.kind,),
                ):
                    if row["id"] == exclude or not keys.intersection(
                        cls._title_keys(row["title"], row["original_title"])
                    ):
                        continue
                    if source_type != "internal" and row["year"] != record.year:
                        continue
                    if record.year is not None and row["year"] is not None and record.year != row["year"]:
                        continue
                    # An unspecified year on both sides would allow same-name
                    # remakes or unrelated series to collide.
                    if record.year is None and row["year"] is None:
                        continue
                    kinds = {
                        entry[0]
                        for entry in conn.execute(
                            "SELECT DISTINCT s.type FROM records r "
                            "JOIN sources s ON s.id=r.source_id WHERE r.work_id=?",
                            (row["id"],),
                        )
                    }
                    if (source_type in kinds and source_type != "internal") or not kinds.intersection(SOURCE_TYPES):
                        continue
                    if cls._ids_compatible(new_ids, cls._work_ids(conn, row["id"])):
                        matches.append(row["id"])
            if len(matches) == 1:
                return matches[0], 0

        # Keep the client's offline work ID so its local references stay valid;
        # never reuse an ID that already names another work.
        work_id = preferred_id.lower() if preferred_id else str(uuid4())
        if preferred_id and conn.execute(
            "SELECT 1 FROM works WHERE id=?", (work_id,)
        ).fetchone():
            work_id = str(uuid4())
        conn.execute("INSERT INTO works(id,kind) VALUES(?,?)", (work_id, record.kind))
        return work_id, int(bool(candidates))

    @classmethod
    def _reconcile_titles(cls, conn: sqlite3.Connection) -> int:
        """Safely reunite works from different providers using IDs or titles/years.

        Skip ambiguous titles, conflicting identifiers and same-provider pairs.
        Preserve notes, watch overrides, playlist membership and the surviving ID.
        """
        rows = conn.execute(
            "SELECT id,title,original_title,year FROM works WHERE kind='movie' AND year IS NOT NULL"
        ).fetchall()
        if not rows:
            return 0
        types: dict[str, set[str]] = defaultdict(set)
        for row in conn.execute(
            "SELECT DISTINCT r.work_id,s.type FROM records r JOIN sources s ON s.id=r.source_id"
        ):
            types[row["work_id"]].add(row["type"])
        lookup: dict[tuple[int, str], set[str]] = defaultdict(set)
        for row in rows:
            if len(types[row["id"]]) != 1 or not types[row["id"]].issubset(SOURCE_TYPES):
                continue
            for key in cls._title_keys(row["title"], row["original_title"]):
                lookup[(row["year"], key)].add(row["id"])
        title_pairs = set()
        for ids in lookup.values():
            if len(ids) != 2:
                continue
            left, right = sorted(ids)
            if types[left] != types[right]:
                title_pairs.add((left, right))

        # A strong IMDb/TMDb/TVDb identity must also reconcile works that were
        # imported years ago with different titles or years. Never merge an
        # identifier with more than two separate work identities.
        identities: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        for row in conn.execute(
            "SELECT i.kind,i.namespace,i.value,i.work_id FROM identifiers i "
            "JOIN works w ON w.id=i.work_id"
        ):
            if len(types[row["work_id"]]) == 1 and types[row["work_id"]].issubset(SOURCE_TYPES):
                identities[(row["kind"], row["namespace"], row["value"])].add(row["work_id"])
        id_pairs = set()
        for ids in identities.values():
            if len(ids) == 2:
                left, right = sorted(ids)
                if types[left] != types[right]:
                    id_pairs.add((left, right))

        # Ambiguous matches are never resolved arbitrarily. Identifier matches
        # take precedence over title/year matches and can resolve ambiguity.
        from collections import Counter

        def unambiguous(pairs):
            counts = Counter(work_id for pair in pairs for work_id in pair)
            return sorted(pair for pair in pairs if all(counts[work_id] == 1 for work_id in pair))

        used = set()
        merged = 0
        for left, right in unambiguous(id_pairs) + unambiguous(title_pairs):
            if left in used or right in used:
                continue
            if not cls._ids_compatible(
                cls._work_ids(conn, left), cls._work_ids(conn, right)
            ) or not cls._ids_compatible(cls._work_ids(conn, right), cls._work_ids(conn, left)):
                continue
            # Keep the identity already referenced by playlists, then imported collections.
            priority = {}
            for work_id in (left, right):
                priority[work_id] = (
                    conn.execute(
                        "SELECT COUNT(*) FROM list_items WHERE work_id=?", (work_id,)
                    ).fetchone()[0],
                    int(
                        conn.execute(
                            "SELECT 1 FROM personal WHERE work_id=?", (work_id,)
                        ).fetchone()
                        is not None
                    ),
                    int(bool(types[work_id].intersection(COLLECTION_TYPES))),
                )
            keep = max((left, right), key=lambda work_id: priority[work_id])
            drop = right if keep == left else left
            affected_lists = [
                row[0]
                for row in conn.execute("SELECT list_id FROM list_items WHERE work_id=?", (drop,))
            ]
            conn.execute(
                "INSERT OR IGNORE INTO list_items(list_id,work_id,position,added_at) "
                "SELECT list_id,?,position,added_at FROM list_items WHERE work_id=?",
                (keep, drop),
            )
            if affected_lists:
                conn.executemany(
                    "UPDATE lists SET revision=revision+1 WHERE id=?",
                    [(list_id,) for list_id in affected_lists],
                )
            former = conn.execute(
                "SELECT user_rating,watched FROM personal WHERE work_id=?", (drop,)
            ).fetchone()
            if former:
                conn.execute(
                    "INSERT OR IGNORE INTO personal(work_id,user_rating,watched) VALUES(?,?,?)",
                    (keep, former["user_rating"], former["watched"]),
                )
                conn.execute(
                    "UPDATE personal SET user_rating=COALESCE(user_rating,?),"
                    "watched=COALESCE(watched,?) WHERE work_id=?",
                    (former["user_rating"], former["watched"], keep),
                )
            # Preserve manual memberships before the losing work ID cascades away.
            conn.execute(
                "INSERT OR IGNORE INTO collection_items(collection_id,work_id,added_at,position) "
                "SELECT collection_id,?,added_at,position FROM collection_items WHERE work_id=? "
                "AND collection_id IN (SELECT id FROM collections WHERE is_manual=1)",
                (keep, drop),
            )
            # Enrichment belongs to the canonical work, not to an imported
            # physical edition. A title/identifier reconciliation must preserve
            # cached credits, trailers, poster repairs and physical season guides.
            # Only reach this point after both works have compatible identifiers.
            retained = conn.execute(
                "SELECT payload,updated_at FROM enrichment WHERE work_id=?", (keep,)
            ).fetchone()
            removed = conn.execute(
                "SELECT payload,updated_at FROM enrichment WHERE work_id=?", (drop,)
            ).fetchone()
            if removed:
                merged_enrichment = json.loads(removed["payload"])
                if retained:
                    survivor = json.loads(retained["payload"])
                    for field, value in survivor.items():
                        if value not in (None, [], {}, "") or field not in merged_enrichment:
                            merged_enrichment[field] = value
                    # The canonical row may contain only a repaired poster.
                    # Empty credits/trailers must not shadow actual TMDB metadata.
                    for field in ("people", "trailers", "season_guides", "season_posters"):
                        if not merged_enrichment.get(field) and json.loads(removed["payload"]).get(field):
                            merged_enrichment[field] = json.loads(removed["payload"])[field]
                timestamp = max(
                    (retained["updated_at"] if retained else "", removed["updated_at"])
                )
                conn.execute(
                    "INSERT INTO enrichment(work_id,payload,updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(work_id) DO UPDATE SET payload=excluded.payload,"
                    "updated_at=excluded.updated_at",
                    (keep, encode(merged_enrichment), timestamp),
                )
            conn.execute(
                "UPDATE works SET date_modified=COALESCE(MAX(date_modified,"
                "(SELECT date_modified FROM works WHERE id=?)),date_modified,"
                "(SELECT date_modified FROM works WHERE id=?)) WHERE id=?",
                (drop, drop, keep),
            )
            conn.execute("UPDATE records SET work_id=? WHERE work_id=?", (keep, drop))
            # Parent IDs in edition JSON are not covered by SQLite's FK actions.
            # Preserve links to the surviving series before deleting the loser.
            if conn.execute(
                "SELECT 1 FROM works WHERE id=? AND kind='tvshow'", (keep,)
            ).fetchone():
                conn.execute(
                    "UPDATE records SET payload=json_set(payload,'$.parent_id',?) "
                    "WHERE json_extract(payload,'$.parent_id')=?",
                    (keep, drop),
                )
                conn.execute("UPDATE works SET parent_id=? WHERE parent_id=?", (keep, drop))
            conn.execute("DELETE FROM identifiers WHERE work_id=?", (drop,))
            conn.execute("DELETE FROM works_fts WHERE work_id=?", (drop,))
            conn.execute("DELETE FROM works_title_fts WHERE work_id=?", (drop,))
            conn.execute("DELETE FROM works WHERE id=?", (drop,))
            cls._rebuild(conn, keep)
            used.update((left, right))
            merged += 1
        return merged

    @staticmethod
    def _collection_identity(name: str) -> tuple[str, str, str, str]:
        # Only cosmetic variants are normalized. Never merge distinct franchises
        # using fuzzy string similarity (e.g. overlapping Avengers universes).
        title = " ".join(name.strip().split())
        normalized = fold(title)
        base = re.sub(r"\s*[-–—]\s*saga\s*$", "", title, flags=re.IGNORECASE).strip()
        merge_key = fold(base or title)
        return ("collection-" + hashlib.sha256(normalized.encode()).hexdigest()[:24],
                title, normalized, merge_key)

    @classmethod
    def _sync_collections(cls, conn: sqlite3.Connection, work_id: str) -> None:
        row = conn.execute(
            "SELECT kind,collections FROM works WHERE id=?", (work_id,)
        ).fetchone()
        values = json.loads(row["collections"] or "[]") if row and row["kind"] in ("movie", "tvshow") else []
        desired = {}
        for name in values:
            if not isinstance(name, str) or not name.strip():
                continue
            identity = cls._collection_identity(name)
            desired[identity[0]] = identity
        previous = {item[0] for item in conn.execute(
            "SELECT ci.collection_id FROM collection_items ci "
            "JOIN collections c ON c.id=ci.collection_id "
            "WHERE ci.work_id=? AND c.is_manual=0", (work_id,)
        )}
        for identity in desired.values():
            conn.execute(
                "INSERT OR IGNORE INTO collections(id,name,normalized_name,merge_key) VALUES(?,?,?,?)",
                identity,
            )
        wanted = set(desired)
        for collection_id in previous - wanted:
            conn.execute(
                "DELETE FROM collection_items WHERE collection_id=? AND work_id=?",
                (collection_id, work_id),
            )
        for collection_id in wanted - previous:
            conn.execute(
                "INSERT OR IGNORE INTO collection_items(collection_id,work_id) VALUES(?,?)",
                (collection_id, work_id),
            )
        # Also invalidate covers when a member's poster changes without moving groups.
        for collection_id in previous | wanted:
            conn.execute(
                "UPDATE collections SET revision=revision+1 WHERE id=?", (collection_id,)
            )
        conn.execute(
            "DELETE FROM collections WHERE is_manual=0 AND NOT EXISTS "
            "(SELECT 1 FROM collection_items WHERE collection_id=collections.id)"
        )

    @staticmethod
    def _tmdb_rating(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        return float(value) if 0 < value <= 10 else None

    @staticmethod
    def _tmdb_popularity(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        score = float(value)
        return score if math.isfinite(score) and score >= 0 else None

    @classmethod
    def apply_playback_precedence(cls, conn: sqlite3.Connection) -> None:
        """Apply model-17 playback rules once to works computed by older rules.

        Kodi resume points now take precedence over play counts, and newer
        Kodi playback over an older watched mark. A Kodi sync rebuilds only
        changed records, so upgrades and restored older backups do it here.
        """
        if conn.execute(
            "SELECT 1 FROM catalogue_meta WHERE key='kodi_playback_precedence_v1'"
        ).fetchone():
            return
        stale_works = [
            row[0]
            for row in conn.execute(
                "SELECT work_id FROM personal WHERE watched IS NOT NULL "
                "UNION SELECT r.work_id FROM records r "
                "JOIN sources s ON s.id=r.source_id WHERE s.type='kodi' "
                "AND COALESCE(json_extract(r.payload,'$.resume_seconds'),0)>0"
            )
        ]
        for work_id in stale_works:
            cls._rebuild(conn, work_id)
        conn.execute(
            "INSERT INTO catalogue_meta(key,value) VALUES('kodi_playback_precedence_v1',?)",
            (now(),),
        )

    @staticmethod
    def _resolve_record_parent(conn: sqlite3.Connection, source_id: str, record: dict):
        """Resolve an episode's parent from stable source IDs, not a stale FK."""
        parent_id = record.get("parent_id")
        if record.get("kind") != "episode":
            return None
        parent_key = record.get("parent_key")
        if isinstance(parent_key, str) and parent_key:
            parent = conn.execute(
                "SELECT r.work_id FROM records r JOIN works w ON w.id=r.work_id "
                "WHERE r.source_id=? AND r.external_key=? AND w.kind='tvshow'",
                (source_id, parent_key),
            ).fetchone()
            if parent:
                return parent[0]
        if isinstance(parent_id, str) and conn.execute(
            "SELECT 1 FROM works WHERE id=? AND kind='tvshow'", (parent_id,)
        ).fetchone():
            return parent_id
        # Reference-only streaming episodes do not necessarily have a source
        # parent key; their stable TMDB series ID can recover a merged parent.
        metadata = record.get("metadata") or {}
        tmdb_id = metadata.get("streaming_parent_tmdb")
        if isinstance(tmdb_id, (str, int)) and str(tmdb_id).isdecimal():
            matches = conn.execute(
                "SELECT DISTINCT i.work_id FROM identifiers i "
                "JOIN works w ON w.id=i.work_id WHERE w.kind='tvshow' "
                "AND i.kind='tvshow' AND i.namespace='tmdb' AND i.value=? LIMIT 2",
                (str(tmdb_id),),
            ).fetchall()
            if len(matches) == 1:
                return matches[0][0]
        # A missing or ambiguous parent must not prevent startup. Keep the
        # episode and its original source metadata so a later import can link it.
        return None

    @staticmethod
    def _rebuild(conn: sqlite3.Connection, work_id: str) -> None:
        rows = conn.execute(
            "SELECT r.id,r.source_id,r.payload,s.type FROM records r JOIN sources s ON s.id=r.source_id WHERE r.work_id=?",
            (work_id,),
        ).fetchall()
        conn.execute("DELETE FROM identifiers WHERE work_id=?", (work_id,))
        conn.execute("DELETE FROM work_person_ids WHERE work_id=?", (work_id,))
        conn.execute("DELETE FROM work_person_names WHERE work_id=?", (work_id,))
        conn.execute("DELETE FROM work_person_roles WHERE work_id=?", (work_id,))
        conn.execute("DELETE FROM works_fts WHERE work_id=?", (work_id,))
        conn.execute("DELETE FROM works_title_fts WHERE work_id=?", (work_id,))
        if not rows:
            return
        editor = Store._editor_payload(conn, work_id)
        hdr_overrides = editor.get("edition_hdr_overrides") or {}
        format_overrides = editor.get("edition_format_overrides") or {}
        entries = []
        for row in rows:
            record = json.loads(row["payload"])
            if record.get("kind") == "episode" or record.get("parent_id") is not None:
                parent_id = Store._resolve_record_parent(conn, row["source_id"], record)
                if parent_id is not None and parent_id != record.get("parent_id"):
                    # Persist only a positively resolved replacement. No touch of
                    # personal timestamps or source fields; never discard an episode.
                    conn.execute(
                        "UPDATE records SET payload=json_set(payload,'$.parent_id',?) WHERE id=?",
                        (parent_id, row["id"]),
                    )
                record["parent_id"] = parent_id
            record["formats"] = Store._edition_formats(
                record.get("formats", []), hdr_overrides.get(row["id"]), format_overrides.get(row["id"])
            )
            entries.append((record, row["type"]))
        entries.sort(
            key=lambda p: (p[1] != "kodi", not p[0].get("metadata", {}).get("is_default", True))
        )
        primary = entries[0][0]

        def choose(name: str):
            return next(
                (p[name] for p, _ in entries if p.get(name) not in (None, "", [], {})), None
            )

        known_watch = [p for p, _ in entries if p.get("watched") is not None]
        kodi_watch = [p for p, t in entries if t == "kodi" and p.get("watched") is not None]
        # Like Kodi: a resume point means "in progress" even once counted as
        # watched. Kodi counts a play from 90 % but keeps the resume point up
        # to the last 8 %, and keeps it while a watched title is rewatched.
        progress = next(
            (p for p in kodi_watch if p.get("resume_seconds", 0) > 0), None
        )
        partial_show = any(
            p.get("metadata", {}).get("watched_episodes", 0) and not p["watched"]
            for p in known_watch
        )
        status = (
            "in_progress"
            if progress
            else "watched"
            if any(p["watched"] for p in known_watch)
            else "in_progress"
            if partial_show
            else "unwatched"
            if known_watch
            else "unknown"
        )
        playback = progress or (kodi_watch[0] if kodi_watch else {})
        overrides = editor.get("metadata_overrides") or {}
        genres = sorted({v for p, _ in entries for v in p.get("genres", [])}, key=fold)
        if "genres" in overrides:
            genres = overrides["genres"] or []
        elif not genres:
            # Streaming references and physical editions carry no genre: fall
            # back to the TMDB genres kept by server or device enrichment.
            cached = conn.execute(
                "SELECT payload FROM enrichment WHERE work_id=?", (work_id,)
            ).fetchone()
            tmdb_genres = json.loads(cached[0]).get("tmdb_genres") if cached else None
            if isinstance(tmdb_genres, list):
                genres = sorted({g for g in tmdb_genres if isinstance(g, str) and g}, key=fold)
        fmts = sorted(
            {
                canonical_source_format(v, source_type)
                for p, source_type in entries
                for v in p.get("formats", [])
            },
            key=fold,
        )
        collections = sorted({v for p, _ in entries for v in p.get("collections", [])}, key=fold)
        types = sorted({t for _, t in entries})
        search_text = " ".join(
            str(p.get(n) or "") for p, _ in entries for n in ("title", "original_title", "plot")
        )
        search_text += " " + " ".join(genres + collections)
        search_text += " " + " ".join(
            str(p.get("metadata", {}).get(n) or "")
            for p, _ in entries
            for n in ("director", "show_title", "tags", "cast", "people", "barcode")
        )
        enrichment = conn.execute(
            "SELECT payload FROM enrichment WHERE work_id=?", (work_id,)
        ).fetchone()
        if enrichment:
            search_text += " " + " ".join(
                p["name"] for p in json.loads(enrichment[0]).get("people", [])
            )
        for payload, _ in entries:
            metadata = payload.get("metadata") or {}
            if isinstance(metadata, dict):
                for key in ("people", "cast"):
                    conn.executemany(
                        "INSERT OR IGNORE INTO work_person_ids(namespace,person_id,work_id)"
                        " VALUES(?,?,?)",
                        person_ids(work_id, metadata.get(key)),
                    )
                    conn.executemany(
                        "INSERT OR IGNORE INTO work_person_names"
                        "(work_id,name_fold,tmdb_id,imdb_id) VALUES(?,?,?,?)",
                        person_names(work_id, metadata.get(key)),
                    )
                    conn.executemany(
                        "INSERT OR IGNORE INTO work_person_roles VALUES(?,?,?)",
                        person_roles(work_id, metadata.get(key)),
                    )
        for payload, _ in entries:
            directors = (payload.get("metadata") or {}).get("director") or ""
            if isinstance(directors, str):
                conn.executemany(
                    "INSERT OR IGNORE INTO work_person_roles VALUES(?,?,?)",
                    (
                        (work_id, fold(name.strip()), "director")
                        for name in directors.split(" / ")
                        if name.strip()
                    ),
                )
        if enrichment:
            conn.executemany(
                "INSERT OR IGNORE INTO work_person_roles VALUES(?,?,?)",
                person_roles(work_id, json.loads(enrichment[0]).get("people")),
            )
            conn.executemany(
                "INSERT OR IGNORE INTO work_person_ids(namespace,person_id,work_id) VALUES(?,?,?)",
                person_ids(work_id, json.loads(enrichment[0]).get("people")),
            )
            conn.executemany(
                "INSERT OR IGNORE INTO work_person_names"
                "(work_id,name_fold,tmdb_id,imdb_id) VALUES(?,?,?,?)",
                person_names(work_id, json.loads(enrichment[0]).get("people")),
            )
        posters = list(dict.fromkeys(v for p, _ in entries for v in p.get("poster", [])))
        # A validated TMDB repair must also supersede a broken CLZ/Kodi
        # reference. Keep source URLs as fallbacks, not as the primary poster.
        # Repairs survive source reimports without mutating source records.
        custom_title = None
        if enrichment:
            enriched = json.loads(enrichment["payload"])
            custom_title = enriched.get("custom_title")
            if custom_title:
                search_text += " " + custom_title
            repaired = enriched.get("poster")
            if isinstance(repaired, str) and repaired:
                posters = [repaired, *(p for p in posters if p != repaired)]
        fanarts = list(dict.fromkeys(v for p, _ in entries for v in p.get("fanart", [])))
        values = {
            "kind": primary["kind"],
            "title": choose("title"),
            "sort_title": fold(custom_title or choose("sort_title") or choose("title") or ""),
            **{
                n: choose(n)
                for n in (
                    "original_title",
                    "year",
                    "plot",
                    "runtime_minutes",
                    "rating",
                    "user_rating",
                    "date_added",
                    "parent_id",
                    "season",
                    "episode",
                )
            },
            "popularity": next(
                (value for payload, _ in entries
                 if (value := Store._tmdb_popularity(
                     (payload.get("metadata") or {}).get("tmdb_popularity")
                 )) is not None), None
            ),
            "last_played": max(
                (p["last_played"] for p, _ in entries if p.get("last_played")), default=None
            ),
            "watch_status": status,
            "play_count": max((p.get("play_count") or 0 for p in known_watch), default=None),
            "resume_seconds": playback.get("resume_seconds", 0),
            "total_seconds": playback.get("total_seconds", 0),
            "genres": encode(genres),
            "formats": encode(fmts),
            "collections": encode(collections),
            "source_types": encode(types),
            "poster": encode(posters),
            "fanart": encode(fanarts),
            "search_text": fold(search_text),
        }
        if enrichment:
            enriched = json.loads(enrichment["payload"])
            current_popularity = Store._tmdb_popularity(enriched.get("tmdb_popularity"))
            if current_popularity is not None:
                values["popularity"] = current_popularity
            tmdb_rating = Store._tmdb_rating(enriched.get("tmdb_rating"))
            # An explicitly refreshed TMDB vote supersedes source ratings;
            # otherwise TMDB only fills a missing public rating.
            if tmdb_rating is not None and (
                enriched.get("tmdb_rating_refreshed_at") or values["rating"] is None
            ):
                values["rating"] = tmdb_rating
        for field in ("original_title", "year", "runtime_minutes", "plot", "rating", "date_added"):
            if field in overrides:
                values[field] = overrides[field]
        values["search_text"] = fold(search_text + " " + " ".join(
            str(overrides.get(field) or "") for field in ("original_title", "plot", "genres", "country", "studios")
        ))
        personal = conn.execute("SELECT * FROM personal WHERE work_id=?", (work_id,)).fetchone()
        if personal:
            if personal["user_rating"] is not None:
                values["user_rating"] = personal["user_rating"]
            if personal["watched"] is not None and not Store._mark_superseded(
                personal["watched_at"], values.get("last_played")
            ):
                values["watch_status"] = "watched" if personal["watched"] else "unwatched"
                values["resume_seconds"] = 0
        # Refreshing catalogue records must not restore the stale bool after
        # a new season has appeared. Inventory is metadata, snapshot is user data.
        if primary["kind"] == "tvshow" and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='streaming_state'"
        ).fetchone():
            tmdb_ids = {
                str(identifier) for record, _ in entries
                for identifier in [record.get("identifiers", {}).get("tmdb")]
                if isinstance(identifier, (str, int)) and str(identifier).isdecimal()
            }
            for tmdb_id in sorted(tmdb_ids):
                personal_row = conn.execute(
                    "SELECT payload FROM streaming_state WHERE key=? AND deleted=0",
                    ("personal:tv:" + tmdb_id,)
                ).fetchone()
                inventory_row = conn.execute(
                    "SELECT payload FROM streaming_state WHERE key=? AND deleted=0",
                    ("inventory:tv:" + tmdb_id,)
                ).fetchone()
                if personal_row and inventory_row:
                    derived = effective_series_status(
                        json.loads(personal_row["payload"]),
                        json.loads(inventory_row["payload"]),
                    )
                    if derived is not None:
                        values["watch_status"] = derived
                        break
        conn.execute(
            "UPDATE works SET " + ",".join(f"{n}=?" for n in values) + " WHERE id=?",
            (*values.values(), work_id),
        )
        conn.execute(
            "INSERT INTO works_fts(work_id,search_text) VALUES(?,?)",
            (work_id, values["search_text"]),
        )
        title_text = " ".join(
            str(p.get(name) or "") for p, _ in entries for name in ("title", "original_title")
        )
        conn.execute(
            "INSERT INTO works_title_fts(work_id,titles) VALUES(?,?)",
            (work_id, fold(title_text + " " + (custom_title or "") + " " + (overrides.get("original_title") or ""))),
        )
        Store._sync_collections(conn, work_id)
        for payload, _ in entries:
            for namespace, value in payload.get("identifiers", {}).items():
                conn.execute(
                    "INSERT OR IGNORE INTO identifiers VALUES(?,?,?,?)",
                    (work_id, primary["kind"], namespace, value),
                )
        # Persist an exact TMDB cross-reference through every source rebuild;
        # never replace a source's explicit IMDb identity with enrichment.
        if enrichment:
            enriched_ids = json.loads(enrichment[0])
            imdb = enriched_ids.get("imdb_id")
            if (isinstance(imdb, str) and re.fullmatch(r"tt[0-9]{5,12}", imdb)
                    and conn.execute(
                        "SELECT 1 FROM identifiers WHERE work_id=? AND namespace='tmdb' AND value=?",
                        (work_id, str(enriched_ids.get("tmdb_id") or "")),
                    ).fetchone()
                    and not conn.execute(
                        "SELECT 1 FROM identifiers WHERE work_id=? AND namespace='imdb'", (work_id,)
                    ).fetchone()):
                conn.execute("INSERT OR IGNORE INTO identifiers VALUES(?,?,?,?)",
                             (work_id, primary["kind"], "imdb", imdb))

    @staticmethod
    def _prune(conn: sqlite3.Connection) -> None:
        conn.execute(
            "UPDATE lists SET revision=revision+1 WHERE id IN (SELECT i.list_id FROM list_items i WHERE NOT EXISTS(SELECT 1 FROM records r WHERE r.work_id=i.work_id))"
        )
        conn.execute(
            "DELETE FROM works_fts WHERE work_id IN (SELECT id FROM works w WHERE NOT EXISTS(SELECT 1 FROM records r WHERE r.work_id=w.id))"
        )
        conn.execute(
            "DELETE FROM works_title_fts WHERE work_id IN (SELECT id FROM works w WHERE NOT EXISTS(SELECT 1 FROM records r WHERE r.work_id=w.id))"
        )
        # A deleted work removes membership through FK cascades; bump revisions
        # before the cascade so previously cached composite covers are invalidated.
        conn.execute(
            "UPDATE collections SET revision=revision+1 WHERE id IN ("
            "SELECT DISTINCT ci.collection_id FROM collection_items ci "
            "JOIN works w ON w.id=ci.work_id "
            "WHERE NOT EXISTS(SELECT 1 FROM records r WHERE r.work_id=w.id))"
        )
        conn.execute(
            "DELETE FROM works WHERE NOT EXISTS(SELECT 1 FROM records r WHERE r.work_id=works.id)"
        )
        conn.execute(
            "DELETE FROM collections WHERE is_manual=0 AND NOT EXISTS "
            "(SELECT 1 FROM collection_items WHERE collection_id=collections.id)"
        )

    @staticmethod
    def _personal_modification_state(row) -> tuple:
        watched = row["watch_status"] == "watched" or (
            row["watch_status"] == "in_progress" and (row["play_count"] or 0) > 0
        )
        return (row["user_rating"] or None, watched)

    @staticmethod
    def _touch(conn: sqlite3.Connection, work_ids, *, propagate: bool = True) -> None:
        """Record a modification of works, and of the series of any episode.

        The time comes from the editing device when it replays a journaled
        change, so offline edits keep their real date. Never move backwards.
        """
        ids = [work_id for work_id in dict.fromkeys(work_ids) if work_id]
        if not ids:
            return
        stamp = modification_time()
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            slots = ",".join("?" for _ in chunk)
            predicate = "id IN (" + slots + ")"
            params = tuple(chunk)
            if propagate:
                predicate += " OR id IN (SELECT parent_id FROM works WHERE kind='episode' AND id IN (" + slots + "))"
                params += tuple(chunk)
            conn.execute(
                "UPDATE works SET date_modified=? WHERE (" + predicate + ")"
                " AND (date_modified IS NULL OR date_modified<?)",
                (stamp, *params, stamp),
            )

    @staticmethod
    def _summary(row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        for name in ("genres", "formats", "collections", "source_types"):
            value[name] = json.loads(value[name])
        value["formats"] = sorted({canonical_format(v) for v in value["formats"]}, key=fold)
        value["artwork"] = {
            name: f"/api/v1/media/{value['id']}/artwork/{name}" if json.loads(value[name]) else None
            for name in ("poster", "fanart")
        }
        for name in ("poster", "fanart", "search_text", "sort_title"):
            value.pop(name, None)
        return value

    @staticmethod
    def _sources_for_works(conn: sqlite3.Connection, work_ids: list[str]) -> dict[str, list[dict]]:
        """Fetch exact source names in a single query for a page (not one query per item)."""
        if not work_ids:
            return {}
        slots = ",".join("?" for _ in work_ids)
        type_counts = {
            row["type"]: row["count"]
            for row in conn.execute("SELECT type,COUNT(*) AS count FROM sources GROUP BY type")
        }
        rows = conn.execute(
            "SELECT DISTINCT r.work_id,s.id,s.name,s.type "
            "FROM records r JOIN sources s ON s.id=r.source_id "
            f"WHERE r.work_id IN ({slots}) "
            "ORDER BY s.type,s.name COLLATE NOCASE,s.id",
            work_ids,
        )
        found: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            found[row["work_id"]].append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "type": row["type"],
                    "type_count": type_counts[row["type"]],
                }
            )
        return found

    @staticmethod
    def _collection_sources_for_works(
        conn: sqlite3.Connection, work_ids: list[str]
    ) -> dict[str, dict[str, list[str]]]:
        """Keep the exact provider of each collection label, not just of a work.

        One work can contain editions from several sources. Assigning every
        label to all of those sources would cause false collection merges.
        """
        if not work_ids:
            return {}
        slots = ",".join("?" for _ in work_ids)
        rows = conn.execute(
            "SELECT DISTINCT r.work_id,r.source_id,j.value AS collection_name"
            " FROM records r, json_each(r.payload,'$.collections') j"
            f" WHERE r.work_id IN ({slots}) AND j.type='text' AND trim(j.value)<>''",
            work_ids,
        )
        grouped: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        for row in rows:
            grouped[row["work_id"]][row["collection_name"]].add(row["source_id"])
        return {
            work_id: {name: sorted(sources) for name, sources in names.items()}
            for work_id, names in grouped.items()
        }

    @staticmethod
    def _series_episode_progress(
        conn: sqlite3.Connection, series_ids: list[str]
    ) -> dict[str, dict[str, int]]:
        """Count imported episodes in one indexed query for each catalogue page.

        Use the effective watched state of every episode (including personal
        overrides), not stale Kodi series-level watch metadata.
        """
        if not series_ids:
            return {}
        placeholders = ",".join("?" for _ in series_ids)
        rows = conn.execute(
            "SELECT parent_id,COUNT(*) AS episode_count,"
            " SUM(CASE WHEN watch_status='watched' THEN 1 ELSE 0 END) AS watched_episode_count"
            " FROM works WHERE kind='episode' AND season>0 AND parent_id IN ("
            + placeholders
            + ") GROUP BY parent_id",
            series_ids,
        )
        return {
            row["parent_id"]: {
                "episode_count": row["episode_count"],
                "watched_episode_count": row["watched_episode_count"],
            }
            for row in rows
        }

    @staticmethod
    def _latest_playback_resumes(
        conn: sqlite3.Connection, work_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Load newest resume per work in one query for a catalogue page."""
        if not work_ids:
            return {}
        placeholders = ",".join("?" for _ in work_ids)
        rows = conn.execute(
            "SELECT work_id,position_seconds,total_seconds,updated_at"
            " FROM playback_resume WHERE work_id IN (" + placeholders + ")"
            " ORDER BY updated_at DESC,edition_id",
            work_ids,
        )
        latest: dict[str, dict[str, Any]] = {}
        for row in rows:
            latest.setdefault(row["work_id"], dict(row))
        return latest

    @staticmethod
    def _kodi_played_at(value: Any) -> datetime | None:
        """Kodi's last playback as an aware UTC instant.

        Kodi stores lastplayed as a naive time of the Kodi device. It is read
        in this server's local time zone (Kodi and the catalogue server share
        the home network and normally the same TZ setting).
        """
        if not value:
            return None
        try:
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        if stamp.tzinfo is None:
            stamp = stamp.astimezone()
        return stamp.astimezone(UTC)

    @classmethod
    def _mark_superseded(cls, watched_at: Any, last_played: Any) -> bool:
        """True when Kodi played the work after the user's watched mark.

        Same rule as resume points: the newest playback state wins. A mark
        without a date predates this column; any Kodi playback then wins.
        """
        played = cls._kodi_played_at(last_played)
        if played is None:
            return False
        if not watched_at:
            return True
        try:
            marked = datetime.fromisoformat(str(watched_at).replace("Z", "+00:00"))
        except ValueError:
            return True
        if marked.tzinfo is None:
            marked = marked.replace(tzinfo=UTC)
        return played > marked

    @classmethod
    def _resume_superseded(cls, resume: dict[str, Any], last_played: Any) -> bool:
        """True when Kodi itself played the item after this app bookmark."""
        played = cls._kodi_played_at(last_played)
        if played is None:
            return False
        try:
            saved = datetime.fromisoformat(str(resume["updated_at"]).replace("Z", "+00:00"))
        except ValueError:
            return True
        if saved.tzinfo is None:
            saved = saved.replace(tzinfo=UTC)
        return played > saved

    @classmethod
    def _apply_resume_to_summary(
        cls, item: dict[str, Any], resume: dict[str, Any] | None
    ) -> dict[str, Any]:
        # Kodi updates lastplayed whenever its own player stops, never when
        # the app writes a resume through JSON-RPC. A newer Kodi playback
        # supersedes the app bookmark; its date is the playback revision
        # that lets clients discard an older on-device bookmark as well.
        played = (
            cls._kodi_played_at(item.get("last_played"))
            if item.get("kind") in ("movie", "episode") else None
        )
        if resume is None or (played and cls._resume_superseded(resume, item.get("last_played"))):
            if played:
                item["playback_updated_at"] = played.isoformat(timespec="milliseconds")
            return item
        item["resume_seconds"] = resume["position_seconds"]
        item["total_seconds"] = resume["total_seconds"]
        item["playback_updated_at"] = resume["updated_at"]
        if (
            item["watch_status"] != "watched"
            and 0 < resume["position_seconds"] < resume["total_seconds"]
        ):
            item["watch_status"] = "in_progress"
        return item

    @classmethod
    def _summaries_with_sources(
        cls, conn: sqlite3.Connection, rows: list[sqlite3.Row]
    ) -> list[dict[str, Any]]:
        ids = [row["id"] for row in rows]
        by_work = cls._sources_for_works(conn, ids)
        collection_sources = cls._collection_sources_for_works(conn, ids)
        # Only a recorded streaming association qualifies for the launch menu.
        # Never infer it from a generic internal-collection edition.
        # Explicit provenance: a heart-saved Streaming edition is not the
        # same as a physical/internal edition that happens to be streamable.
        by_streaming_reference: set[str] = set()
        by_streaming: dict[str, set[str]] = defaultdict(set)
        if ids:
            slots = ",".join("?" for _ in ids)
            for record in conn.execute(
                "SELECT r.work_id, j.value AS service FROM records r, "
                "json_each(r.payload, '$.metadata.streaming_services') j "
                f"WHERE r.work_id IN ({slots}) AND j.type='text'",
                ids,
            ):
                by_streaming[record["work_id"]].add(record["service"])
            for record in conn.execute(
                "SELECT DISTINCT work_id FROM records "
                "WHERE work_id IN (" + slots + ") AND source_id='internal' "
                "AND json_extract(payload, '$.metadata.streaming_reference')=1",
                ids,
            ):
                by_streaming_reference.add(record["work_id"])
            # Recover associations for titles saved before edition metadata
            # carried provider keys, including works merged with Kodi or CLZ.
            state_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='streaming_state'"
            ).fetchone()
            if state_table:
                for entry in conn.execute(
                    "SELECT ids.work_id,s.payload FROM identifiers ids "
                    "JOIN works w ON w.id=ids.work_id "
                    "JOIN streaming_state s ON s.key='item:' || "
                    "(CASE WHEN w.kind='tvshow' THEN 'tv' ELSE 'movie' END) "
                    "|| ':' || ids.value "
                    f"WHERE ids.work_id IN ({slots}) AND ids.namespace='tmdb' "
                    "AND w.kind IN ('movie','tvshow') AND s.deleted=0", ids
                ):
                    payload = json.loads(entry["payload"])
                    for key in str(payload.get("services") or "").split(","):
                        if key in {
                            "netflix", "disney_plus", "prime_video",
                            "apple_tv_plus", "hbo_max", "paramount_plus"
                        }:
                            by_streaming[entry["work_id"]].add(key)
        custom_titles = {}
        if ids:
            slots = ",".join("?" for _ in ids)
            custom_titles = {
                r["work_id"]: r["custom_title"]
                for r in conn.execute(
                    "SELECT work_id,json_extract(payload,'$.custom_title') AS custom_title "
                    f"FROM enrichment WHERE work_id IN ({slots}) "
                    "AND json_type(payload,'$.custom_title')='text'", ids
                )
            }
        # Replicate only credit names, not full cast/crew payloads, so native
        # local-first advanced search can find directors and actors offline.
        searchable_people: dict[str, set[str]] = defaultdict(set)
        if ids:
            placeholders = ",".join("?" for _ in ids)
            for credit in conn.execute(
                "SELECT work_id,name_fold FROM work_person_names "
                f"WHERE work_id IN ({placeholders})", ids
            ):
                searchable_people[credit["work_id"]].add(credit["name_fold"])
            # Plain-text director fields have a role entry even when the
            # underlying import did not provide structured person records.
            for credit in conn.execute(
                "SELECT work_id,name_fold FROM work_person_roles "
                f"WHERE category='director' AND work_id IN ({placeholders})", ids
            ):
                searchable_people[credit["work_id"]].add(credit["name_fold"])
        # Manual memberships supersede imported labels for both grouping and filters.
        manual_memberships: dict[str, list[tuple[str, str]]] = defaultdict(list)
        if ids:
            slots = ",".join("?" for _ in ids)
            for membership in conn.execute(
                "SELECT ci.work_id,c.id,c.name FROM collection_items ci "
                "JOIN collections c ON c.id=ci.collection_id "
                f"WHERE c.is_manual=1 AND ci.work_id IN ({slots}) "
                "ORDER BY c.name COLLATE NOCASE", ids
            ):
                manual_memberships[membership["work_id"]].append(
                    (membership["id"], membership["name"])
                )
        series_ids = [row["id"] for row in rows if row["kind"] == "tvshow"]
        progress = cls._series_episode_progress(conn, series_ids)
        resumes = cls._latest_playback_resumes(conn, ids)
        # Series posters must also reflect a partially played, still-unwatched
        # episode, even before Kodi increments its watched-episode counter.
        series_resumes: dict[str, dict[str, Any]] = {}
        if series_ids:
            placeholders = ",".join("?" for _ in series_ids)
            episodes = conn.execute(
                "SELECT e.parent_id,e.last_played,p.position_seconds,p.total_seconds,p.updated_at"
                " FROM playback_resume p JOIN works e ON e.id=p.work_id"
                " WHERE e.kind='episode' AND e.watch_status!='watched'"
                " AND e.parent_id IN (" + placeholders + ")"
                " AND p.position_seconds>0 AND p.total_seconds>p.position_seconds"
                " ORDER BY p.updated_at DESC,p.edition_id",
                series_ids,
            )
            for episode in episodes:
                if cls._resume_superseded(dict(episode), episode["last_played"]):
                    continue
                series_resumes.setdefault(episode["parent_id"], dict(episode))
        items = []
        for row in rows:
            item = cls._apply_resume_to_summary(
                cls._summary(row), resumes.get(row["id"])
            )
            item.update(progress.get(row["id"], {}))
            item["streaming_services"] = sorted(by_streaming.get(row["id"], set()))
            item["streaming_reference"] = row["id"] in by_streaming_reference
            if title := custom_titles.get(row["id"]):
                item["provider_title"] = item["title"]
                item["custom_title"] = title
                item["title"] = title
            item["media_sources"] = by_work.get(row["id"], [])
            item["search_people"] = sorted(searchable_people.get(row["id"], set()))
            manual = manual_memberships.get(row["id"])
            if manual:
                item["collections"] = [name for _, name in manual]
                item["manual_collection_ids"] = [collection_id for collection_id, _ in manual]
                item["collection_sources"] = {name: ["internal"] for _, name in manual}
            else:
                item["collection_sources"] = collection_sources.get(row["id"], {})
            partial = series_resumes.get(row["id"])
            if partial and item["watch_status"] != "watched":
                item["watch_status"] = "in_progress"
                item["playback_updated_at"] = partial["updated_at"]
                count = item.get("episode_count") or 0
                if count:
                    fraction = partial["position_seconds"] / partial["total_seconds"]
                    item["series_resume_progress"] = min(
                        1.0, ((item.get("watched_episode_count") or 0) + fraction) / count
                    )
            items.append(item)
        return items

    @staticmethod
    def _matched_person_roles(
        conn: sqlite3.Connection,
        work_ids: list[str],
        *,
        person_name: str | None,
        person_tmdb_id: str | None,
        person_imdb_id: str | None,
    ) -> dict[str, list[str]]:
        """Extract credits for one person in a page, without N detail queries.

        Work-person identity and name matching follow the same rules as the
        indexed search. Credits without an ID are eligible only when no
        same-name credit claims an incompatible ID on this title.
        """
        if not work_ids:
            return {}
        normalized = fold(person_name.strip()) if person_name else ""
        namespace = (
            "tmdb_id"
            if person_tmdb_id is not None
            else ("imdb_id" if person_imdb_id is not None else None)
        )
        identity = person_tmdb_id if person_tmdb_id is not None else person_imdb_id
        credits: dict[str, list[dict]] = defaultdict(list)
        placeholders = ",".join("?" for _ in work_ids)
        for row in conn.execute(
            f"SELECT work_id,payload FROM records WHERE work_id IN ({placeholders})",
            work_ids,
        ):
            metadata = json.loads(row["payload"]).get("metadata") or {}
            if not isinstance(metadata, dict):
                continue
            for field in ("people", "cast"):
                members = metadata.get(field)
                if isinstance(members, list):
                    credits[row["work_id"]].extend(
                        person for person in members if isinstance(person, dict)
                    )
        for row in conn.execute(
            f"SELECT work_id,payload FROM enrichment WHERE work_id IN ({placeholders})",
            work_ids,
        ):
            members = json.loads(row["payload"]).get("people")
            if isinstance(members, list):
                credits[row["work_id"]].extend(
                    person for person in members if isinstance(person, dict)
                )

        results = {}
        for work_id, members in credits.items():
            conflict = bool(
                namespace
                and normalized
                and any(
                    fold(member.get("name", "")) == normalized
                    and str(member.get(namespace) or "") not in ("", identity)
                    for member in members
                    if isinstance(member.get("name"), str)
                )
            )
            roles = []
            for member in members:
                name = member.get("name")
                if not isinstance(name, str):
                    continue
                named = bool(normalized and fold(name.strip()) == normalized)
                if namespace:
                    known = str(member.get(namespace) or "")
                    matched = known == identity or (named and not known and not conflict)
                else:
                    matched = named
                if not matched:
                    continue
                role = member.get("role")
                if isinstance(role, str) and role.strip() and role.strip() not in roles:
                    roles.append(role.strip())
            if roles:
                results[work_id] = roles
        return results

    def ai_documents(self) -> list[dict[str, Any]]:
        """One embedding per work, including credited people and both available ratings."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT w.id,w.kind,w.title,w.plot,w.genres,w.parent_id,w.season,"
                "w.episode,w.watch_status,w.rating,w.user_rating,p.title AS series_title "
                "FROM works w LEFT JOIN works p ON p.id=w.parent_id "
                "WHERE w.kind IN ('movie','tvshow','episode') ORDER BY w.id"
            ).fetchall()
            credits: dict[str, set[tuple[str, str]]] = defaultdict(set)
            for row in conn.execute("SELECT work_id,payload FROM records"):
                metadata = json.loads(row["payload"]).get("metadata") or {}
                if not isinstance(metadata, dict):
                    continue
                for field in ("people", "cast"):
                    members = metadata.get(field)
                    if isinstance(members, list):
                        for member in members:
                            if not isinstance(member, dict):
                                continue
                            name = member.get("name")
                            if not isinstance(name, str) or not name.strip():
                                continue
                            role = str(member.get("category") or "")
                            role = credit_category(
                                role
                                if role not in ("crew", "")
                                else str(member.get("role") or role)
                            )
                            credits[row["work_id"]].add((role, name.strip()))
                directors = metadata.get("director") or ""
                if isinstance(directors, str):
                    credits[row["work_id"]].update(
                        ("director", name.strip())
                        for name in directors.split(" / ")
                        if name.strip()
                    )
            for row in conn.execute("SELECT work_id,payload FROM enrichment"):
                members = json.loads(row["payload"]).get("people") or []
                for member in members:
                    if not isinstance(member, dict):
                        continue
                    name = member.get("name")
                    if not isinstance(name, str) or not name.strip():
                        continue
                    role = str(member.get("category") or "")
                    role = credit_category(
                        role if role not in ("crew", "") else str(member.get("role") or role)
                    )
                    credits[row["work_id"]].add((role, name.strip()))

        result = []
        labels = {
            "cast": "Acteurs",
            "director": "Réalisateurs",
            "composer": "Compositeurs",
            "writer": "Scénaristes",
        }
        for row in rows:
            series = row["series_title"] or ""
            season, episode = row["season"], row["episode"]
            label = (
                f"{series} S{season:02d}E{episode:02d} {row['title']}"
                if row["kind"] == "episode" and season is not None and episode is not None
                else row["title"]
            )
            genres = ", ".join(json.loads(row["genres"] or "[]"))
            plot = (row["plot"] or "")[:5000]
            roles = sorted(credits.get(row["id"], set()), key=lambda item: (item[0], fold(item[1])))
            grouped: dict[str, list[str]] = defaultdict(list)
            for role, name in roles:
                if role in labels:
                    grouped[role].append(name)
            details = [
                f"{labels[role]}: {', '.join(grouped[role][:30])}"
                for role in labels
                if grouped[role]
            ]
            if row["rating"] is not None:
                details.append(f"Note générale: {row['rating']}/10")
            if row["user_rating"] is not None:
                details.append(f"Note personnelle: {row['user_rating']}/10")
            text = f"{label}. Genres: {genres}. Synopsis: {plot}"
            if details:
                text += ". " + ". ".join(details)
            result.append(
                {
                    "id": row["id"],
                    "kind": row["kind"],
                    "parent_id": row["parent_id"],
                    "title": row["title"],
                    "series_title": series,
                    "season": season,
                    "episode": episode,
                    "watch_status": row["watch_status"],
                    "plot": plot,
                    "rating": row["rating"],
                    "user_rating": row["user_rating"],
                    "credits": roles,
                    "text": text.strip(),
                }
            )
        return result

    def ai_person_ids(self, person_name: str | None, person_role: str | None) -> set[str]:
        """SQL-indexed lookup for exact credited person and/or function."""
        if not person_name and not person_role:
            return set()
        conditions = []
        params = []
        if person_name:
            conditions.append("name_fold=?")
            params.append(fold(person_name.strip()))
        if person_role:
            conditions.append("category=?")
            params.append(person_role)
        with self.connect() as conn:
            return {
                row[0]
                for row in conn.execute(
                    "SELECT work_id FROM work_person_roles WHERE " + " AND ".join(conditions),
                    params,
                )
            }

    def ai_lexical_hits(self, text: str, limit: int = 200) -> list[str]:
        """FTS5 indexes individual episode plots as well as films and series."""
        words = re.findall(r"\w+", text, flags=re.UNICODE)[:10]
        if not words:
            return []
        expression = " AND ".join('"' + word.replace('"', '""') + '"*' for word in words)
        with self.connect() as conn:
            return [
                row["work_id"]
                for row in conn.execute(
                    "SELECT work_id FROM works_fts WHERE works_fts MATCH ? "
                    "ORDER BY bm25(works_fts) LIMIT ?",
                    (expression, limit),
                )
            ]

    def media(
        self,
        *,
        q: str = "",
        deep_search: bool = False,
        person_tmdb_id: str | None = None,
        person_imdb_id: str | None = None,
        person_name: str | None = None,
        person_role: str | None = None,
        kind: str | None = None,
        watch_status: str | list[str] | None = None,
        genre: str | list[str] | None = None,
        format: str | list[str] | None = None,
        collection: str | None = None,
        collection_id: str | None = None,
        source_type: str | list[str] | None = None,
        streaming_mode: str = "all",
        streaming_service: str | list[str] | None = None,
        include_streaming_personal: bool = True,
        source_id: str | None = None,
        parent_id: str | None = None,
        season: int | None = None,
        year: int | None = None,
        year_min: int | None = None,
        year_max: int | None = None,
        rating_min: float | None = None,
        rating_max: float | None = None,
        user_rating_min: float | None = None,
        user_rating_max: float | None = None,
        rating_gt: float | None = None,
        rating_lt: float | None = None,
        user_rating_gt: float | None = None,
        user_rating_lt: float | None = None,
        ids: list[str] | None = None,
        recent_days: int | None = None,
        sort: str = "date_added",
        order: str = "desc",
        limit: int = 60,
        offset: int = 0,
        fast_scroll_target: str | None = None,
    ) -> dict[str, Any]:
        clauses, params = [], []
        # By default, the public catalogue displays works, not their
        # constituent episodes. Explicit episode/parent queries remain available.
        if kind is None and parent_id is None:
            clauses.append("w.kind IN ('movie','tvshow')")
        if ids is not None:
            if len(ids) > 500:
                raise ValueError("Too many selected media IDs.")
            if not ids:
                clauses.append("0=1")
            else:
                clauses.append("w.id IN (" + ",".join("?" for _ in ids) + ")")
                params.extend(ids)
        # Most Kodi cast credits have a name but no TMDB/IMDb identifier.
        # Match known IDs first, then the same normalized credit name only
        # where there is no conflicting identifier for that named credit.
        # A dedicated index keeps this predictable for large local catalogues.
        if person_tmdb_id is not None or person_imdb_id is not None:
            namespace = "tmdb" if person_tmdb_id is not None else "imdb"
            identity = person_tmdb_id if person_tmdb_id is not None else person_imdb_id
            if person_name and person_name.strip():
                normalized = fold(person_name.strip())
                identity_column = "tmdb_id" if namespace == "tmdb" else "imdb_id"
                clauses.append(
                    "(w.id IN (SELECT work_id FROM work_person_ids"
                    " WHERE namespace=? AND person_id=?)"
                    " OR w.id IN (SELECT p.work_id FROM work_person_names p"
                    " WHERE p.name_fold=? AND (p." + identity_column + "=?"
                    " OR (p." + identity_column + "=''"
                    " AND NOT EXISTS (SELECT 1 FROM work_person_names other"
                    " WHERE other.work_id=p.work_id AND other.name_fold=p.name_fold"
                    " AND other." + identity_column + "<>'')))))"
                )
                params.extend((namespace, identity, normalized, identity))
            else:
                clauses.append(
                    "w.id IN (SELECT work_id FROM work_person_ids "
                    "WHERE namespace=? AND person_id=?)"
                )
                params.extend((namespace, identity))
        elif person_name and person_name.strip():
            # Name-only cast searches should not match unrelated plot/title text.
            clauses.append("w.id IN (SELECT work_id FROM work_person_names WHERE name_fold=?)")
            params.append(fold(person_name.strip()))
        if person_role:
            if person_role not in ("cast", "director", "composer", "writer"):
                raise ValueError("Invalid credit role.")
            clauses.append(
                "w.id IN (SELECT work_id FROM work_person_roles WHERE category=?"
                + (" AND name_fold=?" if person_name else "")
                + ")"
            )
            params.append(person_role)
            if person_name:
                params.append(fold(person_name.strip()))
        words = re.findall(r"\w+", q, flags=re.UNICODE)
        if words:
            index = "works_fts" if deep_search else "works_title_fts"
            full_name = fold(q.strip().strip('"')) if deep_search and len(words) > 1 else ""
            # On an advanced name search, prefer exact credits from the
            # normalized person index. A film with "John" in a title and
            # "Williams" in a plot must not be treated as a John Williams film.
            matching_credit = False
            if full_name and not (person_name or person_tmdb_id or person_imdb_id):
                with self.connect() as conn:
                    matching_credit = (
                        conn.execute(
                            "SELECT 1 FROM work_person_names WHERE name_fold=? LIMIT 1",
                            (full_name,),
                        ).fetchone()
                        is not None
                    )
            if matching_credit:
                clauses.append("w.id IN (SELECT work_id FROM work_person_names WHERE name_fold=?)")
                params.append(full_name)
                person_name = q.strip().strip('"')
            else:
                clauses.append(f"w.id IN (SELECT work_id FROM {index} WHERE {index} MATCH ?)")
                # Multiword proper names (e.g. "John Williams") must stay
                # together instead of accidentally matching one token in the
                # title and another in the plot. Other keyword searches
                # intentionally keep flexible AND semantics: "équipe cité"
                # must find a synopsis saying "équipe découvre une cité".
                is_proper_name = (
                    deep_search and len(words) > 1 and all(word[0].isupper() for word in words)
                )
                if is_proper_name:
                    params.append('"' + " ".join(words).replace('"', '""') + '"')
                else:
                    params.append(
                        " AND ".join('"' + word.replace('"', '""') + '"*' for word in words)
                    )
        # A resume bookmark lives separately from imported Kodi snapshots.
        # Apply that effective state to watched filters, not just the poster UI.
        active_playback = (
            "(EXISTS(SELECT 1 FROM playback_resume p WHERE p.work_id=w.id"
            " AND p.updated_at=(SELECT MAX(p2.updated_at) FROM playback_resume p2"
            " WHERE p2.work_id=w.id)"
            " AND p.position_seconds>0 AND p.position_seconds<p.total_seconds)"
            " OR (w.kind='tvshow' AND EXISTS("
            " SELECT 1 FROM playback_resume p JOIN works e ON e.id=p.work_id"
            " WHERE e.parent_id=w.id AND e.kind='episode'"
            " AND e.watch_status!='watched' AND p.position_seconds>0"
            " AND p.position_seconds<p.total_seconds)))"
        )
        # OR inside each multi-select facet; AND between distinct facets.
        # Keep accepting scalar values for legacy callers and synchronizers.
        for name, value in (("kind", kind), ("parent_id", parent_id),
                            ("season", season), ("year", year)):
            if value is not None:
                clauses.append(f"w.{name}=?")
                params.append(value)

        statuses = [watch_status] if isinstance(watch_status, str) else (watch_status or [])
        if len(statuses) > 4 or any(s not in {"watched", "unwatched", "in_progress", "unknown"} for s in statuses):
            raise ValueError("Invalid watch statuses.")
        conditions = []
        for value in dict.fromkeys(statuses):
            if value == "in_progress":
                conditions.append(
                    "(w.watch_status='in_progress' OR "
                    "(w.watch_status!='watched' AND " + active_playback + "))"
                )
            elif value == "unwatched":
                conditions.append(
                    "(w.watch_status='unwatched' AND NOT " + active_playback + ")"
                )
            else:
                conditions.append("w.watch_status=?")
                params.append(value)
        if conditions:
            clauses.append("(" + " OR ".join(conditions) + ")")

        if collection_id is not None:
            if collection_id == "uncategorized":
                clauses.append("NOT EXISTS(SELECT 1 FROM collection_items ci WHERE ci.work_id=w.id)")
            else:
                clauses.append(
                    "EXISTS(SELECT 1 FROM collection_items ci "
                    "JOIN collections c ON c.id=ci.collection_id "
                    "WHERE ci.work_id=w.id AND ci.collection_id=? "
                    "AND (c.is_manual=1 OR NOT EXISTS("
                    "SELECT 1 FROM collection_items manual_ci "
                    "JOIN collections manual_c ON manual_c.id=manual_ci.collection_id "
                    "WHERE manual_ci.work_id=w.id AND manual_c.is_manual=1)))"
                )
                params.append(collection_id)
        for name, selected in (
            ("genres", genre),
            ("collections", collection),
            ("source_types", source_type),
        ):
            values = [selected] if isinstance(selected, str) else (selected or [])
            if (len(values) > 40 or any(not isinstance(v, str) or
                    not 1 <= len(v.strip()) <= 200 for v in values)):
                raise ValueError("Invalid metadata filters.")
            values = list(dict.fromkeys(values))
            if values:
                placeholders = ",".join("?" for _ in values)
                if name == "collections":
                    clauses.append(
                        "EXISTS(SELECT 1 FROM collection_items ci "
                        "JOIN collections c ON c.id=ci.collection_id "
                        f"WHERE ci.work_id=w.id AND c.name COLLATE NOCASE IN ({placeholders}) "
                        "AND (c.is_manual=1 OR NOT EXISTS("
                        "SELECT 1 FROM collection_items mi JOIN collections mc "
                        "ON mc.id=mi.collection_id WHERE mi.work_id=w.id "
                        "AND mc.is_manual=1)))"
                    )
                else:
                    clauses.append(
                        f"EXISTS(SELECT 1 FROM json_each(w.{name}) "
                        f"WHERE value COLLATE NOCASE IN ({placeholders}))"
                    )
                params.extend(values)
        # Main-grid visibility is opt-in filtering. The default True keeps
        # raw /media, full-catalogue replication and backups lossless.
        # Only works consisting exclusively of Streaming reference editions
        # are eligible for hiding; physical/Kodi and ordinary internal titles
        # must never disappear because the same TMDB work was tracked.
        if not include_streaming_personal and ids is None and parent_id is None:
            clauses.append(
                "("
                "NOT EXISTS(SELECT 1 FROM records sr WHERE sr.work_id=w.id "
                "AND json_extract(sr.payload,'$.metadata.streaming_reference')=1)"
                " OR EXISTS(SELECT 1 FROM records other WHERE other.work_id=w.id "
                "AND coalesce(json_extract(other.payload,'$.metadata.streaming_reference'),0)<>1)"
                " OR EXISTS(SELECT 1 FROM list_items li WHERE li.work_id=w.id)"
                " OR EXISTS(SELECT 1 FROM collection_items ci "
                "JOIN collections c ON c.id=ci.collection_id "
                "WHERE ci.work_id=w.id AND c.is_manual=1)"
                " OR EXISTS(SELECT 1 FROM identifiers si "
                "JOIN streaming_state st ON st.key='item:'||"
                "(CASE WHEN w.kind='tvshow' THEN 'tv' ELSE 'movie' END)"
                "||':'||si.value "
                "WHERE si.work_id=w.id AND si.namespace='tmdb' AND st.deleted=0 "
                "AND json_extract(st.payload,'$.status') IN ('saved','pending') "
                "AND coalesce(json_extract(st.payload,'$.liked'),'true')<>'false')"
                ")"
            )
        if streaming_mode not in {"all", "selected", "none"}:
            raise ValueError("Invalid streaming catalogue filter.")
        if streaming_mode != "all":
            allowed_services = {
                "netflix", "disney_plus", "prime_video", "apple_tv_plus",
                "hbo_max", "paramount_plus", "crunchyroll", "rakuten_viki", "mubi",
            }
            selected_services = ([streaming_service]
                                 if isinstance(streaming_service, str)
                                 else streaming_service or [])
            if len(selected_services) > len(allowed_services) or any(
                service not in allowed_services for service in selected_services
            ):
                raise ValueError("Invalid streaming service.")
            selected_services = list(dict.fromkeys(selected_services))
            # A canonical internal edition retains service keys even if its
            # original item: row's work_id has been merged into Kodi/CLZ.
            # Historical catalogues may still only have the TMDB-indexed
            # Streaming journal, so consult both representations.
            if streaming_mode == "selected":
                if not selected_services:
                    clauses.append("0=1")
                else:
                    places = ",".join("?" for _ in selected_services)
                    edition_match = (
                        "EXISTS(SELECT 1 FROM records sr,"
                        " json_each(sr.payload,'$.metadata.streaming_services') sp "
                        "WHERE sr.work_id=w.id AND sp.type='text' "
                        f"AND sp.value IN ({places}))"
                    )
                    journal_conditions = " OR ".join(
                        "instr(','||coalesce(json_extract(st.payload,'$.services'),'')"
                        "||',',','||?||',')>0"
                        for _ in selected_services
                    )
                    journal_match = (
                        "EXISTS(SELECT 1 FROM identifiers si "
                        "JOIN streaming_state st ON st.key='item:'||"
                        "(CASE WHEN w.kind='tvshow' THEN 'tv' ELSE 'movie' END)"
                        "||':'||si.value WHERE si.work_id=w.id "
                        "AND si.namespace='tmdb' AND st.deleted=0 "
                        f"AND ({journal_conditions}))"
                    )
                    clauses.append("(" + edition_match + " OR " + journal_match + ")")
                    params.extend(selected_services)
                    params.extend(selected_services)
            else:
                edition_match = (
                    "EXISTS(SELECT 1 FROM records sr,"
                    " json_each(sr.payload,'$.metadata.streaming_services') sp "
                    "WHERE sr.work_id=w.id AND sp.type='text' AND sp.value<>'')"
                )
                journal_match = (
                    "EXISTS(SELECT 1 FROM identifiers si "
                    "JOIN streaming_state st ON st.key='item:'||"
                    "(CASE WHEN w.kind='tvshow' THEN 'tv' ELSE 'movie' END)"
                    "||':'||si.value WHERE si.work_id=w.id "
                    "AND si.namespace='tmdb' AND st.deleted=0 "
                    "AND coalesce(json_extract(st.payload,'$.services'),'')<>'')"
                )
                clauses.append("NOT (" + edition_match + " OR " + journal_match + ")")
        if year_min is not None:
            clauses.append("w.year>=?")
            params.append(year_min)
        if year_max is not None:
            clauses.append("w.year<=?")
            params.append(year_max)
        # Inclusive score ranges. Unrated (NULL) entries only disappear when
        # either bound is supplied, never for an untouched [0,10] control.
        for lower, upper, column in (
            (rating_min, rating_max, "rating"),
            (user_rating_min, user_rating_max, "user_rating"),
        ):
            for value in (lower, upper):
                if value is not None and (not math.isfinite(value) or not 0 <= value <= 10):
                    raise ValueError("Rating bounds must be between 0 and 10.")
            if lower is not None and upper is not None and lower > upper:
                raise ValueError("Rating minimum cannot exceed maximum.")
            if lower is not None:
                clauses.append(f"w.{column}>=?")
                params.append(lower)
            if upper is not None:
                clauses.append(f"w.{column}<=?")
                params.append(upper)
        # Strict thresholds intentionally exclude unrated media (NULL).
        for value, column, operator in (
            (rating_gt, "rating", ">"), (rating_lt, "rating", "<"),
            (user_rating_gt, "user_rating", ">"), (user_rating_lt, "user_rating", "<"),
        ):
            if value is not None:
                if not math.isfinite(value) or not 0 <= value <= 10:
                    raise ValueError("Rating threshold must be between 0 and 10.")
                clauses.append(f"w.{column}{operator}?")
                params.append(value)
        requested_formats = [format] if isinstance(format, str) else (format or [])
        if len(requested_formats) > 20 or any(
            not isinstance(label, str) or not 1 <= len(label.strip()) <= 120
            for label in requested_formats
        ):
            raise ValueError("Invalid format filters.")
        # The internal catalog stores the explicit Ultra HD disc name; older
        # imported snapshots may use one of its legacy labels. Keep their
        # filter identity separate from 4K video resolution.
        uhd_disc_aliases = (
            "Blu-ray 4K", "4K UHD", "4K Ultra HD Blu-ray", "4K Blu-ray",
            "UHD Blu-ray", "Ultra HD Blu-ray", "BluRay 4K", "4K BluRay",
            "UHD BluRay", "4K Ultra HD BluRay", "Ultra HD BluRay",
            "4K Ultra HD Blu Ray", "Ultra HD Blu Ray",
        )
        uhd_disc_keys = {value.casefold() for value in uhd_disc_aliases}
        for label in dict.fromkeys(
            "Blu-ray 4K" if value.strip().casefold() in uhd_disc_keys
            else canonical_format(value)
            for value in requested_formats
        ):
            aliases = uhd_disc_aliases if label == "Blu-ray 4K" else (label,)
            placeholders = ",".join("?" for _ in aliases)
            clauses.append(
                f"EXISTS(SELECT 1 FROM json_each(w.formats) "
                f"WHERE value COLLATE NOCASE IN ({placeholders}))"
            )
            params.extend(aliases)
        if source_id:
            clauses.append("EXISTS(SELECT 1 FROM records r WHERE r.work_id=w.id AND r.source_id=?)")
            params.append(source_id)
        if recent_days:
            clauses.append("w.date_added>=?")
            params.append(
                (datetime.now(UTC) - timedelta(days=recent_days)).isoformat(timespec="seconds")[:19]
            )
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        fields = {
            "title": "sort_title",
            "original_title": "original_title",
            "date_added": "date_added",
            "year": "year",
            "rating": "rating",
            "user_rating": "user_rating",
            "popularity": "popularity",
            "last_played": "last_played",
            "date_modified": "date_modified",
            "membership_added": "membership_added",
            "position": "id",
            "episode": "episode",
        }
        if (
            sort not in fields
            or order not in ("asc", "desc")
            or not 1 <= limit <= 200
            or offset < 0
        ):
            raise ValueError("Invalid pagination or sort option.")
        # The original title is not always populated: retain the localized
        # title as fallback while ordering case-insensitively.
        # Untouched works sort by their addition date.
        sort_expression = (
            "COALESCE(NULLIF(w.original_title, ''), w.title) COLLATE NOCASE"
            if sort == "original_title"
            else "COALESCE(w.date_modified, w.date_added)" if sort == "date_modified"
            else f"w.{fields[sort]}"
        )
        sort_params = ()
        if sort == "membership_added":
            sort_expression = (
                "(SELECT julianday(ci.added_at) FROM collection_items ci "
                "WHERE ci.work_id=w.id AND ci.collection_id=?)"
            )
            sort_params = (collection_id, collection_id)
        if sort == "position":
            sort_expression = "(SELECT ci.position FROM collection_items ci WHERE ci.work_id=w.id AND ci.collection_id=?)"
            sort_params = (collection_id, collection_id)
        with self.connect() as conn:
            conn.execute("BEGIN")  # count and page see the same snapshot
            total = conn.execute("SELECT COUNT(*) FROM works w" + where, params).fetchone()[0]
            rows = conn.execute(
                "SELECT w.* FROM works w"
                + where
                + f" ORDER BY ({sort_expression}) IS NULL,{sort_expression} {order},w.id ASC LIMIT ? OFFSET ?",
                (*params, *sort_params, limit, offset),
            ).fetchall()
            items = self._summaries_with_sources(conn, rows)
            # An iOS alphabet jump must use the same sort_title as the actual
            # ORDER BY, not the first letter of the displayed title. Kodi
            # providers may supply a distinct sort title (e.g. moved articles).
            # Count matching rows before the requested section using the same
            # filter and SQL collation; avoid a non-monotonic client binary search.
            target_offset = None
            if fast_scroll_target and sort in ("title", "original_title"):
                target_key = fold(fast_scroll_target.strip())
                if order == "desc" and len(target_key) == 1 and "a" <= target_key <= "z":
                    # Descending wants the FIRST entry whose initial is the
                    # requested letter, not the entry after that letter's block.
                    # All preceding titles start at or beyond the NEXT letter.
                    target_key = chr(ord(target_key) + 1)
                    comparison = ">="
                else:
                    comparison = "<" if order == "asc" else ">"
                target_where = where + (" AND " if where else " WHERE ")
                target_where += f"({sort_expression}) {comparison} ?"
                preceding = conn.execute(
                    "SELECT COUNT(*) FROM works w" + target_where,
                    (*params, target_key),
                ).fetchone()[0]
                target_offset = min(preceding, max(0, total - 1))
            if person_name or person_tmdb_id or person_imdb_id:
                roles = self._matched_person_roles(
                    conn,
                    [row["id"] for row in rows],
                    person_name=person_name,
                    person_tmdb_id=person_tmdb_id,
                    person_imdb_id=person_imdb_id,
                )
                for item in items:
                    item["matched_roles"] = roles.get(item["id"], [])
            return {
                "items": items,
                "total": total,
                "limit": limit,
                "offset": offset,
                "has_more": offset + len(rows) < total,
                **({"target_offset": target_offset} if target_offset is not None else {}),
            }

    @staticmethod
    def _legacy_clz_single_season_record(conn: sqlite3.Connection, parent_id: str):
        """Select only an unnumbered CLZ series disc with no competing disc.

        Old importer versions discarded the physical season for single-season
        series such as Hawkeye. We do not infer from a title or a barcode: this
        candidate is repaired only after a verified TMDB single-season lookup.
        """
        from .internal_catalog import is_multi_season_boxset

        show = conn.execute("SELECT title,kind FROM works WHERE id=?", (parent_id,)).fetchone()
        if not show or show["kind"] != "tvshow":
            return None
        editions = conn.execute(
            "SELECT r.id,r.payload FROM records r JOIN sources s ON s.id=r.source_id "
            "WHERE r.work_id=? AND s.type='clz'", (parent_id,)
        ).fetchall()
        if len(editions) != 1:
            return None
        record = editions[0]
        payload = json.loads(record["payload"])
        metadata = payload.get("metadata") or {}
        if not isinstance(metadata, dict) or metadata.get("physical_season") is not None:
            return None
        series = metadata.get("series_title")
        if not isinstance(series, str) or not series.strip():
            return None
        # The export must explicitly identify a TV series; never attach an
        # unrelated film with an identical title to this physical season.
        if payload.get("kind") != "tvshow" or fold(series) != fold(show["title"]):
            return None
        if is_multi_season_boxset(metadata.get("physical_title") or payload.get("title") or ""):
            return None
        return record, payload, metadata

    def has_legacy_clz_single_season(self, parent_id: str) -> bool:
        with self.connect() as conn:
            return self._legacy_clz_single_season_record(conn, parent_id) is not None

    def repair_legacy_clz_single_season(
        self, parent_id: str, episode_count: int | None = None,
    ) -> bool:
        """Persist a season-1 tag only after the caller verifies TMDB cardinality."""
        with self.connect() as conn:
            candidate = self._legacy_clz_single_season_record(conn, parent_id)
            if candidate is None:
                return False
            record, payload, metadata = candidate
            updated = dict(metadata)
            updated["physical_season"] = 1
            updated["physical_title"] = payload.get("title")
            updated["physical_episode_count"] = max(
                int(metadata.get("physical_episode_count") or 0),
                episode_count if isinstance(episode_count, int) and episode_count >= 0 else 0,
            )
            updated["physical_year"] = metadata.get("physical_year") or payload.get("year")
            payload["metadata"] = updated
            conn.execute("UPDATE records SET payload=? WHERE id=?",
                         (encode(payload), record["id"]))
            return True

    def seasons(self, parent_id: str) -> list[dict[str, Any]] | None:
        """Combine imported Kodi episodes with individually owned CLZ seasons."""
        with self.connect() as conn:
            show = conn.execute("SELECT kind FROM works WHERE id=?", (parent_id,)).fetchone()
            if not show or show["kind"] != "tvshow":
                return None
            rows = conn.execute(
                "SELECT season,COUNT(*) AS episode_count,"
                " SUM(CASE WHEN watch_status='watched' THEN 1 ELSE 0 END) AS watched_count"
                " FROM works WHERE kind='episode' AND parent_id=? AND season IS NOT NULL"
                " GROUP BY season ORDER BY season",
                (parent_id,),
            ).fetchall()
            index = {
                row["season"]: {
                    **dict(row), "owned_physical": False,
                    "physical_edition_count": 0, "physical_formats": [],
                    "physical_title": None, "physical_year": None,
                     "physical_episode_count": 0,
                }
                for row in rows
            }
            physical_posters = set()
            for row in conn.execute(
                "SELECT r.payload,s.type FROM records r JOIN sources s ON s.id=r.source_id "
                "WHERE r.work_id=? AND s.type IN ('clz','internal')", (parent_id,),
            ):
                payload = json.loads(row["payload"])
                metadata = payload.get("metadata") or {}
                number = metadata.get("physical_season")
                if not isinstance(number, int) or isinstance(number, bool) or not 0 <= number <= 10000:
                    continue
                season = index.setdefault(number, {
                    "season": number, "episode_count": 0, "watched_count": 0,
                    "owned_physical": False, "physical_edition_count": 0,
                    "physical_formats": [], "physical_title": None, "physical_year": None,
                     "physical_episode_count": 0,
                })
                season["owned_physical"] = True
                season["physical_edition_count"] += 1
                season["physical_episode_count"] = max(
                    season["physical_episode_count"],
                    metadata.get("physical_episode_count") or 0,
                )
                season["physical_formats"] = sorted(set(
                    season["physical_formats"] + payload.get("formats", [])
                ))
                season["physical_title"] = season["physical_title"] or metadata.get("physical_title")
                season["physical_year"] = season["physical_year"] or metadata.get("physical_year")
                if (row["type"] == "clz" and payload.get("poster")) or (
                    row["type"] == "internal"
                    and isinstance(metadata.get("season_poster_path"), str)
                    and re.fullmatch(r"/[A-Za-z0-9_.-]{1,150}", metadata["season_poster_path"])
                ):
                    physical_posters.add(number)
            cached = conn.execute(
                "SELECT payload FROM enrichment WHERE work_id=?", (parent_id,)
            ).fetchone()
            posters = json.loads(cached["payload"]).get("season_posters", {}) if cached else {}
            for number, season in index.items():
                season["poster"] = (
                    f"/api/v1/media/{parent_id}/seasons/{number}/poster"
                    if number in physical_posters or isinstance(posters, dict) and posters.get(str(number))
                    else None
                )
            return [index[number] for number in sorted(index)]


    def cached_season_guide(self, parent_id: str, season: int) -> list[dict] | None:
        """Return previously fetched TMDB metadata, without creating Kodi episodes."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT e.payload FROM enrichment e JOIN works w ON w.id=e.work_id "
                "WHERE w.id=? AND w.kind='tvshow'", (parent_id,)
            ).fetchone()
            if not row:
                return None
            guides = json.loads(row["payload"]).get("season_guides") or {}
            value = guides.get(str(season)) if isinstance(guides, dict) else None
            return value if isinstance(value, list) else None

    def save_season_guide(self, parent_id: str, season: int, episodes: list[dict]) -> bool:
        """Cache reference-only episodes in the enrichment record, not in works."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            show = conn.execute(
                "SELECT kind FROM works WHERE id=?", (parent_id,)
            ).fetchone()
            if not show or show["kind"] != "tvshow":
                return False
            existing = conn.execute(
                "SELECT payload FROM enrichment WHERE work_id=?", (parent_id,)
            ).fetchone()
            payload = json.loads(existing["payload"]) if existing else {}
            guides = payload.get("season_guides")
            guides = dict(guides) if isinstance(guides, dict) else {}
            guides[str(season)] = episodes
            payload["season_guides"] = guides
            conn.execute(
                "INSERT INTO enrichment VALUES(?,?,?) ON CONFLICT(work_id) "
                "DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at",
                (parent_id, encode(payload), now())
            )
        return True

    def set_episode_watch_status(
        self,
        parent_id: str,
        watched: bool,
        season: int | None = None,
        up_to_episode: int | None = None,
    ) -> dict[str, Any] | None:
        """Change all episodes, one season, or episodes through an inclusive cutoff.

        An episode cutoff never affects another season or later episodes.
        Only changed effective watch states receive local overrides.
        """
        if up_to_episode is not None and season is None:
            raise ValueError("A season is required when selecting an episode cutoff.")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            show = conn.execute("SELECT kind FROM works WHERE id=?", (parent_id,)).fetchone()
            if not show or show["kind"] != "tvshow":
                return None
            condition = " AND season=?" if season is not None else ""
            params: tuple[Any, ...] = (parent_id, season) if season is not None else (parent_id,)
            if up_to_episode is not None:
                condition += " AND episode<=?"
                params += (up_to_episode,)
            rows = conn.execute(
                "SELECT id,watch_status FROM works "
                "WHERE kind='episode' AND parent_id=?" + condition + " ORDER BY season,episode,id",
                params,
            ).fetchall()
            changed_ids = [
                row["id"] for row in rows if (row["watch_status"] == "watched") != watched
            ]
            for episode_id in changed_ids:
                conn.execute(
                    "INSERT INTO personal(work_id,watched,watched_at) VALUES(?,?,?) "
                    "ON CONFLICT(work_id) DO UPDATE SET watched=excluded.watched,"
                    "watched_at=excluded.watched_at",
                    (episode_id, int(watched),
                     datetime.now(UTC).isoformat(timespec="milliseconds")),
                )
                self._rebuild(conn, episode_id)
            self._touch(conn, changed_ids)
        return {
            "total": len(rows),
            "updated": len(changed_ids),
            "ids": changed_ids,
            "watched": watched,
            "season": season,
            "up_to_episode": up_to_episode,
        }

    def season_poster(self, parent_id: str, season: int) -> list[str]:
        """Use the CLZ physical season cover, then cached TMDB artwork."""
        if season < 0 or season > 10000:
            return []
        with self.connect() as conn:
            candidates = []
            for row in conn.execute(
                "SELECT r.payload,s.type FROM records r JOIN sources s ON s.id=r.source_id "
                "JOIN works w ON w.id=r.work_id "
                "WHERE w.id=? AND w.kind='tvshow' AND s.type IN ('clz','internal')",
                (parent_id,),
            ):
                payload = json.loads(row["payload"])
                metadata = payload.get("metadata") or {}
                if metadata.get("physical_season") != season:
                    continue
                if row["type"] == "clz":
                    candidates.extend(payload.get("poster") or [])
                elif row["type"] == "internal":
                    path = metadata.get("season_poster_path")
                    if isinstance(path, str) and re.fullmatch(r"/[A-Za-z0-9_.-]{1,150}", path):
                        candidates.append("https://image.tmdb.org/t/p/w342" + path)
            row = conn.execute(
                "SELECT e.payload FROM enrichment e JOIN works w ON w.id=e.work_id"
                " WHERE w.id=? AND w.kind='tvshow'", (parent_id,),
            ).fetchone()
            if row:
                posters = json.loads(row["payload"]).get("season_posters", {})
                candidate = posters.get(str(season)) if isinstance(posters, dict) else None
                if isinstance(candidate, str) and re.fullmatch(
                    r"https://image\.tmdb\.org/t/p/w342/[A-Za-z0-9_.-]+", candidate
                ):
                    candidates.append(candidate)
            return list(dict.fromkeys(candidates))


    def save_playback_resume(
        self, work_id: str, edition_id: str, position: float,
        total: float, updated_at: str
    ) -> dict[str, Any] | None:
        """Monotonic last-write-wins by client UTC timestamp, per edition.

        A delayed offline retry cannot overwrite a more recently recorded
        resume on this server. Never mutate the imported Kodi record payload.
        """
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            match = conn.execute(
                "SELECT 1 FROM records WHERE id=? AND work_id=?",
                (edition_id, work_id),
            ).fetchone()
            if not match:
                return None
            conn.execute(
                "INSERT INTO playback_resume(work_id,edition_id,position_seconds,total_seconds,updated_at)"
                " VALUES(?,?,?,?,?) ON CONFLICT(work_id,edition_id) DO UPDATE SET"
                " position_seconds=excluded.position_seconds,"
                " total_seconds=excluded.total_seconds,updated_at=excluded.updated_at"
                " WHERE excluded.updated_at >= playback_resume.updated_at",
                (work_id, edition_id, position, total, updated_at),
            )
            row = conn.execute(
                "SELECT edition_id,position_seconds,total_seconds,updated_at"
                " FROM playback_resume WHERE work_id=? AND edition_id=?",
                (work_id, edition_id),
            ).fetchone()
            return dict(row) if row else None

    def detail(self, work_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            conn.execute("BEGIN")
            return self._detail_in_transaction(conn, work_id)

    @staticmethod
    def _detail_revisions_in_transaction(
        conn: sqlite3.Connection, work_ids: list[str]
    ) -> dict[str, str]:
        """Fingerprint the inputs to rich details, not the personal modification date.

        Use bulk indexed reads instead of assembling cast, trailers and editions
        for every cached work. Stable ordering and JSON canonicalization make
        identical source reimports compare equal. Summary fields are included
        except date_modified; a changed edition, enrichment or override is
        detected even when the work's public summary is otherwise identical.
        Personal state and public metrics are replicated separately.
        """
        hashes: dict[str, Any] = {}
        def add(work_id: str, section: str, values: Any) -> None:
            digest = hashes.get(work_id)
            if digest is not None:
                digest.update(json.dumps([section, values], sort_keys=True,
                    ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"))
                digest.update(b"\\n")

        for start in range(0, len(work_ids), 500):
            chunk = work_ids[start:start + 500]
            if not chunk:
                continue
            slots = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT * FROM works WHERE id IN ({slots}) ORDER BY id", chunk
            ):
                value = dict(row)
                work_id = value.pop("id")
                # These are summary/personal fields, synchronized independently.
                # Explicit personal overrides and edition resumes are below.
                for field in ("date_modified", "date_added", "last_played",
                              "watch_status", "play_count", "resume_seconds",
                              "total_seconds", "user_rating", "rating", "popularity",
                              "search_text", "sort_title"):
                    value.pop(field, None)
                hashes[work_id] = hashlib.sha256(b"hmc-rich-detail-v2\\0")
                add(work_id, "work", value)
            queries = (
                ("records", "SELECT r.work_id,r.id,r.source_id,r.external_key,r.payload,"
                 "s.name,s.type FROM records r JOIN sources s ON s.id=r.source_id "
                 f"WHERE r.work_id IN ({slots}) ORDER BY r.work_id,r.id"),
                ("identifiers", "SELECT work_id,namespace,value FROM identifiers "
                 f"WHERE work_id IN ({slots}) ORDER BY work_id,namespace,value"),
                ("enrichment", "SELECT work_id,payload,updated_at FROM enrichment "
                 f"WHERE work_id IN ({slots}) ORDER BY work_id"),
                ("lists", "SELECT i.work_id,l.id,l.name,l.description FROM list_items i "
                 "JOIN lists l ON l.id=i.list_id "
                 f"WHERE i.work_id IN ({slots}) ORDER BY i.work_id,l.id"),
            )
            for section, query in queries:
                for row in conn.execute(query, chunk):
                    value = dict(row)
                    work_id = value.pop("work_id")
                    if "payload" in value:
                        payload = json.loads(value["payload"])
                        if section == "records":
                            for key in ("watched", "play_count", "resume_seconds",
                                        "total_seconds", "last_played", "user_rating", "rating"):
                                payload.pop(key, None)
                            metadata = payload.get("metadata") or {}
                            metadata.pop("watched_episodes", None)
                            metadata.pop("tmdb_popularity", None)
                        elif section == "enrichment":
                            for key in ("tmdb_rating", "tmdb_rating_refreshed_at", "tmdb_popularity"):
                                payload.pop(key, None)
                            if not payload:
                                continue
                        value["payload"] = payload
                    add(work_id, section, value)
        return {key: value.hexdigest() for key, value in hashes.items()}

    @classmethod
    def _detail_personal_states_in_transaction(
        cls, conn: sqlite3.Connection, work_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Replicate mutable personal/edition fields without downloading credits.

        Use the same resume precedence as the full detail serializer. The
        manifest is read in the very same transaction as the technical hash.
        """
        result = {key: {"personal": {"user_rating": None, "watched": None},
                        "edition_playback": []} for key in work_ids}
        for start in range(0, len(work_ids), 500):
            chunk = work_ids[start:start + 500]
            if not chunk:
                continue
            slots = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT work_id,user_rating,watched FROM personal WHERE work_id IN ({slots})", chunk
            ):
                result[row["work_id"]]["personal"] = {
                    "user_rating": row["user_rating"],
                    "watched": bool(row["watched"]) if row["watched"] is not None else None,
                }
            resumes = {
                (row["work_id"], row["edition_id"]): dict(row)
                for row in conn.execute(
                    "SELECT work_id,edition_id,position_seconds,total_seconds,updated_at "
                    f"FROM playback_resume WHERE work_id IN ({slots})", chunk
                )
            }
            for row in conn.execute(
                f"SELECT id,work_id,payload FROM records WHERE work_id IN ({slots}) ORDER BY work_id,id",
                chunk
            ):
                payload = json.loads(row["payload"])
                played = cls._kodi_played_at(payload.get("last_played"))
                fields = {key: payload.get(key) for key in
                          ("watched", "play_count", "resume_seconds", "total_seconds", "last_played")}
                fields["playback_updated_at"] = played.isoformat(timespec="milliseconds") if played else None
                resume = resumes.get((row["work_id"], row["id"]))
                if resume and not cls._resume_superseded(resume, payload.get("last_played")):
                    fields.update(resume_seconds=resume["position_seconds"],
                                  total_seconds=resume["total_seconds"],
                                  playback_updated_at=resume["updated_at"])
                metadata = payload.get("metadata") or {}
                result[row["work_id"]]["edition_playback"].append({
                    "id": row["id"], **fields,
                    "volatile_metadata": {key: metadata[key] for key in
                                          ("watched_episodes", "tmdb_popularity") if key in metadata},
                })
        return result

    def detail_revisions(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            conn.execute("BEGIN")
            ids = [row[0] for row in conn.execute("SELECT id FROM works ORDER BY id")]
            revisions = self._detail_revisions_in_transaction(conn, ids)
            personal = self._detail_personal_states_in_transaction(conn, ids)
        return [{"media_id": key, "revision": value, **personal[key]}
                for key, value in revisions.items()]

    def details_bulk(self, work_ids: list[str], *,
                     known_revisions: dict[str, str] | None = None,
                     include_revisions: bool = False) -> list[dict[str, Any]]:
        """Return changed rich details, or compact identities for known revisions.

        The legacy request without revisions retains its original response.
        The compact row still carries every edition identity needed to safely
        reconcile local Kodi UUIDs before replaying optimistic edits.
        """
        if len(work_ids) > 100:
            raise ValueError("Too many requested media details.")
        with self.connect() as conn:
            conn.execute("BEGIN")
            ids = list(dict.fromkeys(work_ids))
            revisions = self._detail_revisions_in_transaction(conn, ids) if (
                include_revisions or known_revisions is not None) else {}
            result = []
            for work_id in ids:
                revision = revisions.get(work_id)
                if revision and known_revisions is not None and known_revisions.get(work_id) == revision:
                    work = conn.execute("SELECT kind FROM works WHERE id=?", (work_id,)).fetchone()
                    editions = []
                    for row in conn.execute(
                        "SELECT r.id,r.source_id,r.external_key,r.payload,s.type "
                        "FROM records r JOIN sources s ON s.id=r.source_id "
                        "WHERE r.work_id=? ORDER BY r.id", (work_id,)
                    ):
                        metadata = json.loads(row["payload"]).get("metadata") or {}
                        editions.append({
                            "id": row["id"], "source_id": row["source_id"],
                            "external_key": row["external_key"], "source_type": row["type"],
                            "metadata": {key: metadata[key] for key in ("kodi_id", "file") if key in metadata},
                        })
                    result.append({"id": work_id, "kind": work["kind"],
                                   "editions": editions, "detail_revision": revision,
                                   "identity_only": True})
                    continue
                detail = self._detail_in_transaction(conn, work_id)
                if detail is not None:
                    result.append({
                        **detail,
                        "writeback_state": self._writeback_state_in_transaction(conn, work_id),
                        **({"detail_revision": revision} if revision else {}),
                    })
            return result

    def _detail_in_transaction(
        self, conn: sqlite3.Connection, work_id: str
    ) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM works WHERE id=?", (work_id,)).fetchone()
        if row is None:
            return None
        value = self._summaries_with_sources(conn, [row])[0]
        value["media_sources"] = self._sources_for_works(conn, [work_id]).get(work_id, [])
        ids: dict[str, list[str]] = defaultdict(list)
        for identity in conn.execute(
            "SELECT namespace,value FROM identifiers WHERE work_id=? ORDER BY namespace,value",
            (work_id,),
        ):
            ids[identity[0]].append(identity[1])
        saved_resumes = {
            row["edition_id"]: dict(row)
            for row in conn.execute(
                "SELECT edition_id,position_seconds,total_seconds,updated_at"
                " FROM playback_resume WHERE work_id=?", (work_id,),
            )
        }
        editions = []
        editor = self._editor_payload(conn, work_id)
        hdr_overrides = editor.get("edition_hdr_overrides") or {}
        format_overrides = editor.get("edition_format_overrides") or {}
        for record in conn.execute(
            "SELECT r.*,s.name,s.type FROM records r JOIN sources s ON s.id=r.source_id WHERE work_id=? ORDER BY s.type DESC,r.external_key",
            (work_id,),
        ):
            payload = json.loads(record["payload"])
            # A newer Kodi playback of this file supersedes the app bookmark.
            kodi_played = self._kodi_played_at(payload.get("last_played"))
            if record["id"] in saved_resumes and self._resume_superseded(
                saved_resumes[record["id"]], payload.get("last_played")
            ):
                del saved_resumes[record["id"]]
            editions.append(
                {
                    "id": record["id"],
                    "source_id": record["source_id"],
                    "source_name": record["name"],
                    "source_type": record["type"],
                    "external_key": record["external_key"],
                    "identifiers": payload["identifiers"],
                    "metadata": {
                        **payload["metadata"],
                        "formats": self._edition_formats(
                            payload["formats"], hdr_overrides.get(record["id"]),
                            format_overrides.get(record["id"]),
                        ),
                        "collections": payload["collections"],
                        **({"hdr_override": hdr_overrides[record["id"]]} if record["id"] in hdr_overrides else {}),
                        **(format_overrides.get(record["id"]) or {}),
                    },
                    **{
                        n: payload.get(n)
                        for n in (
                            "watched",
                            "play_count",
                            "resume_seconds",
                            "total_seconds",
                            "date_added",
                            "last_played",
                        )
                    },
                    **({
                        "resume_seconds": saved_resumes[record["id"]]["position_seconds"],
                        "total_seconds": saved_resumes[record["id"]]["total_seconds"],
                        "playback_updated_at": saved_resumes[record["id"]]["updated_at"],
                    } if record["id"] in saved_resumes else (
                        {"playback_updated_at": kodi_played.isoformat(timespec="milliseconds")}
                        if kodi_played else {}
                    )),
                }
            )
        # The most recently updated edition determines the summary resume.
        # Never merge positions from different files/versions.
        if saved_resumes:
            newest = max(saved_resumes.values(), key=lambda item: item["updated_at"])
            self._apply_resume_to_summary(value, newest)
        source_people = []
        for edition in editions:
            metadata = edition["metadata"]
            source_people.extend(metadata.get("people", metadata.get("cast", [])))
        cached = conn.execute("SELECT * FROM enrichment WHERE work_id=?", (work_id,)).fetchone()
        enriched = json.loads(cached["payload"]) if cached else {}
        # Preserve source roles, fill portraits/IDs from matching TMDB names.
        people = []
        seen = set()
        for member in source_people + enriched.get("people", []):
            key = (
                fold(member["name"]),
                member.get("category", "cast"),
            )
            if key in seen:
                if key[1] != "cast" and member.get("role"):
                    previous = next(
                        p for p in people if (fold(p["name"]), p.get("category", "cast")) == key
                    )
                    roles = list(
                        dict.fromkeys(filter(None, [previous.get("role"), member["role"]]))
                    )
                    previous["role"] = " · ".join(roles)
                continue
            seen.add(key)
            match = next(
                (
                    p
                    for p in enriched.get("people", [])
                    if fold(p["name"]) == key[0]
                    and not (
                        p.get("tmdb_id")
                        and member.get("tmdb_id")
                        and p["tmdb_id"] != member["tmdb_id"]
                    )
                ),
                {},
            )
            merged = {**match, **member}
            for field in ("imdb_id", "tmdb_id"):
                merged[field] = member.get(field) or match.get(field)
            merged["photos"] = list(
                dict.fromkeys([*(member.get("photos") or []), *(match.get("photos") or [])])
            )
            people.append(merged)
        people = [person_view(p, work_id, index) for index, p in enumerate(people)]
        trailers = list(
            dict.fromkeys(
                url
                for candidate in [
                    *(t for e in editions for t in e["metadata"].get("trailers", [])),
                    *enriched.get("trailers", []),
                ]
                if (url := youtube_url(candidate))
            )
        )
        personal = conn.execute(
            "SELECT user_rating,watched FROM personal WHERE work_id=?", (work_id,)
        ).fetchone()
        return {
            **value,
            "country": (editor.get("metadata_overrides") or {}).get("country",
                next((e["metadata"].get("country") for e in editions
                      if isinstance(e["metadata"].get("country"), str) and e["metadata"]["country"]), None)),
            "origin_countries": enriched.get("origin_countries"),
            "studios": (editor.get("metadata_overrides") or {}).get("studios",
                list(dict.fromkeys(s for e in editions for s in
                     (e["metadata"].get("studios") or []) if isinstance(s, str)))) or [],
            "notes": (editor.get("metadata_overrides") or {}).get("notes") or None,
            "identifiers": dict(ids),
            "has_custom_poster": any(
                isinstance(p, str) and p.startswith("hmc-poster://")
                for p in json.loads(row["poster"] or "[]")
            ),
            "editions": editions,
            "people": people,
            "cast": [p for p in people if p["category"] == "cast"],
            "trailers": trailers,
            "personal": dict(personal) if personal else {},
            "lists": self._lists(conn, work_id),
            # Poster-only repair is NOT a complete TMDB metadata enrichment.
            # Otherwise a repaired cover suppresses credits and trailers for
            # 30 days on both the web and paired iOS clients.
            "enriched_at": cached["updated_at"] if cached and
                "people" in enriched and "trailers" in enriched else None,
            "season_posters_cached": "season_posters" in enriched,
            "external_ids_checked": enriched.get("external_ids_checked") is True,
        }

    def update_personal(self, work_id: str, changes: dict) -> bool:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            before = conn.execute(
                "SELECT user_rating,watch_status,play_count FROM works WHERE id=?", (work_id,)
            ).fetchone()
            if not before:
                return False
            conn.execute("INSERT OR IGNORE INTO personal(work_id) VALUES(?)", (work_id,))
            for name, value in changes.items():
                if name not in ("user_rating", "watched"):
                    raise ValueError("Unknown personal field.")
                conn.execute(f"UPDATE personal SET {name}=? WHERE work_id=?", (value, work_id))
            if "watched" in changes:
                conn.execute(
                    "UPDATE personal SET watched_at=? WHERE work_id=?",
                    (datetime.now(UTC).isoformat(timespec="milliseconds"), work_id),
                )
            if "user_rating" in changes and changes["user_rating"] is None:
                # A NULL personal value falls back to the imported source
                # rating (e.g. Kodi userrating), which would resurrect the
                # removed rating until the next sync. Clearing a rating removes
                # it everywhere; the Kodi writeback stores 0 ("no rating").
                for record in conn.execute(
                    "SELECT id,payload FROM records WHERE work_id=?", (work_id,)
                ).fetchall():
                    payload = json.loads(record["payload"])
                    if payload.get("user_rating") is not None:
                        payload["user_rating"] = None
                        conn.execute("UPDATE records SET payload=? WHERE id=?",
                                     (encode(payload), record["id"]))
            self._rebuild(conn, work_id)
            after = conn.execute(
                "SELECT user_rating,watch_status,play_count FROM works WHERE id=?", (work_id,)
            ).fetchone()
            if self._personal_modification_state(before) != self._personal_modification_state(after):
                self._touch(conn, [work_id])
        return True

    def artwork_changes(self, after: int = 0, limit: int = 200) -> dict:
        """Read bounded poster changes, including those made by another device."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id,work_id FROM artwork_changes WHERE id>? "
                "ORDER BY id LIMIT ?", (max(0, after), min(200, max(1, limit)))
            ).fetchall()
            return {
                "cursor": rows[-1]["id"] if rows else after,
                "changes": [
                    {"revision": row["id"], "media_id": row["work_id"]} for row in rows
                ],
            }

    def missing_poster_ids(self, limit: int = 5000) -> list[str]:
        """Find imported movie/series records with provider IDs but no poster."""
        with self.connect() as conn:
            return [row[0] for row in conn.execute(
                "SELECT w.id FROM works w WHERE w.kind IN ('movie','tvshow') "
                "AND (w.poster='[]' OR w.poster IS NULL) "
                "AND EXISTS (SELECT 1 FROM identifiers i WHERE i.work_id=w.id "
                "AND i.namespace IN ('tmdb','imdb')) ORDER BY w.id LIMIT ?",
                (limit,),
            )]

    def artwork_dependents(self, work_id: str) -> dict[str, list[str]]:
        """Mosaics containing this work, including manually maintained groups."""
        with self.connect() as conn:
            return {
                "collections": [r[0] for r in conn.execute(
                    "SELECT collection_id FROM collection_items WHERE work_id=?", (work_id,)
                )],
                "lists": [r[0] for r in conn.execute(
                    "SELECT list_id FROM list_items WHERE work_id=?", (work_id,)
                )],
            }

    def save_poster_artwork(
        self, work_id: str, reference: str, *, replace_broken: bool = False
    ) -> bool:
        """Persist a validated poster, optionally replacing an unreachable source reference."""
        if not (reference.startswith("https://image.tmdb.org/t/p/w500/")
                or re.fullmatch(r"hmc-poster://[0-9a-f]{64}", reference)):
            raise ValueError("Invalid repaired poster reference.")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT poster FROM works WHERE id=?", (work_id,)).fetchone()
            if row is None:
                raise KeyError(work_id)
            old = conn.execute(
                "SELECT payload FROM enrichment WHERE work_id=?", (work_id,)
            ).fetchone()
            payload = json.loads(old["payload"]) if old else {}
            if payload.get("poster") == reference:
                return False
            if json.loads(row["poster"] or "[]") and not replace_broken:
                return False  # Preserve an accessible source poster.
            payload["poster"] = reference
            conn.execute(
                "INSERT INTO enrichment(work_id,payload,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(work_id) DO UPDATE SET payload=excluded.payload,"
                "updated_at=excluded.updated_at",
                (work_id, encode(payload), now()),
            )
            self._rebuild(conn, work_id)
            conn.execute(
                "UPDATE collections SET revision=revision+1 WHERE is_manual=1 AND id IN "
                "(SELECT collection_id FROM collection_items WHERE work_id=?)", (work_id,),
            )
            conn.execute(
                "UPDATE lists SET revision=revision+1 WHERE id IN "
                "(SELECT list_id FROM list_items WHERE work_id=?)", (work_id,),
            )
            conn.execute(
                "INSERT INTO artwork_changes(work_id,updated_at) VALUES(?,?)",
                (work_id, now()),
            )
        return True

    def save_enrichment(self, work_id: str, payload: dict) -> bool:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM works WHERE id=?", (work_id,)).fetchone():
                return False
            missing_before = not json.loads(conn.execute(
                "SELECT poster FROM works WHERE id=?", (work_id,)
            ).fetchone()["poster"] or "[]")
            previous = conn.execute(
                "SELECT payload FROM enrichment WHERE work_id=?", (work_id,)
            ).fetchone()
            # Refreshing credits must not erase an uploaded/repaired poster.
            if previous:
                old_payload = json.loads(previous["payload"])
                if str(old_payload.get("tmdb_id")) == str(payload.get("tmdb_id")):
                    for field in ("imdb_id", "external_ids_checked"):
                        if field not in payload and field in old_payload:
                            payload = {**payload, field: old_payload[field]}
                for field in ("custom_title", "metadata_overrides", "edition_hdr_overrides",
                              "edition_format_overrides"):
                    if field in old_payload:
                        payload = {**payload, field: old_payload[field]}
                if "tmdb_popularity" not in payload and "tmdb_popularity" in old_payload:
                    payload = {**payload, "tmdb_popularity": old_payload["tmdb_popularity"]}
                # A lookup without a TMDB vote keeps the last known rating.
                if "tmdb_rating" not in payload:
                    for field in ("tmdb_rating", "tmdb_rating_refreshed_at"):
                        if field in old_payload:
                            payload = {**payload, field: old_payload[field]}
                old_poster = old_payload.get("poster")
                if old_payload.get("poster_fallback"):
                    payload = {**payload, "poster_fallback": old_payload["poster_fallback"]}
                if old_poster and old_poster.startswith("hmc-poster://") and payload.get("poster"):
                    payload = {**payload, "poster_fallback": payload["poster"]}
                if old_poster and (old_poster.startswith("hmc-poster://") or not payload.get("poster")):
                    payload = {**payload, "poster": old_poster}
                # A credits/trailer refresh must not drop downloaded season guides.
                if old_payload.get("season_guides") and "season_guides" not in payload:
                    payload = {**payload, "season_guides": old_payload["season_guides"]}
            old_refresh = json.loads(previous["payload"]).get("tmdb_rating_refreshed_at") if previous else None
            conn.execute(
                "INSERT INTO enrichment VALUES(?,?,?) ON CONFLICT(work_id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at",
                (work_id, encode(payload), now()),
            )
            self._rebuild(conn, work_id)
            if payload.get("tmdb_rating_refreshed_at") and payload["tmdb_rating_refreshed_at"] != old_refresh:
                conn.execute("INSERT INTO rating_changes(work_id,updated_at) VALUES(?,?)", (work_id, now()))
            if missing_before and json.loads(conn.execute(
                "SELECT poster FROM works WHERE id=?", (work_id,)
            ).fetchone()["poster"] or "[]"):
                conn.execute(
                    "UPDATE collections SET revision=revision+1 WHERE is_manual=1 AND id IN "
                    "(SELECT collection_id FROM collection_items WHERE work_id=?)", (work_id,)
                )
                conn.execute(
                    "UPDATE lists SET revision=revision+1 WHERE id IN "
                    "(SELECT list_id FROM list_items WHERE work_id=?)", (work_id,)
                )
                conn.execute(
                    "INSERT INTO artwork_changes(work_id,updated_at) VALUES(?,?)",
                    (work_id, now()),
                )
        return True

    @staticmethod
    def _lists(conn, work_id=None):
        where = (
            " WHERE EXISTS(SELECT 1 FROM list_items i WHERE i.list_id=l.id AND i.work_id=?)"
            if work_id
            else ""
        )
        return [
            {
                **dict(r),
                "member_added_at": dict(conn.execute(
                    "SELECT work_id,added_at FROM list_items WHERE list_id=? AND added_at IS NOT NULL", (r["id"],)
                )) if work_id is None else {},
                "thumbnail": f"/api/v1/lists/{r['id']}/thumbnails/{r['revision']}.png?layout=3",
            }
            for r in conn.execute(
                "SELECT l.*,"
                "(SELECT COUNT(*) FROM list_items i WHERE i.list_id=l.id) AS item_count,"
                "(SELECT COUNT(*) FROM list_items i JOIN works w ON w.id=i.work_id "
                "WHERE i.list_id=l.id AND w.watch_status='watched') AS watched_count "
                "FROM lists l" + where + " ORDER BY l.name COLLATE NOCASE,l.id",
                (work_id,) if work_id else (),
            )
        ]

    def lists(self):
        with self.connect() as conn:
            return self._lists(conn)

    def save_list(self, data, list_id=None):
        with self.connect() as conn:
            if list_id:
                result = conn.execute(
                    "UPDATE lists SET name=?,description=?,revision=revision+1 WHERE id=?",
                    (data["name"], data["description"], list_id),
                )
                if not result.rowcount:
                    raise KeyError("Unknown list.")
            else:
                list_id = str(uuid4())
                conn.execute(
                    "INSERT INTO lists(id,name,description,created_at) VALUES(?,?,?,?)",
                    (list_id, data["name"], data["description"], now()),
                )
            return next(item for item in self._lists(conn) if item["id"] == list_id)

    def delete_list(self, list_id):
        with self.connect() as conn:
            if not conn.execute("DELETE FROM lists WHERE id=?", (list_id,)).rowcount:
                raise KeyError("Unknown list.")

    def favorites(self) -> list[dict[str, str]]:
        with self.connect() as conn:
            return [
                {"kind": row["kind"], "id": row["item_id"], "added_at": row["added_at"]}
                for row in conn.execute(
                    "SELECT kind,item_id,added_at FROM favorites "
                    "ORDER BY position,added_at DESC,kind,item_id"
                )
            ]

    def set_favorite(self, kind: str, item_id: str, *, favorite: bool = True) -> None:
        """Idempotent: replaying a journaled device edit never fails or duplicates."""
        with self.connect() as conn:
            if favorite:
                # A new favorite is shown first.
                conn.execute(
                    "INSERT OR IGNORE INTO favorites(kind,item_id,added_at,position) "
                    "VALUES(?,?,?,(SELECT COALESCE(MIN(position),0)-1 FROM favorites))",
                    (kind, item_id, modification_time() if client_modified_at.get()
                     else datetime.now(UTC).isoformat(timespec="microseconds")),
                )
            else:
                conn.execute(
                    "DELETE FROM favorites WHERE kind=? AND item_id=?", (kind, item_id)
                )

    def liked_people(self) -> list[dict[str, str | None]]:
        with self.connect() as conn:
            return [
                {
                    "key": row["person_key"], "name": row["name"],
                    "tmdb_id": row["tmdb_id"], "imdb_id": row["imdb_id"],
                    "thumbnail": row["thumbnail"], "added_at": row["added_at"],
                }
                for row in conn.execute(
                    "SELECT person_key,name,tmdb_id,imdb_id,thumbnail,added_at "
                    "FROM liked_people ORDER BY added_at DESC,person_key"
                )
            ]

    def set_liked_person(
        self, key: str, *, name: str, tmdb_id: str | None = None,
        imdb_id: str | None = None, thumbnail: str | None = None, liked: bool = True,
    ) -> None:
        """Idempotent: replaying a journaled device like never fails or duplicates."""
        with self.connect() as conn:
            if liked:
                # Keep the original like date; refresh the display metadata.
                conn.execute(
                    "INSERT INTO liked_people(person_key,name,tmdb_id,imdb_id,thumbnail,added_at) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(person_key) DO UPDATE SET "
                    "name=excluded.name,tmdb_id=COALESCE(excluded.tmdb_id,tmdb_id),"
                    "imdb_id=COALESCE(excluded.imdb_id,imdb_id),"
                    "thumbnail=COALESCE(excluded.thumbnail,thumbnail)",
                    (key, name, tmdb_id, imdb_id, thumbnail,
                     modification_time() if client_modified_at.get()
                     else datetime.now(UTC).isoformat(timespec="microseconds")),
                )
            else:
                conn.execute("DELETE FROM liked_people WHERE person_key=?", (key,))

    def order_favorites(self, items: list[tuple[str, str]]) -> None:
        """Apply a device order; favorites it omits keep their relative order after it."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = [
                (row["kind"], row["item_id"])
                for row in conn.execute(
                    "SELECT kind,item_id FROM favorites ORDER BY position,added_at DESC,kind,item_id"
                )
            ]
            known = set(current)
            wanted = list(dict.fromkeys(item for item in items if item in known))
            ordered = wanted + [item for item in current if item not in set(wanted)]
            conn.executemany(
                "UPDATE favorites SET position=? WHERE kind=? AND item_id=?",
                ((index, kind, item_id) for index, (kind, item_id) in enumerate(ordered)),
            )

    def change_list_item(self, list_id, work_id, *, remove=False):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM lists WHERE id=?", (list_id,)).fetchone():
                raise KeyError("Unknown list.")
            if remove:
                count = conn.execute(
                    "DELETE FROM list_items WHERE list_id=? AND work_id=?", (list_id, work_id)
                ).rowcount
            else:
                if not conn.execute("SELECT 1 FROM works WHERE id=?", (work_id,)).fetchone():
                    raise KeyError("Unknown media.")
                count = conn.execute(
                    "INSERT OR IGNORE INTO list_items(list_id,work_id,position,added_at) "
                    "VALUES(?,?,COALESCE((SELECT MAX(position)+1 FROM list_items WHERE list_id=?),0),?)",
                    (list_id, work_id, list_id, modification_time() if client_modified_at.get()
                     else datetime.now(UTC).isoformat(timespec="microseconds")),
                ).rowcount
            if count:
                conn.execute("UPDATE lists SET revision=revision+1 WHERE id=?", (list_id,))

    def add_list_items(self, list_id: str, media_ids: list[str]) -> dict[str, int]:
        """Atomically add existing works to a list, preserving result order.

        Repeated IDs and items already on the list are ignored. A missing work
        aborts the transaction instead of producing an incomplete collection.
        """
        ids = list(dict.fromkeys(media_ids))
        if not 1 <= len(ids) <= 200:
            raise ValueError("Supply between 1 and 200 media IDs.")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM lists WHERE id=?", (list_id,)).fetchone():
                raise KeyError("Unknown list.")
            placeholders = ",".join("?" for _ in ids)
            existing = {
                row[0]
                for row in conn.execute(f"SELECT id FROM works WHERE id IN ({placeholders})", ids)
            }
            if len(existing) != len(ids):
                raise KeyError("Unknown media.")
            already = {
                row[0]
                for row in conn.execute(
                    f"SELECT work_id FROM list_items WHERE list_id=? "
                    f"AND work_id IN ({placeholders})",
                    (list_id, *ids),
                )
            }
            pending = [work_id for work_id in ids if work_id not in already]
            if pending:
                first = conn.execute(
                    "SELECT COALESCE(MAX(position)+1,0) FROM list_items WHERE list_id=?",
                    (list_id,),
                ).fetchone()[0]
                stamp = modification_time() if client_modified_at.get() else datetime.now(UTC).isoformat(timespec="microseconds")
                conn.executemany(
                    "INSERT INTO list_items(list_id,work_id,position,added_at) VALUES(?,?,?,?)",
                    ((list_id, work_id, first + i, stamp) for i, work_id in enumerate(pending)),
                )
                conn.execute("UPDATE lists SET revision=revision+1 WHERE id=?", (list_id,))
            return {
                "added": len(pending),
                "already_present": len(ids) - len(pending),
                "total_requested": len(ids),
            }

    def reorder_list(self, list_id, media_ids, revision):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT revision FROM lists WHERE id=?", (list_id,)).fetchone()
            if not row:
                raise KeyError("Unknown list.")
            if row[0] != revision:
                raise RuntimeError("This list changed. Reload it before reordering.")
            current = {
                r[0]
                for r in conn.execute("SELECT work_id FROM list_items WHERE list_id=?", (list_id,))
            }
            if len(media_ids) != len(set(media_ids)) or set(media_ids) != current:
                raise ValueError("Supply every current media ID exactly once.")
            conn.executemany(
                "UPDATE list_items SET position=? WHERE list_id=? AND work_id=?",
                ((index, list_id, mid) for index, mid in enumerate(media_ids)),
            )
            conn.execute("UPDATE lists SET revision=revision+1 WHERE id=?", (list_id,))

    def list_thumbnail_input(self, list_id: str) -> dict[str, Any] | None:
        """Snapshot the revision and first four poster candidates in manual order."""
        with self.connect() as conn:
            row = conn.execute("SELECT revision FROM lists WHERE id=?", (list_id,)).fetchone()
            if row is None:
                return None
            candidates = conn.execute(
                "SELECT w.poster FROM list_items i JOIN works w ON w.id=i.work_id "
                "WHERE i.list_id=? ORDER BY i.position,w.id LIMIT 4",
                (list_id,),
            ).fetchall()
            return {
                "revision": row["revision"],
                "posters": [json.loads(record["poster"]) for record in candidates],
            }

    def list_page(self, list_id, *, sort="position", order="asc", limit=60, offset=0):
        columns = {
            "position": "i.position",
            "membership_added": "julianday(i.added_at)",
            "title": "w.sort_title",
            "year": "w.year",
            "rating": "w.rating",
            "user_rating": "w.user_rating",
            "date_added": "w.date_added",
        }
        if (
            sort not in columns
            or order not in ("asc", "desc")
            or not 1 <= limit <= 200
            or offset < 0
        ):
            raise ValueError("Invalid list sort or pagination.")
        with self.connect() as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT revision FROM lists WHERE id=?", (list_id,)).fetchone()
            if not row:
                raise KeyError("Unknown list.")
            total = conn.execute(
                "SELECT COUNT(*) FROM list_items WHERE list_id=?", (list_id,)
            ).fetchone()[0]
            column = columns[sort]
            rows = conn.execute(
                f"SELECT w.* FROM list_items i JOIN works w ON w.id=i.work_id WHERE i.list_id=? ORDER BY {column} IS NULL,{column} {order},w.id LIMIT ? OFFSET ?",
                (list_id, limit, offset),
            ).fetchall()
            return {
                "items": self._summaries_with_sources(conn, rows),
                "total": total,
                "limit": limit,
                "offset": offset,
                "has_more": offset + len(rows) < total,
                "revision": row[0],
            }

    def artwork(self, work_id: str, aspect: str) -> list[str]:
        if aspect not in ("poster", "fanart"):
            return []
        with self.connect() as conn:
            row = conn.execute(f"SELECT {aspect} FROM works WHERE id=?", (work_id,)).fetchone()
            return json.loads(row[0]) if row else []

    def collection_index(self) -> list[dict[str, Any]]:
        """List manual and imported collections with manual membership precedence."""
        with self.connect() as conn:
            rows = conn.execute(
                "WITH effective_items AS ("
                "SELECT c.id collection_id,ci.work_id FROM collections c "
                "JOIN collection_items ci ON ci.collection_id=c.id "
                "WHERE c.is_manual=1 OR NOT EXISTS("
                "SELECT 1 FROM collection_items mi "
                "JOIN collections mc ON mc.id=mi.collection_id "
                "WHERE mi.work_id=ci.work_id AND mc.is_manual=1)) "
                ",collection_metrics AS ("
                "SELECT e.collection_id,COUNT(*) item_count,MIN(e.work_id) sole_work_id,"
                "AVG(CASE WHEN w.rating>0 THEN w.rating END) average_rating,"
                "AVG(CASE WHEN w.user_rating>0 THEN w.user_rating END) average_user_rating,"
                "SUM(CASE WHEN w.watch_status='watched' THEN 1 ELSE 0 END) watched_count,"
                "SUM(CASE WHEN w.watch_status IN ('watched','in_progress') THEN 1 ELSE 0 END) started_count "
                "FROM effective_items e JOIN works w ON w.id=e.work_id GROUP BY e.collection_id),"
                "collection_sources AS ("
                "SELECT e.collection_id,json_group_array(DISTINCT st.value) source_types_json "
                "FROM effective_items e JOIN works w ON w.id=e.work_id,"
                "json_each(w.source_types) st GROUP BY e.collection_id),"
                "collection_formats AS ("
                "SELECT e.collection_id,json_group_array(DISTINCT fm.value) formats_json "
                "FROM effective_items e JOIN works w ON w.id=e.work_id,"
                "json_each(w.formats) fm GROUP BY e.collection_id) "
                "SELECT c.id,c.name,c.revision,c.is_manual,c.created_at,c.updated_at,COALESCE(cm.item_count,0) item_count, "
                "cm.sole_work_id,cm.average_rating,cm.average_user_rating,"
                "cm.watched_count,cm.started_count,cs.source_types_json,cf.formats_json, "
                "CASE WHEN c.is_manual=0 AND EXISTS ("
                "SELECT 1 FROM collection_items ext "
                "JOIN collection_items mi ON mi.work_id=ext.work_id "
                "JOIN collections mc ON mc.id=mi.collection_id AND mc.is_manual=1 "
                "WHERE ext.collection_id=c.id) THEN 1 ELSE 0 END AS has_manual_overlap "
                "FROM collections c "
                "LEFT JOIN collection_metrics cm ON cm.collection_id=c.id "
                "LEFT JOIN collection_sources cs ON cs.collection_id=c.id "
                "LEFT JOIN collection_formats cf ON cf.collection_id=c.id "
                "WHERE c.is_manual=1 OR COALESCE(cm.item_count,0)>0 "
                "ORDER BY c.is_manual DESC,c.name COLLATE NOCASE,c.id"
            ).fetchall()
            result = [dict(row) for row in rows]
            membership_dates = {}
            for row in conn.execute(
                "SELECT collection_id,work_id,added_at FROM collection_items WHERE added_at IS NOT NULL"
            ):
                membership_dates.setdefault(row["collection_id"], {})[row["work_id"]] = row["added_at"]
            membership_order = {}
            for row in conn.execute(
                "SELECT ci.collection_id,ci.work_id FROM collection_items ci "
                "JOIN collections c ON c.id=ci.collection_id WHERE c.is_manual=1 "
                "ORDER BY ci.collection_id,ci.position IS NULL,ci.position,ci.work_id"
            ):
                membership_order.setdefault(row["collection_id"], []).append(row["work_id"])
            for item in result:
                item["member_added_at"] = membership_dates.get(item["id"], {})
                if item["is_manual"]:
                    item["member_order"] = membership_order.get(item["id"], [])
            missing = conn.execute(
                "SELECT COUNT(*) FROM works w WHERE w.kind IN ('movie','tvshow') "
                "AND NOT EXISTS(SELECT 1 FROM collection_items ci WHERE ci.work_id=w.id)"
            ).fetchone()[0]
            if missing:
                sole = None
                if missing == 1:
                    sole = conn.execute(
                        "SELECT w.id FROM works w WHERE w.kind IN ('movie','tvshow') "
                        "AND NOT EXISTS(SELECT 1 FROM collection_items ci WHERE ci.work_id=w.id)"
                        " LIMIT 1"
                    ).fetchone()[0]
                result.append({"id": "uncategorized", "name": "Other titles",
                               "revision": 0, "item_count": missing,
                               "sole_work_id": sole, "is_manual": 0})
            single_ids = [item["sole_work_id"] for item in result
                          if item["item_count"] == 1 and item["sole_work_id"]]
            single_items = {}
            for start in range(0, len(single_ids), 150):
                chunk = single_ids[start:start + 150]
                slots = ",".join("?" for _ in chunk)
                rows = conn.execute(f"SELECT * FROM works WHERE id IN ({slots})", chunk).fetchall()
                single_items.update({item["id"]: item for item in self._summaries_with_sources(conn, rows)})
            for item in result:
                sole_id = item.pop("sole_work_id", None)
                source_types = json.loads(item.pop("source_types_json", None) or "[]")
                formats = json.loads(item.pop("formats_json", None) or "[]")
                watched_count = int(item.pop("watched_count", 0) or 0)
                started_count = int(item.pop("started_count", 0) or 0)
                item["is_manual"] = bool(item["is_manual"])
                item["has_manual_overlap"] = bool(item.get("has_manual_overlap", False))
                item["watch_status"] = (
                    "watched" if item["item_count"] and watched_count == item["item_count"]
                    else "partial" if started_count else None
                )
                item["source_types"] = sorted(set(source_types))
                item["formats"] = sorted(set(formats))
                item["single_media"] = (
                    single_items.get(sole_id) if item["item_count"] == 1 else None
                )
                item["artwork"] = (
                    f"/api/v1/collections/{item['id']}/thumbnails/{item['revision']}.png?layout=5"
                    if item["id"] != "uncategorized" and item["item_count"] else None
                )
            return result

    def manual_collection(self, collection_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id,name,revision,is_manual FROM collections "
                "WHERE id=? AND is_manual=1", (collection_id,)
            ).fetchone()
        if not row:
            raise KeyError("Unknown manual collection.")
        return dict(row)

    def save_manual_collection(self, name: str, collection_id: str | None = None) -> dict[str, Any]:
        name = " ".join(name.strip().split())
        if not name or len(name) > 120:
            raise ValueError("Collection name must contain 1 to 120 characters.")
        normalized = "manual:" + fold(name)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if collection_id:
                row = conn.execute(
                    "SELECT is_manual FROM collections WHERE id=?", (collection_id,)
                ).fetchone()
                if not row or not row["is_manual"]:
                    raise KeyError("Unknown manual collection.")
                try:
                    conn.execute(
                        "UPDATE collections SET name=?,normalized_name=?,merge_key=?,"
                        "revision=revision+1 WHERE id=?",
                        (name, normalized, fold(name), collection_id),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ValueError("A manual collection with that name already exists.") from exc
            else:
                collection_id = "manual-" + str(uuid4())
                try:
                    conn.execute(
                        "INSERT INTO collections(id,name,normalized_name,merge_key,is_manual)"
                        " VALUES(?,?,?,?,1)",
                        (collection_id, name, normalized, fold(name)),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ValueError("A manual collection with that name already exists.") from exc
        return next(item for item in self.collection_index() if item["id"] == collection_id)

    def delete_manual_collection(self, collection_id: str) -> None:
        with self.connect() as conn:
            if not conn.execute(
                "DELETE FROM collections WHERE id=? AND is_manual=1", (collection_id,)
            ).rowcount:
                raise KeyError("Unknown manual collection.")

    def add_manual_collection_items(
        self, collection_id: str, media_ids: list[str]
    ) -> dict[str, int]:
        ids = list(dict.fromkeys(media_ids))
        if not 1 <= len(ids) <= 200:
            raise ValueError("Supply between 1 and 200 distinct media IDs.")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute(
                "SELECT 1 FROM collections WHERE id=? AND is_manual=1", (collection_id,)
            ).fetchone():
                raise KeyError("Unknown manual collection.")
            slots = ",".join("?" for _ in ids)
            available = {row[0] for row in conn.execute(
                f"SELECT id FROM works WHERE id IN ({slots}) "
                "AND kind IN ('movie','tvshow')", ids
            )}
            if len(available) != len(ids):
                raise ValueError("Collections can contain existing movies and TV shows only.")
            added = 0
            stamp = modification_time() if client_modified_at.get() else datetime.now(UTC).isoformat(timespec="microseconds")
            for media_id in ids:
                added += conn.execute(
                    "INSERT OR IGNORE INTO collection_items(collection_id,work_id,added_at) VALUES(?,?,?)",
                    (collection_id, media_id, stamp),
                ).rowcount
            if added:
                conn.execute(
                    "UPDATE collections SET revision=revision+1 WHERE id=?", (collection_id,)
                )
            return {
                "added": added, "already_present": len(ids) - added,
                "total_requested": len(ids),
            }

    def reorder_manual_collection(self, collection_id: str, media_ids: list[str], revision: int) -> None:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT revision FROM collections WHERE id=? AND is_manual=1", (collection_id,)).fetchone()
            if not row:
                raise KeyError("Unknown manual collection.")
            if row[0] != revision:
                raise RuntimeError("This collection changed. Reload it before reordering.")
            current = [r[0] for r in conn.execute(
                "SELECT work_id FROM collection_items WHERE collection_id=? ORDER BY position IS NULL,position,work_id",
                (collection_id,)
            )]
            if len(media_ids) != len(set(media_ids)) or set(media_ids) != set(current):
                raise ValueError("Supply every current media ID exactly once.")
            if current == media_ids:
                return
            conn.executemany("UPDATE collection_items SET position=? WHERE collection_id=? AND work_id=?",
                ((index, collection_id, mid) for index, mid in enumerate(media_ids)))
            conn.execute("UPDATE collections SET revision=revision+1,updated_at=? WHERE id=?",
                (datetime.now(UTC).isoformat(timespec="microseconds"), collection_id))

    def remove_manual_collection_item(self, collection_id: str, media_id: str) -> bool:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute(
                "SELECT 1 FROM collections WHERE id=? AND is_manual=1", (collection_id,)
            ).fetchone():
                raise KeyError("Unknown manual collection.")
            removed = conn.execute(
                "DELETE FROM collection_items WHERE collection_id=? AND work_id=?",
                (collection_id, media_id),
            ).rowcount
            if removed:
                conn.execute(
                    "UPDATE collections SET revision=revision+1 WHERE id=?", (collection_id,)
                )
            return bool(removed)

    def collection_thumbnail_input(self, collection_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            found = conn.execute(
                "SELECT revision FROM collections WHERE id=?", (collection_id,)
            ).fetchone()
            if not found:
                return None
            # Artwork follows release chronology, not poster availability or
            # the current list sort. Unknown years remain last, with a stable
            # title/ID tie-breaker. Membership edits bump the revision.
            posters = [json.loads(row["poster"] or "[]") for row in conn.execute(
                "SELECT w.poster FROM collection_items ci JOIN works w ON w.id=ci.work_id "
                "WHERE ci.collection_id=? ORDER BY "
                "(w.year IS NULL OR w.year <= 0),w.year,w.sort_title,w.id LIMIT 4",
                (collection_id,),
            )]
            return {"revision": found["revision"], "posters": posters}

    def facets(self) -> dict[str, Any]:
        with self.connect() as conn:
            value = {
                name: [
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM collections ORDER BY name COLLATE NOCASE"
                         if name == "collections" else
                         f"SELECT DISTINCT j.value FROM works w,json_each(w.{name}) j ORDER BY j.value COLLATE NOCASE"
                    )
                ]
                for name in ("genres", "formats", "collections")
            }
            value["formats"] = sorted(
                {canonical_format(label) for label in value["formats"]}, key=fold
            )
            value["years"] = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT year FROM works WHERE year IS NOT NULL ORDER BY year DESC"
                )
            ]
        value["sources"] = self.sources()
        return value

    def status(self) -> dict[str, Any]:
        with self.connect() as conn:
            counts = {
                r[0]: r[1] for r in conn.execute("SELECT kind,COUNT(*) FROM works GROUP BY kind")
            }
            editions = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        return {
            "works": sum(counts.values()),
            "editions": editions,
            "counts": counts,
            "sources": self.sources(),
        }

    def tmdb_enrichment_candidates(self) -> list[str]:
        """Missing rich TMDB credits/trailers for physical catalogues.

        Poster-only recovery is deliberately not considered full enrichment.
        This works for both scanned internal media and CLZ/My Movies/Filmotech
        editions; multiple physical copies yield only one canonical work ID.
        """
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT w.id,e.payload,w.genres,"
                "EXISTS(SELECT 1 FROM records ir WHERE ir.work_id=w.id AND ir.source_id='internal') AS internal,"
                "EXISTS(SELECT 1 FROM identifiers i WHERE i.work_id=w.id AND i.namespace='imdb') AS has_imdb "
                "FROM works w "
                "JOIN records r ON r.work_id=w.id "
                "JOIN sources s ON s.id=r.source_id "
                "LEFT JOIN enrichment e ON e.work_id=w.id "
                "WHERE w.kind IN ('movie','tvshow') "
                "AND s.type IN ('internal','clz','mymovies','filmotech') "
                "AND EXISTS (SELECT 1 FROM identifiers i WHERE i.work_id=w.id "
                "AND i.namespace IN ('tmdb','imdb')) "
                "ORDER BY w.id"
            ).fetchall()
        return [
            row["id"] for row in rows
            if not row["payload"] or not all(
                field in json.loads(row["payload"]) for field in ("people", "trailers")
            ) or (row["internal"] and not row["has_imdb"] and
                  not json.loads(row["payload"]).get("external_ids_checked"))
            # Enriched before TMDB genres were kept, and no source has any:
            # one more pass (an empty TMDB answer is recorded as []).
            or (not json.loads(row["genres"] or "[]")
                and "tmdb_genres" not in json.loads(row["payload"]))
        ]

    def tmdb_enrichment_revisions(self) -> list[dict[str, str]]:
        """Published rich-metadata revisions for local-first iOS replicas.

        Enrichment is per canonical work, not per physical edition. Returning
        revisions rather than the complete cast/crew avoids re-fetching rich
        details that have not changed since the last offline synchronization.
        Poster-only repairs remain handled by artwork change polling.
        """
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT work_id,updated_at FROM enrichment "
                "WHERE json_type(payload,'$.people') IS NOT NULL "
                "AND json_type(payload,'$.trailers') IS NOT NULL "
                "ORDER BY work_id"
            ).fetchall()
        return [{"media_id": row["work_id"], "updated_at": row["updated_at"]}
                for row in rows]

    def kodi_source_identities(self, source_id: str) -> list[dict[str, Any]]:
        """Kodi edition identities of one source for local-first replicas.

        A paired iPhone imports Kodi itself, then maps its provisional media
        IDs to the NAS works by source + kind + Kodi ID. This index carries
        only those identity fields, instead of every rich media detail.
        """
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT w.id AS media_id,w.kind,r.id AS edition_id,r.external_key,"
                " json_extract(r.payload,'$.metadata.kodi_id') AS kodi_id,"
                " json_extract(r.payload,'$.metadata.file') AS file,"
                " json_extract(r.payload,'$.metadata.database') AS database,"
                " json_extract(r.payload,'$.identifiers') AS provider_ids,"
                " w.parent_id,w.season,w.episode,w.title,w.year"
                " FROM records r JOIN works w ON w.id=r.work_id"
                " JOIN sources s ON s.id=r.source_id"
                " WHERE r.source_id=? AND s.type='kodi' ORDER BY w.id,r.id",
                (source_id,),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["identifiers"] = json.loads(item.pop("provider_ids") or "{}")
            result.append(item)
        return result

    @staticmethod
    def _timestamp(value: Any) -> datetime | None:
        if not isinstance(value, str) or len(value) > 40:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else None

    def merge_device_tmdb_enrichment(self, items: list[dict[str, Any]], *, diagnostics: bool = False) -> dict[str, Any]:
        """Merge authenticated device enrichment by canonical work identity.

        Never trust a device's local UUID as evidence of a TMDB match: an
        existing IMDb or TMDB identifier must agree. Do not replace complete
        server metadata with older or partial local responses.
        """
        if not 1 <= len(items) <= 100:
            raise ValueError("Supply between 1 and 100 enriched media items.")
        accepted, unchanged, rejected = [], [], []
        reasons, remapped = {}, {}
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("Each enrichment item must be an object.")
                work_id = item.get("media_id")
                original_id = work_id
                tmdb_id = item.get("tmdb_id")
                imdb_id = item.get("imdb_id")
                people = item.get("people")
                trailers = item.get("trailers")
                if (not isinstance(work_id, str) or len(work_id) > 128
                    or not isinstance(tmdb_id, str) or not tmdb_id.isdigit()
                    or len(tmdb_id) > 24
                    # Complete movie credits may contain hundreds of crew members.
                    or not isinstance(people, list) or len(people) > 2000
                    or not isinstance(trailers, list) or len(trailers) > 100):
                    rejected.append(work_id)
                    if isinstance(work_id, str):
                        reasons[work_id] = "invalid_metadata"
                    continue
                poster = item.get("poster")
                valid_poster = poster is None or (
                    isinstance(poster, str) and
                    re.fullmatch(r"https://image\.tmdb\.org/t/p/w500/[A-Za-z0-9_.-]{1,150}", poster)
                )
                if (not valid_poster
                    or any(not isinstance(p, dict) or
                           not isinstance(p.get("name"), str) or
                           len(p["name"]) > 200 or
                           not isinstance(p.get("category"), str) or
                           len(p["category"]) > 40 or
                           not isinstance(p.get("photos", []), list) or
                           len(p.get("photos", [])) > 3 or
                           any(not isinstance(url, str) or
                               not re.fullmatch(
                                   r"https://image\.tmdb\.org/t/p/w185/[A-Za-z0-9_.-]{1,150}",
                                   url
                               ) for url in p.get("photos", []))
                           for p in people)
                    or any(not isinstance(url, str) or
                           len(url) > 255 or not youtube_url(url) for url in trailers)):
                    rejected.append(work_id)
                    reasons[work_id] = "invalid_artwork_or_credits"
                    continue
                row = conn.execute(
                    "SELECT kind FROM works WHERE id=?", (work_id,)
                ).fetchone()
                if not row and item.get("kind") in ("movie", "tvshow"):
                    # A removed canonical UUID can result from a catalogue
                    # merge. Only reconcile an exact, unique provider match.
                    kind = item["kind"]
                    matches = conn.execute(
                        "SELECT DISTINCT i.work_id FROM identifiers i "
                        "WHERE i.kind=? AND i.namespace='tmdb' AND i.value=?",
                        (kind, tmdb_id),
                    ).fetchall()
                    if not matches and isinstance(imdb_id, str) and re.fullmatch(r"tt\d+", imdb_id):
                        matches = conn.execute(
                            "SELECT DISTINCT i.work_id FROM identifiers i "
                            "WHERE i.kind=? AND i.namespace='imdb' AND i.value=?",
                            (kind, imdb_id),
                        ).fetchall()
                    if len(matches) == 1:
                        work_id = matches[0]["work_id"]
                        row = conn.execute("SELECT kind FROM works WHERE id=?", (work_id,)).fetchone()
                    elif len(matches) > 1:
                        rejected.append(original_id)
                        reasons[original_id] = "ambiguous_identity"
                        continue
                if not row or row["kind"] not in ("movie", "tvshow"):
                    rejected.append(original_id)
                    reasons[original_id] = "unknown_media"
                    continue
                identifiers = {
                    (r["namespace"], r["value"]) for r in conn.execute(
                        "SELECT namespace,value FROM identifiers WHERE work_id=?",
                        (work_id,)
                    )
                }
                known_tmdb = {v for ns, v in identifiers if ns == "tmdb"}
                known_imdb = {v for ns, v in identifiers if ns == "imdb"}
                identity_ok = (
                    (not known_tmdb or tmdb_id in known_tmdb) and
                    ((tmdb_id in known_tmdb) or
                     (isinstance(imdb_id, str) and imdb_id in known_imdb))
                )
                if not identity_ok or (
                    original_id != work_id and isinstance(imdb_id, str)
                    and known_imdb and imdb_id not in known_imdb
                ) or (item.get("kind") is not None and item["kind"] != row["kind"]):
                    rejected.append(original_id)
                    reasons[original_id] = "identity_mismatch"
                    continue
                if original_id != work_id:
                    remapped[original_id] = work_id
                cached = conn.execute(
                    "SELECT payload FROM enrichment WHERE work_id=?", (work_id,)
                ).fetchone()
                old = json.loads(cached["payload"]) if cached else {}
                payload = dict(old)
                # Keep existing, rich server people: enrichments from another
                # device may be partial or generated using a different locale.
                if not payload.get("people"):
                    payload["people"] = people
                if "trailers" not in payload:
                    payload["trailers"] = list(dict.fromkeys(trailers))
                else:
                    payload["trailers"] = list(dict.fromkeys(
                        [*payload["trailers"], *trailers]
                    ))
                if not payload.get("tmdb_id"):
                    payload["tmdb_id"] = tmdb_id
                if tmdb_id in known_tmdb and str(payload.get("tmdb_id")) == tmdb_id:
                    if (not known_imdb and isinstance(imdb_id, str)
                            and re.fullmatch(r"tt[0-9]{5,12}", imdb_id)):
                        payload.setdefault("imdb_id", imdb_id)
                    if item.get("external_ids_checked") is True:
                        payload["external_ids_checked"] = True
                if poster and not payload.get("poster"):
                    payload["poster"] = poster
                countries = item.get("origin_countries")
                if (isinstance(countries, list) and len(countries) <= 20
                        and all(isinstance(c, str) and re.fullmatch(r"[A-Z]{2}", c) for c in countries)
                        and "origin_countries" not in payload):
                    payload["origin_countries"] = list(dict.fromkeys(countries))
                # An empty list records that TMDB has no genre for this work.
                genres = item.get("tmdb_genres")
                if (isinstance(genres, list) and len(genres) <= 30
                        and all(isinstance(g, str) and 0 < len(g.strip()) <= 100 for g in genres)
                        and not payload.get("tmdb_genres")
                        and (genres or "tmdb_genres" not in payload)):
                    payload["tmdb_genres"] = list(dict.fromkeys(g.strip() for g in genres))
                incoming_popularity = self._tmdb_popularity(item.get("tmdb_popularity"))
                if incoming_popularity is not None:
                    payload["tmdb_popularity"] = incoming_popularity
                # Local-first rating refresh: the most recent explicit refresh
                # wins, whether it ran on the server or on a device.
                rating = self._tmdb_rating(item.get("tmdb_rating"))
                refreshed = self._timestamp(item.get("tmdb_rating_refreshed_at"))
                if refreshed:
                    # A device clock running ahead must not pin its rating.
                    refreshed = min(refreshed, datetime.now(UTC))
                if rating is not None:
                    current = self._timestamp(payload.get("tmdb_rating_refreshed_at"))
                    if refreshed and (current is None or refreshed > current):
                        payload["tmdb_rating"] = rating
                        payload["tmdb_rating_refreshed_at"] = refreshed.isoformat(timespec="seconds")
                        conn.execute("INSERT INTO rating_changes(work_id,updated_at) VALUES(?,?)",
                                     (work_id, now()))
                    elif payload.get("tmdb_rating") is None:
                        payload["tmdb_rating"] = rating
                # An exact IMDb match established the work's canonical identity;
                # retain its new TMDB identifier for future direct lookups.
                if not known_tmdb and isinstance(imdb_id, str) and imdb_id in known_imdb:
                    conn.execute(
                        "INSERT OR IGNORE INTO identifiers(work_id,kind,namespace,value)"
                        " VALUES(?,?,'tmdb',?)", (work_id, row["kind"], tmdb_id)
                    )
                if payload == old:
                    unchanged.append(original_id)
                    continue
                missing_poster = not json.loads(conn.execute(
                    "SELECT poster FROM works WHERE id=?", (work_id,)
                ).fetchone()["poster"] or "[]")
                conn.execute(
                    "INSERT INTO enrichment(work_id,payload,updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(work_id) DO UPDATE SET "
                    "payload=excluded.payload,updated_at=excluded.updated_at",
                    (work_id, encode(payload), now()),
                )
                self._rebuild(conn, work_id)
                if missing_poster and json.loads(conn.execute(
                    "SELECT poster FROM works WHERE id=?", (work_id,)
                ).fetchone()["poster"] or "[]"):
                    conn.execute(
                        "UPDATE collections SET revision=revision+1 WHERE is_manual=1 "
                        "AND id IN (SELECT collection_id FROM collection_items "
                        "WHERE work_id=?)", (work_id,)
                    )
                    conn.execute(
                        "UPDATE lists SET revision=revision+1 WHERE id IN "
                        "(SELECT list_id FROM list_items WHERE work_id=?)", (work_id,)
                    )
                    conn.execute(
                        "INSERT INTO artwork_changes(work_id,updated_at) VALUES(?,?)",
                        (work_id, now()),
                    )
                accepted.append(original_id)
        result = {"accepted": accepted, "unchanged": unchanged, "rejected": rejected}
        if diagnostics:
            result.update(reasons=reasons, remapped=remapped)
        return result

    # ---- Public TMDB ratings: bulk refresh, device publication, pull feed ----

    RATING_JOB_KEY = "tmdb_rating_refresh_v1"

    def _store_tmdb_rating(self, conn, work_id: str, rating: float,
                           refreshed: datetime, popularity: float | None = None) -> str:
        """Store a refreshed TMDB vote; the most recent refresh always wins.

        Returns "accepted" when the public rating changed, otherwise "unchanged".
        The enrichment revision is left untouched on purpose: rating changes
        are replicated through the lightweight rating_changes cursor.
        """
        cached = conn.execute(
            "SELECT payload FROM enrichment WHERE work_id=?", (work_id,)
        ).fetchone()
        old = json.loads(cached["payload"]) if cached else {}
        current = self._timestamp(old.get("tmdb_rating_refreshed_at"))
        if current and refreshed <= current:
            return "unchanged"
        payload = {**old, "tmdb_rating": rating,
                   "tmdb_rating_refreshed_at": refreshed.isoformat(timespec="seconds")}
        metric = self._tmdb_popularity(popularity)
        if metric is not None:
            payload["tmdb_popularity"] = metric
        if cached:
            conn.execute("UPDATE enrichment SET payload=? WHERE work_id=?",
                         (encode(payload), work_id))
        else:
            # A rating-only row is not a rich enrichment (no people/trailers),
            # so it never suppresses the automatic credits/trailers worker.
            conn.execute("INSERT INTO enrichment(work_id,payload,updated_at) VALUES(?,?,?)",
                         (work_id, encode(payload), now()))
        before = conn.execute(
            "SELECT rating,popularity FROM works WHERE id=?", (work_id,)
        ).fetchone()
        self._rebuild(conn, work_id)
        after = conn.execute(
            "SELECT rating,popularity FROM works WHERE id=?", (work_id,)
        ).fetchone()
        if before and after and all(
            before[field] == after[field] for field in ("rating", "popularity")
        ):
            return "unchanged"
        conn.execute("INSERT INTO rating_changes(work_id,updated_at) VALUES(?,?)",
                     (work_id, now()))
        return "accepted"

    def save_tmdb_rating(self, work_id: str, rating: float,
                         popularity: float | None = None) -> str:
        """Server-side bulk refresh result for one canonical work."""
        value = self._tmdb_rating(rating)
        if value is None:
            return "rejected"
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM works WHERE id=?", (work_id,)).fetchone():
                return "rejected"
            return self._store_tmdb_rating(conn, work_id, value, datetime.now(UTC), popularity)

    def merge_device_tmdb_ratings(self, items: list[dict[str, Any]]) -> dict[str, list[str]]:
        """Accept ratings refreshed on a device (local-first) by canonical work.

        A device's provider identity must agree with the server's identifiers.
        The most recent refresh wins; device clocks in the future are clamped.
        """
        if not 1 <= len(items) <= 500:
            raise ValueError("Supply between 1 and 500 ratings.")
        result: dict[str, list[str]] = {"accepted": [], "unchanged": [], "rejected": []}
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("Each rating must be an object.")
                work_id = item.get("media_id")
                rating = self._tmdb_rating(item.get("tmdb_rating"))
                refreshed = self._timestamp(item.get("tmdb_rating_refreshed_at"))
                if not isinstance(work_id, str) or len(work_id) > 128:
                    continue
                row = conn.execute("SELECT kind FROM works WHERE id=?", (work_id,)).fetchone()
                tmdb_id = item.get("tmdb_id")
                known_tmdb = {r[0] for r in conn.execute(
                    "SELECT value FROM identifiers WHERE work_id=? AND namespace='tmdb'", (work_id,))}
                if (rating is None or refreshed is None or not row
                        or row["kind"] not in ("movie", "tvshow")
                        or (tmdb_id is not None and not isinstance(tmdb_id, str))
                        or (known_tmdb and tmdb_id and tmdb_id not in known_tmdb)):
                    result["rejected"].append(work_id)
                    continue
                refreshed = min(refreshed, datetime.now(UTC))
                result[self._store_tmdb_rating(conn, work_id, rating, refreshed)].append(work_id)
        return result

    def rating_changes(self, after: int = 0, limit: int = 500) -> dict:
        """Bounded public-rating changes, including those made by other devices."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT c.id,c.work_id,w.rating,w.popularity FROM rating_changes c "
                "JOIN works w ON w.id=c.work_id WHERE c.id>? ORDER BY c.id LIMIT ?",
                (max(0, after), min(500, max(1, limit))),
            ).fetchall()
            cursor = conn.execute("SELECT COALESCE(MAX(id),0) FROM rating_changes").fetchone()[0]
        latest: dict[str, Any] = {}
        for row in rows:
            latest[row["work_id"]] = {"rating": row["rating"], "popularity": row["popularity"]}
        if rows:
            next_cursor = rows[-1]["id"]
        elif after > cursor:
            next_cursor = cursor  # The server catalogue was reset or restored.
        else:
            next_cursor = max(after, 0)
        return {
            "cursor": next_cursor,
            "has_more": bool(rows) and rows[-1]["id"] < cursor,
            "changes": [{"media_id": key, **value} for key, value in latest.items()],
        }

    def tmdb_rating_candidates(self) -> list[str]:
        """Movies and series with a TMDB or IMDb identity, in a stable order."""
        with self.connect() as conn:
            return [row[0] for row in conn.execute(
                "SELECT w.id FROM works w WHERE w.kind IN ('movie','tvshow') "
                "AND EXISTS (SELECT 1 FROM identifiers i WHERE i.work_id=w.id "
                "AND i.namespace IN ('tmdb','imdb')) ORDER BY w.id"
            )]

    def tmdb_rating_job(self) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM catalogue_meta WHERE key=?", (self.RATING_JOB_KEY,)
            ).fetchone()
        if row:
            try:
                job = json.loads(row["value"])
                if isinstance(job, dict):
                    return job
            except (ValueError, TypeError):
                pass
        return {"status": "idle"}

    def save_tmdb_rating_job(self, job: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO catalogue_meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.RATING_JOB_KEY, encode(job)),
            )

    def tmdb_retry_state(self) -> dict[str, Any]:
        """Persistent queue checkpoints, including a provider-wide 429 cooldown."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM catalogue_meta WHERE key='tmdb_enrichment_retry_v1'"
            ).fetchone()
        if row:
            try:
                state = json.loads(row["value"])
                if isinstance(state, dict):
                    return state
            except (ValueError, TypeError):
                pass
        return {"retry_at": None, "last_error": None, "skipped": {}}

    def save_tmdb_retry_state(self, state: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO catalogue_meta(key,value) VALUES"
                "('tmdb_enrichment_retry_v1',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (encode(state),),
            )

    def new_job(self, source_id: str, operation: str = "kodi_sync") -> dict[str, Any]:
        if operation not in {
            "kodi_sync",
            "kodi_scan",
            "kodi_clean",
            "collection_import",
            "music_sync",
            "music_import",
        }:
            raise ValueError("Unsupported job operation.")
        job_id = str(uuid4())
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO jobs(id,source_id,status,created_at,operation) VALUES(?,?,'pending',?,?)",
                (job_id, source_id, now(), operation),
            )
        return self.job(job_id)

    @staticmethod
    def _job_view(row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        value["result"] = json.loads(row["result"]) if row["result"] else None
        value["overall_percent"] = Store._progress_percent(value)
        return value

    @staticmethod
    def _progress_percent(job: dict[str, Any]) -> int:
        """Monotonic estimated overall progress; never restarts per media kind.

        The time required for MariaDB queries and the final SQLite publication
        cannot be known in advance, so this is explicitly an estimate.
        """
        if job["status"] == "completed":
            return 100
        phase = job.get("progress_phase")
        start, end = {
            "kodi_cleaning": (1, 1),
            "kodi_clean_finished": (1, 1),
            "connecting": (1, 4),
            "loading": (4, 8),
            "movies": (8, 70),
            "series": (70, 80),
            "episodes": (80, 95),
            "verifying_library": (95, 97),
            "parsing_clz": (2, 92),
            "parsing_mymovies": (2, 92),
            "parsing_filmotech": (2, 92),
            "music_artists": (5, 15),
            "music_albums": (15, 35),
            "music_songs": (35, 92),
            "parsing_music_csv": (2, 92),
            "parsing_discogs": (2, 92),
            "parsing_clz_music": (2, 92),
            "publishing": (97, 99),
        }.get(phase, (0, 0))
        current = max(0, int(job.get("progress_current") or 0))
        total = max(0, int(job.get("progress_total") or 0))
        if total and phase in (
            "movies", "series", "episodes", "music_artists", "music_albums", "music_songs"
        ):
            return start + (end - start) * min(current, total) // total
        if phase == "publishing":
            return start
        if phase in ("connecting", "loading"):
            return start
        return start

    def last_kodi_sync_attempt(self, source_id: str) -> str | None:
        """Last durable SQL/Kodi import attempt, including failed jobs.

        Auto-refresh throttling must survive app and server restarts. A source
        that is offline must not trigger another full catalogue synchronization
        on every app launch, even though its last_sync remains stale.
        """
        with self.connect() as conn:
            row = conn.execute(
                "SELECT created_at FROM jobs WHERE source_id=? AND operation='kodi_sync' "
                "ORDER BY created_at DESC LIMIT 1",
                (source_id,),
            ).fetchone()
            return row[0] if row else None

    def jobs(self, *, limit: int = 30) -> list[dict[str, Any]]:
        """Durable feed of manual and automatically scheduled jobs."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC,rowid DESC LIMIT ?",
                (min(100, max(1, limit)),),
            ).fetchall()
            return [self._job_view(row) for row in rows]

    def job(self, job_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                return None
            return self._job_view(row)

    def update_job_progress(
        self, job_id: str, phase: str, current: int = 0, total: int = 0
    ) -> None:
        """Commit phase counters independently of the Kodi read transaction."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET progress_phase=?,progress_current=?,progress_total=? "
                "WHERE id=? AND status='running'",
                (phase, max(0, current), max(0, total), job_id),
            )

    def finish_job(
        self, job_id: str, *, result: dict[str, Any] | None = None, error: str | None = None
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET status=?,finished_at=?,result=?,error=?,progress_phase=? WHERE id=?",
                (
                    "failed" if error else "completed",
                    now(),
                    encode(result) if result else None,
                    error,
                    "failed" if error else "completed",
                    job_id,
                ),
            )
            if error:
                conn.execute(
                    "UPDATE sources SET last_error=? WHERE id=(SELECT source_id FROM jobs WHERE id=?)",
                    (error, job_id),
                )

    def start_job(self, job_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET status='running',"
                "progress_phase=CASE WHEN operation='kodi_scan' THEN 'kodi_scanning' "
                "WHEN operation IN ('collection_import','music_import') THEN 'reading_collection' "
                "ELSE 'connecting' END,"
                "progress_current=0,progress_total=0 WHERE id=?",
                (job_id,),
            )

    def players(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM players ORDER BY name").fetchall()
            return [self._player_view(r) for r in rows]

    @staticmethod
    def _player_view(row: sqlite3.Row) -> dict[str, Any]:
        config = json.loads(row["config"])
        return {
            "id": row["id"],
            "name": row["name"],
            "source_id": row["source_id"],
            "has_password": bool(config.pop("password", "")),
            **config,
        }

    def player(self, player_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM players WHERE id=?", (player_id,)).fetchone()
            return {**dict(row), "config": json.loads(row["config"])} if row else None

    def save_player(self, data: dict[str, Any], player_id: str | None = None) -> dict[str, Any]:
        player_id = player_id or str(uuid4())
        config = {k: v for k, v in data.items() if k not in ("name", "source_id")}
        with self.connect() as conn:
            if config.get("password") is None or config.get("mac") is None:
                old = conn.execute("SELECT config FROM players WHERE id=?", (player_id,)).fetchone()
                previous = json.loads(old[0]) if old else {}
                if config.get("password") is None:
                    config["password"] = previous.get("password", "")
                if config.get("mac") is None:
                    config["mac"] = previous.get("mac", "")
            conn.execute(
                "INSERT INTO players(id,name,source_id,config) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,source_id=excluded.source_id,config=excluded.config",
                (player_id, data["name"], data["source_id"], encode(config)),
            )
        return next(p for p in self.players() if p["id"] == player_id)

    def replace_config_secret(
        self, table: Literal["players", "sources"], row_id: str,
        expected_revision: str, value: str,
    ) -> str:
        """Compare-and-swap a device-synchronized password in a config JSON.

        Raises KeyError for an unknown row, RuntimeError when the current
        password no longer matches the revision the device last read.
        """
        from .device_secrets import secret_revision

        if table not in ("players", "sources"):
            raise ValueError("Unsupported secret table.")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                f"SELECT config FROM {table} WHERE id=?", (row_id,)
            ).fetchone()
            if row is None:
                raise KeyError(row_id)
            config = json.loads(row["config"])
            if secret_revision(str(config.get("password") or "")) != expected_revision:
                raise RuntimeError("secret changed")
            config["password"] = value
            conn.execute(
                f"UPDATE {table} SET config=? WHERE id=?", (encode(config), row_id)
            )
        return secret_revision(value)

    def delete_player(self, player_id: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM players WHERE id=?", (player_id,))

    @staticmethod
    def _source_symbol(source_type: str) -> str:
        # SF Symbols IDs are reusable directly by the iOS application.
        return {"kodi": "play.rectangle.on.rectangle", "mymovies": "film.stack"}.get(
            source_type, "arrow.triangle.2.circlepath"
        )

    def stage_writebacks(
        self, work_id: str, detail: dict, changes: dict, sources: list[dict]
    ) -> None:
        """Persist the latest explicit edit BEFORE calling remote services.

        A new value supersedes an older queued value for the same source/field.
        Clearing a local override discards the matching queued field but does
        not write null to the remote service, except a removed user rating,
        which is queued so Kodi also forgets it.
        """
        from .writeback import WRITABLE_FIELDS

        by_source = {}
        for edition in detail["editions"]:
            if edition["source_type"] in WRITABLE_FIELDS:
                by_source[edition["source_id"]] = edition["source_type"]
        source_info = {source["id"]: source for source in sources if source}
        with self.connect() as conn:
            for source_id, source_type in by_source.items():
                source = source_info.get(source_id) or {}
                if source_type == "mymovies" and not source.get("config", {}).get("remote_enabled"):
                    continue
                applicable = {k: v for k, v in changes.items() if k in WRITABLE_FIELDS[source_type]}
                if not applicable:
                    continue
                row = conn.execute(
                    "SELECT id,changes FROM writeback_pending WHERE work_id=? AND source_id=?",
                    (work_id, source_id),
                ).fetchone()
                pending = json.loads(row["changes"]) if row else {}
                # Clear local-only resets while preserving unrelated failed fields.
                for key, value in applicable.items():
                    if value is None and key != "user_rating":
                        pending.pop(key, None)
                    else:
                        pending[key] = value
                if row:
                    if pending:
                        conn.execute(
                            "UPDATE writeback_pending SET changes=?,updated_at=?,last_error=NULL "
                            "WHERE id=?",
                            (encode(pending), now(), row["id"]),
                        )
                    else:
                        conn.execute("DELETE FROM writeback_pending WHERE id=?", (row["id"],))
                elif pending:
                    timestamp = now()
                    conn.execute(
                        "INSERT INTO writeback_pending "
                        "(id,work_id,source_id,changes,created_at,updated_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (str(uuid4()), work_id, source_id, encode(pending), timestamp, timestamp),
                    )

    def pending_writebacks(self, *, pending_id: str | None = None, limit: int = 200) -> list[dict]:
        with self.connect() as conn:
            where = "WHERE p.id=?" if pending_id else ""
            args = (pending_id,) if pending_id else (min(max(limit, 1), 500),)
            rows = conn.execute(
                "SELECT p.*,w.title AS media_title,s.name AS source_name,"
                "s.type AS source_type FROM writeback_pending p "
                "JOIN works w ON w.id=p.work_id "
                "JOIN sources s ON s.id=p.source_id "
                + where
                + " ORDER BY p.updated_at DESC,p.id DESC"
                + ("" if pending_id else " LIMIT ?"),
                args,
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "media_id": row["work_id"],
                    "media_title": row["media_title"],
                    "source_id": row["source_id"],
                    "source_name": row["source_name"],
                    "source_type": row["source_type"],
                    "icon": self._source_symbol(row["source_type"]),
                    "changes": json.loads(row["changes"]),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "retry_count": row["retry_count"],
                    "last_error": row["last_error"],
                }
                for row in rows
            ]

    def writeback_pending_count(self) -> int:
        with self.connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM writeback_pending").fetchone()[0]

    def writeback_state(self, work_id: str | None = None, limit: int = 30) -> list[dict]:
        """Last upstream result per source, overlaid with unresolved pending changes."""
        with self.connect() as conn:
            return self._writeback_state_in_transaction(conn, work_id, limit)

    def _writeback_state_in_transaction(
        self, conn: sqlite3.Connection, work_id: str | None = None, limit: int = 30
    ) -> list[dict]:
        query = (
            "SELECT a.*,w.title AS media_title FROM writeback_audit a "
            "LEFT JOIN works w ON w.id=a.work_id "
            + ("WHERE a.work_id=? " if work_id else "")
            + "ORDER BY a.created_at DESC,a.rowid DESC LIMIT ?"
        )
        args = (work_id, 3000) if work_id else (3000,)
        rows = conn.execute(query, args).fetchall()
        latest = {}
        for row in rows:
            key = (row["work_id"], row["source_id"])
            if key not in latest:
                latest[key] = {
                    "media_id": row["work_id"],
                    "media_title": row["media_title"],
                    "source_id": row["source_id"],
                    "source_name": row["source_name"],
                    "source_type": row["source_type"],
                    "icon": self._source_symbol(row["source_type"]),
                    "status": row["status"],
                    "method": row["method"],
                    "updated_at": row["created_at"],
                    "pending_fields": [],
                    "message": row["message"],
                }
        pending_rows = conn.execute(
            "SELECT p.*,s.type AS source_type,s.name AS source_name,"
            "w.title AS media_title FROM writeback_pending p "
            "JOIN sources s ON s.id=p.source_id "
            "LEFT JOIN works w ON w.id=p.work_id " + ("WHERE p.work_id=?" if work_id else ""),
            (work_id,) if work_id else (),
        ).fetchall()
        for row in pending_rows:
            key = (row["work_id"], row["source_id"])
            last = latest.get(key, {})
            latest[key] = {
                "media_id": row["work_id"],
                "media_title": row["media_title"],
                "source_id": row["source_id"],
                "source_name": row["source_name"],
                "source_type": row["source_type"],
                "icon": self._source_symbol(row["source_type"]),
                "status": "pending",
                "method": last.get("method"),
                "updated_at": row["updated_at"],
                "pending_fields": sorted(json.loads(row["changes"])),
                "message": row["last_error"] or last.get("message"),
            }
        return sorted(latest.values(), key=lambda event: event["updated_at"], reverse=True)[
            :limit
        ]

    @staticmethod
    def _prune_writeback_audit(conn: sqlite3.Connection) -> None:
        """Keep only the ten newest audit rows, regardless of source or work.

        A pending update is stored separately in writeback_pending and is
        never deleted here. Both date and rowid determine stable ordering.
        """
        conn.execute(
            "DELETE FROM writeback_audit WHERE rowid NOT IN ("
            "SELECT rowid FROM writeback_audit "
            "ORDER BY created_at DESC,rowid DESC LIMIT ?)",
            (WRITEBACK_AUDIT_MAX_ENTRIES,),
        )

    def record_writebacks(
        self, work_id: str, changes: dict, results: list[dict], *, replay: bool = False
    ) -> None:
        """Atomically record remote outcomes and clear ONLY delivered queue fields."""
        if not results:
            return
        fields = encode(sorted(changes))
        with self.connect() as conn:
            for result in results:
                source_id = result["source_id"]
                row = conn.execute(
                    "SELECT id,changes FROM writeback_pending WHERE work_id=? AND source_id=?",
                    (work_id, source_id),
                ).fetchone()
                if row:
                    queued = json.loads(row["changes"])
                    if result["status"] == "updated":
                        for field, value in changes.items():
                            if field in queued and queued[field] == value:
                                queued.pop(field)
                        if queued:
                            conn.execute(
                                "UPDATE writeback_pending SET changes=?,updated_at=?,last_error=NULL "
                                "WHERE id=?",
                                (encode(queued), now(), row["id"]),
                            )
                        else:
                            conn.execute("DELETE FROM writeback_pending WHERE id=?", (row["id"],))
                    else:
                        conn.execute(
                            "UPDATE writeback_pending SET last_error=?,updated_at=?,"
                            "retry_count=retry_count+? WHERE id=?",
                            (result.get("message"), now(), int(replay), row["id"]),
                        )
                conn.execute(
                    "INSERT INTO writeback_audit "
                    "(id,work_id,source_id,source_name,source_type,created_at,status,"
                    "method,attempts,fields,message) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        str(uuid4()),
                        work_id,
                        source_id,
                        result["source_name"],
                        result["source_type"],
                        now(),
                        result["status"],
                        result.get("method"),
                        encode(result.get("attempts", [])),
                        fields,
                        result.get("message"),
                    ),
                )
            # Run once after the batch, within the same write transaction.
            self._prune_writeback_audit(conn)

    def writeback_history(
        self, *, work_id: str | None = None, source_id: str | None = None, limit: int = 50
    ) -> list[dict]:
        if not work_id and not source_id:
            raise ValueError("A media or a source ID is required.")
        column = "work_id" if work_id else "source_id"
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT a.*,w.title AS media_title FROM writeback_audit a "
                f"LEFT JOIN works w ON w.id=a.work_id WHERE a.{column}=? "
                "ORDER BY a.created_at DESC,a.rowid DESC LIMIT ?",
                (work_id or source_id, min(max(1, limit), 200)),
            ).fetchall()
            return [
                {
                    **dict(row),
                    "attempts": json.loads(row["attempts"]),
                    "fields": json.loads(row["fields"]),
                }
                for row in rows
            ]
