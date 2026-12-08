def test_favorites_are_idempotent_and_typed(client, admin):
    assert client.get("/api/v1/favorites", headers=admin).json() == []

    for _ in range(2):
        assert client.put("/api/v1/favorites/media/work-1", headers=admin).status_code == 204
    assert client.put("/api/v1/favorites/list/list-1", headers=admin).status_code == 204
    assert client.put("/api/v1/favorites/collection/manual-1", headers=admin).status_code == 204
    assert client.put("/api/v1/favorites/person/p-1", headers=admin).status_code == 422

    items = client.get("/api/v1/favorites", headers=admin).json()
    assert [(item["kind"], item["id"]) for item in items] == [
        ("media", "work-1"), ("list", "list-1"), ("collection", "manual-1"),
    ]
    assert all(item["added_at"] for item in items)

    # Replayed removals of an already removed favorite still succeed.
    for _ in range(2):
        assert client.delete("/api/v1/favorites/list/list-1", headers=admin).status_code == 204
    items = client.get("/api/v1/favorites", headers=admin).json()
    assert [(item["kind"], item["id"]) for item in items] == [
        ("media", "work-1"), ("collection", "manual-1"),
    ]


def test_favorites_require_authentication(client):
    assert client.get("/api/v1/favorites").status_code == 401
    assert client.put("/api/v1/favorites/media/work-1").status_code == 401
