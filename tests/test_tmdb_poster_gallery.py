"""TMDB poster gallery for the web media editor (iOS poster picker parity)."""

from io import BytesIO

from PIL import Image

from home_media_catalog.connectors.base import Record
from home_media_catalog.enrichment import tmdb_gallery_posters

ADMIN = "unit-test-admin-token-with-at-least-24-characters"
READ = "unit-test-reader-token-with-at-least-24-characters"


def jpeg():
    output = BytesIO()
    Image.new("RGB", (40, 60), (30, 60, 90)).save(output, format="JPEG")
    return output.getvalue()


def test_gallery_rows_are_validated_deduplicated_and_ranked():
    rows = tmdb_gallery_posters(
        {
            "posters": [
                {
                    "file_path": "/low.jpg",
                    "iso_639_1": "fr",
                    "width": 1000,
                    "height": 1500,
                    "vote_average": 4.2,
                    "vote_count": 3,
                },
                {
                    "file_path": "/best.jpg",
                    "iso_639_1": "en",
                    "width": 2000,
                    "height": 3000,
                    "vote_average": 5.5,
                    "vote_count": 9,
                },
                {"file_path": "/best.jpg", "iso_639_1": "en", "vote_average": 1},
                {"file_path": "https://evil.example/x.jpg", "vote_average": 10},
                {"file_path": "/../secret.jpg", "vote_average": 10},
                {
                    "file_path": "/neutral.jpg",
                    "iso_639_1": None,
                    "width": True,
                    "vote_average": "9",
                },
                "not a row",
            ]
        }
    )
    assert [row["file_path"] for row in rows] == ["/best.jpg", "/low.jpg", "/neutral.jpg"]
    assert rows[0]["language"] == "en"
    assert rows[2]["language"] is None
    assert rows[2]["width"] == 0 and rows[2]["vote_average"] == 0
    assert tmdb_gallery_posters({}) == []


def make_app(tmp_path, token="test-tmdb-token"):
    from home_media_catalog.app import create_app
    from home_media_catalog.settings import Settings

    app = create_app(
        Settings(data_dir=tmp_path, api_token=ADMIN, read_token=READ, tmdb_api_token=token)
    )
    store = app.state.store
    store.initialize()
    source = store.save_source({"name": "Kodi", "type": "kodi"})["id"]
    store.apply_snapshot(
        source, [Record("film", "movie", "Gallery film", year=1999, identifiers={"tmdb": "603"})]
    )
    return app, store.media()["items"][0]["id"]


def test_gallery_requires_admin_and_configured_tmdb(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    app, media_id = make_app(tmp_path, token="")
    with TestClient(app) as client:
        endpoint = f"/api/v1/media/{media_id}/artwork/tmdb-posters"
        assert client.get(endpoint, headers={"Authorization": f"Bearer {READ}"}).status_code == 403
        assert client.get(endpoint, headers={"Authorization": f"Bearer {ADMIN}"}).status_code == 503
        assert (
            client.get(
                "/api/v1/media/missing/artwork/tmdb-posters",
                headers={"Authorization": f"Bearer {ADMIN}"},
            ).status_code
            == 404
        )


def test_gallery_lists_posters_and_chosen_poster_becomes_custom_artwork(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    app, media_id = make_app(tmp_path)
    requested = []

    async def gallery(detail, token):
        assert detail["identifiers"]["tmdb"] == ["603"]
        assert token == "test-tmdb-token"
        return {
            "tmdb_id": "603",
            "kind": "movie",
            "posters": [
                {
                    "file_path": "/chosen.jpg",
                    "language": "fr",
                    "width": 1000,
                    "height": 1500,
                    "vote_average": 5.3,
                    "vote_count": 4,
                }
            ],
        }

    async def artwork(candidates, *, persist=True):
        requested.append((candidates, persist))
        return jpeg(), "image/jpeg"

    monkeypatch.setattr("home_media_catalog.app.tmdb_poster_gallery", gallery)
    monkeypatch.setattr(app.state.artwork, "get", artwork)
    admin = {"Authorization": f"Bearer {ADMIN}"}
    with TestClient(app) as client:
        listed = client.get(f"/api/v1/media/{media_id}/artwork/tmdb-posters", headers=admin)
        assert listed.status_code == 200, listed.text
        assert listed.json()["posters"][0]["file_path"] == "/chosen.jpg"
        endpoint = f"/api/v1/media/{media_id}/artwork/tmdb-poster"
        # Only TMDB CDN paths are accepted; never an arbitrary URL.
        for invalid in ("https://evil.example/x.jpg", "/../x.jpg", "chosen.jpg"):
            assert (
                client.post(endpoint, headers=admin, json={"file_path": invalid}).status_code == 422
            )
        assert (
            client.post(
                endpoint,
                headers={"Authorization": f"Bearer {READ}"},
                json={"file_path": "/chosen.jpg"},
            ).status_code
            == 403
        )
        chosen = client.post(endpoint, headers=admin, json={"file_path": "/chosen.jpg"})
        assert chosen.status_code == 200, chosen.text
        assert chosen.json()["has_custom_poster"] is True
    assert (["https://image.tmdb.org/t/p/w780/chosen.jpg"], False) in requested
    store = app.state.store
    reference = store.artwork(media_id, "poster")[0]
    assert reference.startswith("hmc-poster://")
    stored = app.state.artwork.uploads / (reference.removeprefix("hmc-poster://") + ".jpg")
    assert stored.read_bytes() == jpeg()


def test_non_jpeg_tmdb_download_is_rejected(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    app, media_id = make_app(tmp_path)

    async def artwork(candidates, *, persist=True):
        return b"\x89PNG\r\n\x1a\n", "image/png"

    monkeypatch.setattr(app.state.artwork, "get", artwork)
    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/media/{media_id}/artwork/tmdb-poster",
            headers={"Authorization": f"Bearer {ADMIN}"},
            json={"file_path": "/poster.png"},
        )
        assert response.status_code == 415
    assert not app.state.store.detail(media_id)["has_custom_poster"]
