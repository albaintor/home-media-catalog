def _set(client, admin, key, liked=True, **extra):
    return client.post(
        "/api/v1/people/likes",
        json={"key": key, "name": extra.pop("name", "Tom Hanks"), "liked": liked, **extra},
        headers=admin,
    )


def test_liked_people_are_idempotent(client, admin):
    assert client.get("/api/v1/people/likes", headers=admin).json() == []

    for _ in range(2):
        assert _set(client, admin, "tmdb:31", tmdb_id="31",
                    thumbnail="https://image.tmdb.org/t/p/w185/a.jpg").status_code == 204
    assert _set(client, admin, "name:meryl streep", name="Meryl Streep").status_code == 204
    assert _set(client, admin, "", name="Nobody").status_code == 422

    items = client.get("/api/v1/people/likes", headers=admin).json()
    assert {item["key"] for item in items} == {"tmdb:31", "name:meryl streep"}
    hanks = next(item for item in items if item["key"] == "tmdb:31")
    assert hanks["tmdb_id"] == "31" and hanks["thumbnail"].endswith("/a.jpg")
    assert all(item["added_at"] for item in items)

    # A replayed like keeps metadata it does not carry.
    assert _set(client, admin, "tmdb:31").status_code == 204
    hanks = next(item for item in client.get("/api/v1/people/likes", headers=admin).json()
                 if item["key"] == "tmdb:31")
    assert hanks["thumbnail"].endswith("/a.jpg")

    for _ in range(2):
        assert _set(client, admin, "tmdb:31", liked=False).status_code == 204
    items = client.get("/api/v1/people/likes", headers=admin).json()
    assert [item["key"] for item in items] == ["name:meryl streep"]


def test_liked_people_require_authentication(client):
    assert client.get("/api/v1/people/likes").status_code == 401
    assert client.post(
        "/api/v1/people/likes", json={"key": "tmdb:1", "name": "A"}
    ).status_code == 401
