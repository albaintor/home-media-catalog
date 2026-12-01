"""Web parity with the iOS 2.8–2.9 catalogue, collections, artwork and News tab."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "home_media_catalog" / "static"


def read(name):
    return (STATIC / name).read_text(encoding="utf-8")


def test_catalogue_browse_options_match_ios_filters():
    html, script = read("index.html"), read("app.js")
    for control in (
        "section-by",
        "sort-original-title",
        "collection-year-ascending",
        "show-original-titles",
        "show-public-rating",
        "show-user-rating",
        "show-popularity",
        "show-streaming-personal",
        "show-fast-scroll",
        "fast-scroll-left",
        "fast-scroll-rail",
    ):
        assert f'id="{control}"' in html
    assert '<option value="popularity">Popularité</option>' in html
    for marker in (
        "include_streaming_personal",
        "'original_title'",
        "fast_scroll_target",
        "function catalogueSections",
        "function posterBadges",
        "if(field==='popularity')",
        "state.collectionYearAscending",
        "state.order=sort==='title'||sort==='year'?'asc':'desc'",
    ):
        assert marker in script


def test_collection_and_list_browsers_and_recent_destinations():
    html, script = read("index.html"), read("app.js")
    assert 'id="collections-button"' in html and 'id="collections-dialog"' in html
    for marker in (
        "function sortContainers",
        "function openCollectionsBrowser",
        "function openCollectionInCatalogue",
        "data-rename-collection",
        "data-delete-collection",
        "membership_added",
        "function destinationButtons",
        "recordRecentDestination('lists'",
        "recordRecentDestination('collections'",
        "'created_at','updated_at','count','rating','user_rating'",
    ):
        assert marker in script


def test_tmdb_gallery_trailers_and_news_assets():
    html, script, streaming = read("index.html"), read("app.js"), read("streaming.js")
    assert 'id="media-edit-tmdb-posters"' in html and 'id="tmdb-posters-dialog"' in html
    assert "/artwork/tmdb-posters" in script and "/artwork/tmdb-poster'" in script
    assert "i.ytimg.com/vi/" in streaming and "data.trailers" in streaming
    for marker in (
        'id="news-link"',
        'id="news-page"',
        'id="news-article-dialog"',
        'href="static/news.css"',
        'data-news-scope="streaming"',
    ):
        assert marker in html
    assert "startNews();" in script
    worker = read("service-worker.js")
    assert "'static/news.js'" in worker and "'static/news.css'" in worker
    news = read("news.js")
    for marker in ("api('news?'", "function matchesTags", "news_seen_v1:", "'detailed'"):
        assert marker in news


def test_new_web_strings_have_english_translations():
    i18n = read("i18n.js")
    start = i18n.index("const EN = {")
    dictionary = i18n[start : i18n.index("\n};", start)]
    for french in (
        "Actualités",
        "Afficher les titres originaux",
        "Choisir une affiche TMDB",
        "Trier les collections",
        "Récemment utilisées",
        "Afficher l’index alphabétique",
        "Masquer les sujets",
    ):
        assert json.dumps(french, ensure_ascii=False) + ": " in dictionary


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("name", ["app.js", "news.js", "streaming.js", "i18n.js", "music.js"])
def test_web_modules_parse(name):
    subprocess.run(
        ["node", "--input-type=module", "--check"], input=read(name), text=True, check=True
    )
