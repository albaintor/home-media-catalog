"""Manual collections override imported memberships and remain stable after synchronization."""

from home_media_catalog.backup import export_backup, import_backup
from home_media_catalog.connectors.base import Record


def _seed(store):
    source = store.save_source({"name": "Physical library", "type": "clz"})["id"]
    records = [
        Record("film-a", "movie", "Film A", year=2017, collections=["Kodi Saga"]),
        Record("series-b", "tvshow", "Series B", year=2021, collections=["Kodi Saga"]),
        Record("film-c", "movie", "Film C", year=2023, collections=["Other Saga"]),
    ]
    store.apply_snapshot(source, records)
    ids = {item["title"]: item["id"] for item in store.media(limit=50)["items"]}
    return source, records, ids


def test_manual_collection_is_prioritized_and_survives_imports(store):
    source, records, ids = _seed(store)
    manual = store.save_manual_collection("Mixed favourites")
    assert manual["is_manual"] is True
    assert manual["item_count"] == 0

    added = store.add_manual_collection_items(
        manual["id"], [ids["Film A"], ids["Series B"], ids["Film A"]]
    )
    assert added == {"added": 2, "already_present": 0, "total_requested": 2}
    duplicate = store.add_manual_collection_items(manual["id"], [ids["Film A"]])
    assert duplicate["added"] == 0
    assert duplicate["already_present"] == 1

    manual_page = store.media(collection_id=manual["id"], limit=20)
    assert manual_page["total"] == 2
    assert {item["kind"] for item in manual_page["items"]} == {"movie", "tvshow"}
    assert store.media(collection_id=manual["id"], kind="movie")["total"] == 1
    assert store.media(collection_id=manual["id"], kind="tvshow")["total"] == 1
    for item in manual_page["items"]:
        assert item["collections"] == ["Mixed favourites"]
        assert item["manual_collection_ids"] == [manual["id"]]
    assert store.media(collection="Kodi Saga")["total"] == 0

    # A later provider rescan may change its own labels, not manually chosen membership.
    store.apply_snapshot(source, records)
    assert store.media(collection_id=manual["id"])["total"] == 2
    assert store.collection_index()[0]["id"] == manual["id"]

    assert store.remove_manual_collection_item(manual["id"], ids["Film A"])
    assert not store.remove_manual_collection_item(manual["id"], ids["Film A"])
    assert store.media(collection_id=manual["id"])["total"] == 1
    assert store.media(collection="Kodi Saga")["total"] == 1
    assert store.remove_manual_collection_item(manual["id"], ids["Series B"])
    assert next(row for row in store.collection_index() if row["id"] == manual["id"])["item_count"] == 0
    store.delete_manual_collection(manual["id"])
    assert store.media()["total"] == 3



def test_multiple_manual_memberships_and_external_overlap_flag(store):
    source, records, ids = _seed(store)
    first = store.save_manual_collection("Favourites")
    second = store.save_manual_collection("To rewatch")
    movie_id = ids["Film A"]
    assert store.add_manual_collection_items(first["id"], [movie_id])["added"] == 1
    assert store.add_manual_collection_items(second["id"], [movie_id])["added"] == 1

    grouped = {c["name"]: c for c in store.collection_index()}
    assert grouped["Kodi Saga"]["has_manual_overlap"] is True
    assert grouped["Other Saga"]["has_manual_overlap"] is False
    assert grouped["Kodi Saga"]["item_count"] == 1
    assert grouped["Favourites"]["item_count"] == 1
    assert grouped["To rewatch"]["item_count"] == 1

    summary = next(row for row in store.media()["items"] if row["id"] == movie_id)
    assert set(summary["manual_collection_ids"]) == {first["id"], second["id"]}
    assert set(summary["collections"]) == {"Favourites", "To rewatch"}
    assert store.media()["total"] == 3
    assert store.media(collection_id=first["id"])["total"] == 1
    assert store.media(collection_id=second["id"])["total"] == 1


def test_manual_collection_endpoints_and_permissions(client, admin):
    store = client.app.state.store
    _, _, ids = _seed(store)
    assert client.post("/api/v1/collections", json={"name": "Personal"}).status_code == 401

    created = client.post("/api/v1/collections", json={"name": "Personal"}, headers=admin)
    assert created.status_code == 201, created.text
    collection = created.json()
    collection_id = collection["id"]
    assert collection["is_manual"] is True
    assert client.post("/api/v1/collections", json={"name": "Personal"}, headers=admin).status_code == 409

    add = client.post(
        f"/api/v1/collections/{collection_id}/items",
        json={"media_ids": [ids["Film A"], ids["Series B"], ids["Film A"]]},
        headers=admin,
    )
    assert add.status_code == 200, add.text
    assert add.json()["added"] == 2
    summary = client.get("/api/v1/collections", headers=admin).json()
    assert next(entry for entry in summary if entry["id"] == collection_id)["item_count"] == 2
    assert client.get(
        "/api/v1/media", params={"collection_id": collection_id, "kind": "tvshow"},
        headers=admin,
    ).json()["total"] == 1

    renamed = client.patch(
        f"/api/v1/collections/{collection_id}",
        json={"name": "Personal picks"}, headers=admin,
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Personal picks"
    assert client.delete(
        f"/api/v1/collections/{collection_id}/items/{ids['Film A']}",
        headers=admin,
    ).status_code == 204
    assert client.delete(
        f"/api/v1/collections/{collection_id}", headers=admin,
    ).status_code == 204
    assert client.get("/api/v1/media", headers=admin).json()["total"] == 3


def test_manual_collections_are_in_portable_backups(store):
    _, _, ids = _seed(store)
    collection = store.save_manual_collection("My Mixed Collection")
    store.add_manual_collection_items(
        collection["id"], [ids["Film A"], ids["Series B"]]
    )
    backup = export_backup(store)
    assert "collections" in backup["tables"]
    assert "collection_items" in backup["tables"]
    store.delete_manual_collection(collection["id"])
    import_backup(store, backup)
    restored = next(
        row for row in store.collection_index() if row["id"] == collection["id"]
    )
    assert restored["item_count"] == 2
    assert restored["is_manual"] is True


def test_sort_by_original_title_with_localized_fallback(client, admin):
    """Sorting by translated titles and original titles must produce different orders."""
    store = client.app.state.store
    source = store.save_source({"name": "Title test", "type": "clz"})["id"]
    store.apply_snapshot(source, [
        Record("title-alpha", "movie", "Alpha", original_title="Zulu"),
        Record("title-beta", "movie", "Beta", original_title="Alpha"),
        Record("title-gamma", "movie", "Gamma"),
    ])
    by_localized = store.media(sort="title", order="asc", limit=10)
    by_original = store.media(sort="original_title", order="asc", limit=10)
    assert [item["title"] for item in by_localized["items"]] == [
        "Alpha", "Beta", "Gamma"
    ]
    assert [item["title"] for item in by_original["items"]] == [
        "Beta", "Gamma", "Alpha"
    ]
    response = client.get(
        "/api/v1/media",
        params={"sort": "original_title", "order": "asc"},
        headers=admin,
    )
    assert response.status_code == 200, response.text
    assert [item["title"] for item in response.json()["items"]] == [
        "Beta", "Gamma", "Alpha"
    ]


def test_existing_sqlite_collection_index_is_upgraded_without_losing_data(tmp_path):
    """Pre-manual-collections NAS databases gain is_manual without dropping rows."""
    import sqlite3

    from home_media_catalog.store import Store

    path = tmp_path / "catalogue.db"
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE collections (
                id TEXT PRIMARY KEY, name TEXT NOT NULL,
                normalized_name TEXT NOT NULL UNIQUE,
                merge_key TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1
            );
            INSERT INTO collections(id,name,normalized_name,merge_key,revision)
            VALUES('collection-existing','Existing saga','existing saga','existing saga',9);
        """)
    catalogue = Store(path)
    catalogue.initialize()
    with catalogue.connect() as connection:
        row = connection.execute(
            "SELECT id,name,revision,is_manual FROM collections WHERE id='collection-existing'"
        ).fetchone()
        assert row["name"] == "Existing saga"
        assert row["revision"] == 9
        assert row["is_manual"] == 0
    # Repeated initialization must be idempotent; beta tester upgrades
    # cannot repeatedly alter existing databases.
    catalogue.initialize()
    with catalogue.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM collections WHERE id='collection-existing'"
        ).fetchone()[0] == 1


def test_membership_dates_sort_and_cover_revisions_are_independent(store):
    _, _, ids = _seed(store)
    first, second = ids["Film A"], ids["Series B"]
    collection = store.save_manual_collection("Dated collection")
    cid = collection["id"]
    listing = store.save_list({"name": "Dated list", "description": ""})
    lid = listing["id"]
    store.add_manual_collection_items(cid, [first, second])
    store.add_list_items(lid, [first, second])
    with store.connect() as conn:
        for table, key, parent in (
            ("collection_items", "collection_id", cid),
            ("list_items", "list_id", lid),
        ):
            conn.execute(f"UPDATE {table} SET added_at=? WHERE {key}=? AND work_id=?",
                         ("2025-01-01T00:00:00+00:00", parent, first))
            conn.execute(f"UPDATE {table} SET added_at=? WHERE {key}=? AND work_id=?",
                         ("2025-02-01T00:00:00+00:00", parent, second))
    def media_ids(page):
        return [item["id"] for item in page["items"]]
    assert media_ids(store.media(collection_id=cid, sort="membership_added", order="desc")) == [second, first]
    assert media_ids(store.list_page(lid, sort="membership_added", order="asc")) == [first, second]
    snapshot = next(x for x in store.collection_index() if x["id"] == cid)
    assert snapshot["created_at"] and snapshot["updated_at"]
    assert snapshot["member_added_at"][first].startswith("2025-01")
    list_snapshot = next(x for x in store.lists() if x["id"] == lid)
    store.reorder_list(lid, [second, first], list_snapshot["revision"])
    after = next(x for x in store.lists() if x["id"] == lid)
    assert after["member_added_at"] == list_snapshot["member_added_at"]
    with store.connect() as conn:
        conn.execute("UPDATE collections SET revision=revision+1 WHERE id=?", (cid,))
        conn.execute("UPDATE collection_items SET added_at=NULL WHERE collection_id=? AND work_id=?", (cid, first))
    assert next(x for x in store.collection_index() if x["id"] == cid)["updated_at"] == snapshot["updated_at"]
    assert media_ids(store.media(collection_id=cid, sort="membership_added", order="asc")) == [second, first]


def test_manual_collection_order_revision_and_append(store):
    import pytest
    _, _, ids = _seed(store)
    group = store.save_manual_collection("Ordered")
    key = group["id"]
    a, b, c = ids["Film A"], ids["Series B"], ids["Film C"]
    store.add_manual_collection_items(key, [a, b])
    group = next(row for row in store.collection_index() if row["id"] == key)
    assert group["member_order"] == [a, b]
    store.reorder_manual_collection(key, [b, a], group["revision"])
    assert [row["id"] for row in store.media(collection_id=key, sort="position", order="asc")["items"]] == [b, a]
    with pytest.raises(RuntimeError):
        store.reorder_manual_collection(key, [a, b], group["revision"])
    store.add_manual_collection_items(key, [c])
    group = next(row for row in store.collection_index() if row["id"] == key)
    assert group["member_order"] == [b, a, c]
    with pytest.raises(ValueError):
        store.reorder_manual_collection(key, [a, a, c], group["revision"])
