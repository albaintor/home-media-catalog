"""TMDB genres fill works whose sources (Streaming references) have none."""

from uuid import uuid4

from home_media_catalog.connectors.base import Record
from home_media_catalog.models import InternalMediaInput


def _device_item(media_id, **changes):
    return {
        "media_id": media_id, "tmdb_id": "4400", "people": [], "trailers": [],
        "external_ids_checked": True,
        **changes,
    }


def test_streaming_reference_keeps_supplied_genres(store):
    data = InternalMediaInput(
        id=str(uuid4()), title="Série streaming", kind="tvshow", tmdb_id="92201",
        streaming_reference=True, genres=["Drame", "Mystère", "Drame"],
    ).model_dump()
    created = store.save_internal_media(data)
    assert store.detail(created["id"])["genres"] == ["Drame", "Mystère"]


def test_device_tmdb_genres_fill_only_a_genreless_work(store):
    created = store.save_internal_media({
        "id": str(uuid4()), "title": "Film streaming", "kind": "movie",
        "tmdb_id": "4400", "format": "", "streaming_reference": True,
    })
    work_id = created["id"]
    assert store.detail(work_id)["genres"] == []
    assert work_id in store.tmdb_enrichment_candidates()

    result = store.merge_device_tmdb_enrichment([
        _device_item(work_id, tmdb_genres=["Science-Fiction", "Action"])
    ])
    assert result["accepted"] == [work_id]
    assert store.detail(work_id)["genres"] == ["Action", "Science-Fiction"]
    assert work_id not in store.tmdb_enrichment_candidates()


def test_source_and_override_genres_win_over_tmdb(store):
    source = store.save_source({"name": "CLZ", "type": "clz"})["id"]
    store.apply_snapshot(source, [Record(
        "disc", "movie", "Film CLZ", identifiers={"tmdb": "4400"}, genres=["Comédie"],
    )])
    work_id = store.media(source_type="clz")["items"][0]["id"]
    store.merge_device_tmdb_enrichment([_device_item(work_id, tmdb_genres=["Drame"])])
    assert store.detail(work_id)["genres"] == ["Comédie"]


def test_empty_tmdb_genres_end_the_backfill(store):
    created = store.save_internal_media({
        "id": str(uuid4()), "title": "Sans genre", "kind": "movie",
        "tmdb_id": "4400", "format": "", "streaming_reference": True,
    })
    work_id = created["id"]
    # An older client without genre support leaves the work eligible.
    store.merge_device_tmdb_enrichment([_device_item(work_id)])
    assert work_id in store.tmdb_enrichment_candidates()
    store.merge_device_tmdb_enrichment([_device_item(work_id, tmdb_genres=[])])
    assert work_id not in store.tmdb_enrichment_candidates()
    assert store.detail(work_id)["genres"] == []
