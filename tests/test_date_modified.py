from datetime import UTC, datetime, timedelta

from home_media_catalog.connectors.base import Record


def seed(store):
    source = store.save_source({"name": "Kodi", "type": "kodi"})
    records = [
        Record(str(i), "movie", name, identifiers={"imdb": f"tt765432{i}"})
        for i, name in enumerate(["Alpha", "Bravo", "Charlie"])
    ]
    store.apply_snapshot(source["id"], records)
    ids = {item["title"]: item["id"] for item in store.media()["items"]}
    return source["id"], records, ids


def test_creation_sets_modification_date(store):
    seed(store)
    assert all(item["date_modified"] is not None for item in store.media()["items"])


def test_personal_edit_uses_device_time_and_sorts_first(client, admin):
    store = client.app.state.store
    _, _, ids = seed(store)
    edited = (datetime.now(UTC) - timedelta(hours=2)).replace(microsecond=0)
    with store.connect() as conn:
        conn.execute("UPDATE works SET date_modified=?", ((edited - timedelta(days=1)).isoformat(),))
    response = client.patch(
        f"/api/v1/media/{ids['Alpha']}/personal",
        headers={**admin, "X-Modified-At": edited.isoformat().replace("+00:00", "Z")},
        json={"user_rating": 8},
    )
    assert response.status_code == 200
    page = client.get(
        "/api/v1/media?sort=date_modified&order=desc", headers=admin
    ).json()
    assert page["items"][0]["id"] == ids["Alpha"]
    assert page["items"][0]["date_modified"] == edited.isoformat()


def test_modification_date_never_moves_backwards_or_to_the_future(client, admin):
    store = client.app.state.store
    _, _, ids = seed(store)
    path = f"/api/v1/media/{ids['Bravo']}/personal"
    client.patch(path, headers=admin, json={"watched": True})
    latest = store.detail(ids["Bravo"])["date_modified"]
    older = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    client.patch(path, headers={**admin, "X-Modified-At": older}, json={"watched": False})
    assert store.detail(ids["Bravo"])["date_modified"] == latest
    future = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    client.patch(path, headers={**admin, "X-Modified-At": future}, json={"watched": True})
    assert store.detail(ids["Bravo"])["date_modified"] <= datetime.now(UTC).isoformat()


def test_changed_source_edition_modifies_existing_work_only(store):
    source_id, records, ids = seed(store)
    with store.connect() as conn:
        conn.execute("UPDATE works SET date_modified=?", ("2000-01-01T00:00:00+00:00",))
    records[2] = Record("2", "movie", "Charlie", watched=True,
                        identifiers={"imdb": "tt7654322"})
    store.apply_snapshot(source_id, records + [Record("3", "movie", "Delta")])
    rows = {item["title"]: item for item in store.media()["items"]}
    assert rows["Charlie"]["date_modified"] > "2000-01-01T00:00:00+00:00"
    assert rows["Delta"]["date_modified"] > "2000-01-01T00:00:00+00:00"
    assert rows["Alpha"]["date_modified"] == "2000-01-01T00:00:00+00:00"


def test_rescan_preserves_modification_date(store):
    source_id, records, ids = seed(store)
    store.update_personal(ids["Alpha"], {"user_rating": 7})
    stamp = store.detail(ids["Alpha"])["date_modified"]
    store.apply_snapshot(source_id, records)
    assert store.detail(ids["Alpha"])["date_modified"] == stamp


def test_web_interface_offers_modification_sort(client):
    page = client.get("/").text
    assert '<option value="date_modified">Date de modification</option>' in page
    assert '"Date de modification": "Date modified"' in client.get("/static/i18n.js").text



def test_metadata_refresh_and_same_personal_state_do_not_touch(store):
    source_id, records, ids = seed(store)
    store.update_personal(ids["Alpha"], {"user_rating": 7})
    with store.connect() as conn:
        conn.execute("UPDATE works SET date_modified=? WHERE id=?",
                     ("2000-01-01T00:00:00+00:00", ids["Alpha"]))
    stamp = store.detail(ids["Alpha"])["date_modified"]
    records[0].plot = "Refreshed plot"
    records[0].rating = 9
    records[0].poster = ["https://example.com/poster.jpg"]
    store.apply_snapshot(source_id, records)
    store.update_personal(ids["Alpha"], {"user_rating": 7})
    store.set_custom_title(ids["Alpha"], "Custom")
    assert store.detail(ids["Alpha"])["date_modified"] == stamp



def test_new_source_and_episode_personal_change_only(store):
    source = store.save_source({"name": "Kodi", "type": "kodi"})
    records = [
        Record("show", "tvshow", "Series", identifiers={"imdb": "tt7654999"}),
        Record("e1", "episode", "Episode 1", parent_key="show", season=1, episode=1),
    ]
    store.apply_snapshot(source["id"], records)
    with store.connect() as conn:
        ids = {row["title"]: row["id"] for row in conn.execute("SELECT id,title FROM works")}
        conn.execute("UPDATE works SET date_modified='2000-01-01T00:00:00+00:00'")
    baseline = store.detail(ids["Series"])["date_modified"]
    records.append(Record("e2", "episode", "Episode 2", parent_key="show", season=1, episode=2))
    store.apply_snapshot(source["id"], records)
    assert store.detail(ids["Series"])["date_modified"] == baseline
    store.update_personal(ids["Episode 1"], {"watched": True})
    assert store.detail(ids["Series"])["date_modified"] > baseline
    with store.connect() as conn:
        conn.execute("UPDATE works SET date_modified=? WHERE id=?", (baseline, ids["Series"]))
    physical = store.save_source({"name": "Collection", "type": "clz"})
    store.apply_snapshot(physical["id"], [
        Record("disc", "tvshow", "Series", identifiers={"imdb": "tt7654999"})
    ])
    assert store.detail(ids["Series"])["date_modified"] > baseline


def test_manual_dates_survive_reimport_and_may_move_backwards(client, admin):
    store = client.app.state.store
    source_id, records, ids = seed(store)
    response = client.patch(
        f"/api/v1/media/{ids['Alpha']}/metadata", headers=admin,
        json={"date_added": "2015-03-04T05:06:07Z", "date_modified": "2016-01-02T03:04:05Z"},
    )
    assert response.status_code == 200
    detail = store.detail(ids["Alpha"])
    assert detail["date_added"] == "2015-03-04T05:06:07+00:00"
    assert detail["date_modified"] == "2016-01-02T03:04:05+00:00"
    store.apply_snapshot(source_id, records)
    assert store.detail(ids["Alpha"])["date_added"] == "2015-03-04T05:06:07+00:00"
    invalid = client.patch(f"/api/v1/media/{ids['Alpha']}/metadata", headers=admin,
                           json={"date_added": "not a date"})
    assert invalid.status_code == 422
