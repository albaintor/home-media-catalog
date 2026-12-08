def _set(client, admin, kind, item_id, favorite=True):
    return client.post(
        "/api/v1/favorites",
        json={"kind": kind, "id": item_id, "favorite": favorite},
        headers=admin,
    )


def test_favorites_are_idempotent_and_typed(client, admin):
    assert client.get("/api/v1/favorites", headers=admin).json() == []

    for _ in range(2):
        assert _set(client, admin, "media", "work-1").status_code == 204
    assert _set(client, admin, "list", "list-1").status_code == 204
    # Automatic collection IDs are names and may contain slashes or spaces.
    assert _set(client, admin, "collection", "Alien / Aliens Collection").status_code == 204
    assert _set(client, admin, "person", "p-1").status_code == 422
    assert _set(client, admin, "media", "").status_code == 422

    items = client.get("/api/v1/favorites", headers=admin).json()
    assert [(item["kind"], item["id"]) for item in items] == [
        ("media", "work-1"), ("list", "list-1"), ("collection", "Alien / Aliens Collection"),
    ]
    assert all(item["added_at"] for item in items)

    # Replayed removals of an already removed favorite still succeed.
    for _ in range(2):
        assert _set(client, admin, "list", "list-1", favorite=False).status_code == 204
    items = client.get("/api/v1/favorites", headers=admin).json()
    assert [(item["kind"], item["id"]) for item in items] == [
        ("media", "work-1"), ("collection", "Alien / Aliens Collection"),
    ]


def test_favorites_require_authentication(client):
    assert client.get("/api/v1/favorites").status_code == 401
    assert client.post(
        "/api/v1/favorites", json={"kind": "media", "id": "work-1"}
    ).status_code == 401
