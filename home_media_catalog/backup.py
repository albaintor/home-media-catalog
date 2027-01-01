"""Portable JSON library backups. Never export authentication or connection secrets."""

import json
import sqlite3

from .utils import fold, now

FORMAT = "home-kodi-library"
FORMAT_VERSION = 1
SCHEMA_VERSION = 2
MAX_BACKUP_BYTES = 512 * 1024 * 1024

# Parent rows precede dependants; generated FTS and transient state are rebuilt.
TABLES = (
    "sources",
    "works",
    "records",
    "identifiers",
    "personal",
    "enrichment",
    "lists",
    "list_items",
    "work_person_ids",
    "work_person_names",
    "catalogue_meta",
    "players",
)
# Collection index tables include manually managed groups; older backups omit them.
COLLECTION_TABLES = ("collections", "collection_items")

# New catalogue relations are optional on import for compatibility with
# previously exported schema-v2 backups. Unlike transient playback settings,
# per-edition resume positions and role indexes must survive a restore.
OPTIONAL_CATALOGUE_TABLES = (
    "playback_resume",
    "work_person_roles",
    "streaming_state",
    "favorites",
    "liked_people",
)

# Music tables (added later). Older backups without them remain importable.
MUSIC_TABLES = (
    "music_artists",
    "music_artist_sources",
    "music_albums",
    "music_album_artists",
    "music_album_editions",
    "music_tracks",
)
SECRETS = {"password", "remote_api_key", "api_key", "access_token", "token", "secret"}


def _without_secrets(config: str) -> str:
    value = json.loads(config)
    if not isinstance(value, dict):
        raise ValueError("Invalid connection configuration.")
    return json.dumps(
        {key: ("" if key.lower() in SECRETS else item) for key, item in value.items()},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def export_backup(store) -> dict:
    """A consistent transactional snapshot; device tokens and writeback queues stay private."""
    with store.connect() as conn:
        conn.execute("BEGIN")
        tables = {}
        for table in TABLES + COLLECTION_TABLES + OPTIONAL_CATALOGUE_TABLES + MUSIC_TABLES:
            rows = [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]
            if table in ("sources", "players"):
                for row in rows:
                    row["config"] = _without_secrets(row["config"])
            tables[table] = rows
        return {
            "format": FORMAT,
            "version": FORMAT_VERSION,
            "schema_version": SCHEMA_VERSION,
            "exported_at": now(),
            "credentials_omitted": True,
            "tables": tables,
        }


def import_backup(store, document: object) -> tuple[list[str], list[str]]:
    """Atomically replace catalogue data. Preserve existing paired-device access."""
    if not isinstance(document, dict) or document.get("format") != FORMAT:
        raise ValueError("Not a Home Media Catalog backup.")
    if (
        document.get("version") != FORMAT_VERSION
        or document.get("schema_version") != SCHEMA_VERSION
    ):
        raise ValueError("Unsupported backup format or database schema.")
    tables = document.get("tables")
    if (
        not isinstance(tables, dict)
        or set(tables) - set(MUSIC_TABLES) - set(COLLECTION_TABLES) - set(OPTIONAL_CATALOGUE_TABLES) != set(TABLES)
        or ("collection_items" in tables) != ("collections" in tables)
    ):
        raise ValueError("Backup is missing required catalogue tables.")
    restored = (
        TABLES
        + tuple(t for t in COLLECTION_TABLES if t in tables)
        + tuple(t for t in OPTIONAL_CATALOGUE_TABLES if t in tables)
        + tuple(t for t in MUSIC_TABLES if t in tables)
    )
    if any(
        not isinstance(tables[name], list) or any(not isinstance(row, dict) for row in tables[name])
        for name in restored
    ):
        raise ValueError("Invalid backup table data.")

    with store.connect() as conn:
        columns = {
            name: {column["name"] for column in conn.execute(f"PRAGMA table_info({name})")}
            for name in restored
        }
        for table in restored:
            for row in tables[table]:
                if not row or set(row) - columns[table]:
                    raise ValueError(f"Invalid columns in backup table {table}.")
                # No binary blobs or nested objects should reach SQLite bind parameters.
                if any(
                    not isinstance(value, (str, int, float, type(None), bool))
                    for value in row.values()
                ):
                    raise ValueError(f"Invalid value in backup table {table}.")

        old_lists = [row["id"] for row in conn.execute("SELECT id FROM lists")]
        existing_secrets = {}
        for table in ("sources", "players"):
            existing_secrets[table] = {
                row["id"]: json.loads(row["config"])
                for row in conn.execute(f"SELECT id,config FROM {table}")
            }
        if conn.execute(
            "SELECT 1 FROM jobs WHERE status IN ('pending','running') LIMIT 1"
        ).fetchone():
            raise RuntimeError("Wait for active imports or synchronizations to finish.")

        # A single write transaction prevents partially restored catalogues.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("PRAGMA defer_foreign_keys=ON")
        try:
            for table in (
                "favorites",
                "liked_people",
                "streaming_state",
                "music_tracks_fts",
                "music_albums_fts",
                "music_artists_fts",
                "music_tracks",
                "music_album_editions",
                "music_album_artists",
                "music_albums",
                "music_artist_sources",
                "music_artists",
                "writeback_pending",
                "writeback_audit",
                "jobs",
                "collection_items",
                "collections",
                "list_items",
                "lists",
                "personal",
                "enrichment",
                "identifiers",
                "playback_resume",
                "work_person_roles",
                "work_person_ids",
                "work_person_names",
                "records",
                "players",
                "works_fts",
                "works_title_fts",
                "works",
                "sources",
                "catalogue_meta",
            ):
                conn.execute(f"DELETE FROM {table}")

            for table in restored:
                for original in tables[table]:
                    row = dict(original)
                    if table in ("sources", "players"):
                        config = json.loads(row["config"])
                        if not isinstance(config, dict):
                            raise ValueError("Invalid connection configuration.")
                        # Restore passwords only when the identical connection already
                        # exists locally; backups never contain those credentials.
                        previous = existing_secrets[table].get(row["id"], {})
                        if all(
                            config.get(key) == previous.get(key)
                            for key in ("host", "port", "username", "tls")
                        ):
                            for key in SECRETS:
                                if key in previous and not config.get(key):
                                    config[key] = previous[key]
                        row["config"] = (
                            _without_secrets(json.dumps(config))
                            if not previous
                            else json.dumps(config, ensure_ascii=False, separators=(",", ":"))
                        )
                    names = list(row)
                    marks = ",".join("?" for _ in names)
                    conn.execute(
                        f"INSERT INTO {table} ({','.join(names)}) VALUES ({marks})",
                        [row[name] for name in names],
                    )

            # Restore membership timestamps after insert triggers have run.
            # Old backups deliberately retain NULL instead of the restore date.
            for table, keys, fields in (
                ("list_items", ("list_id", "work_id"), ("added_at",)),
                ("collection_items", ("collection_id", "work_id"), ("added_at",)),
                ("lists", ("id",), ("updated_at",)),
                ("collections", ("id",), ("created_at", "updated_at")),
            ):
                if table not in restored:
                    continue
                assignments = ",".join(f"{field}=?" for field in fields)
                predicate = " AND ".join(f"{key}=?" for key in keys)
                conn.executemany(
                    f"UPDATE {table} SET {assignments} WHERE {predicate}",
                    ([row.get(field) for field in fields] + [row[key] for key in keys]
                     for row in tables[table]),
                )

            # Legacy backups have no positions; use the chronological default.
            if "collection_items" in restored and any("position" not in row for row in tables["collection_items"]):
                conn.execute("""WITH ranked AS (
                        SELECT ci.collection_id,ci.work_id,ROW_NUMBER() OVER (PARTITION BY ci.collection_id ORDER BY
                                 (w.year IS NULL OR w.year<=0),w.year,w.sort_title,w.id)-1 AS pos
                        FROM collection_items ci JOIN works w ON w.id=ci.work_id
                        JOIN collections c ON c.id=ci.collection_id WHERE c.is_manual=1
                    )
                    UPDATE collection_items SET position=ranked.pos FROM ranked
                    WHERE collection_items.collection_id=ranked.collection_id AND collection_items.work_id=ranked.work_id""")
            # Older schema-v2 backups predate the role-aware search index.
            # Rebuild it from original editions and enrichments instead of
            # silently losing role-based people search after a restore.
            if "work_person_roles" not in restored:
                from .store import person_roles

                for original in conn.execute("SELECT work_id,payload FROM records"):
                    payload = json.loads(original["payload"])
                    metadata = payload.get("metadata") or {}
                    if not isinstance(metadata, dict):
                        continue
                    for field in ("people", "cast"):
                        conn.executemany(
                            "INSERT OR IGNORE INTO work_person_roles VALUES(?,?,?)",
                            person_roles(original["work_id"], metadata.get(field)),
                        )
                    director = metadata.get("director") or ""
                    if isinstance(director, str):
                        conn.executemany(
                            "INSERT OR IGNORE INTO work_person_roles VALUES(?,?,?)",
                            (
                                (original["work_id"], fold(name.strip()), "director")
                                for name in director.split(" / ")
                                if name.strip()
                            ),
                        )
                for original in conn.execute("SELECT work_id,payload FROM enrichment"):
                    payload = json.loads(original["payload"])
                    conn.executemany(
                        "INSERT OR IGNORE INTO work_person_roles VALUES(?,?,?)",
                        person_roles(original["work_id"], payload.get("people")),
                    )

            # Thumbnail revision must differ even when restoring the same list ID.
            conn.execute("UPDATE lists SET revision=revision+1")
            if "collections" in tables:
                conn.execute("UPDATE collections SET revision=revision+1")
            else:
                # Older backups had no collection tables. Rebuild the imported
                # index on the next catalogue initialization.
                conn.execute(
                    "DELETE FROM catalogue_meta WHERE key='collections_index_v1'"
                )
            conn.executemany(
                "INSERT INTO works_fts(work_id,search_text) VALUES(?,?)",
                (
                    (row["id"], row["search_text"])
                    for row in conn.execute("SELECT id,search_text FROM works")
                ),
            )
            conn.executemany(
                "INSERT INTO works_title_fts(work_id,titles) VALUES(?,?)",
                (
                    (row["id"], fold(" ".join(filter(None, (row["title"], row["original_title"])))))
                    for row in conn.execute("SELECT id,title,original_title FROM works")
                ),
            )
            # Music search indexes are derived data.
            conn.execute(
                "INSERT INTO music_artists_fts(rowid,text) SELECT rid,name FROM music_artists"
            )
            conn.executemany(
                "INSERT INTO music_albums_fts(rowid,text) VALUES(?,?)",
                (
                    (row["rid"], fold(" ".join(filter(None, (row["title"], row["artist_name"])))))
                    for row in conn.execute("SELECT rid,title,artist_name FROM music_albums")
                ),
            )
            conn.executemany(
                "INSERT INTO music_tracks_fts(rowid,text) VALUES(?,?)",
                (
                    (
                        row["rid"],
                        fold(
                            " ".join(
                                filter(None, (row["title"], row["artist_name"], row["album_title"]))
                            )
                        ),
                    )
                    for row in conn.execute(
                        "SELECT rid,title,artist_name,album_title FROM music_tracks"
                    )
                ),
            )
            # Backups older than data model 17 carry work states computed with
            # the previous playback rules: recompute them in this transaction,
            # after the search indexes exist (a rebuild replaces their rows).
            from .store import Store

            Store.apply_playback_precedence(conn)
            if conn.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Backup contains broken media or list references.")
            new_lists = [row["id"] for row in conn.execute("SELECT id FROM lists")]
        except (sqlite3.Error, TypeError, KeyError, json.JSONDecodeError) as exc:
            raise ValueError("Invalid or inconsistent backup data.") from exc
        return old_lists, new_lists
