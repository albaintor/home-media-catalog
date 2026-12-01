"""Server-side editorial news (iOS News tab parity)."""

import asyncio
from types import SimpleNamespace

import pytest

from home_media_catalog import news
from home_media_catalog.news import (
    FEEDS,
    NewsService,
    classify,
    merge_items,
    parse_feed,
    physical_release_items,
    plain_text,
)

RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"
     xmlns:media="http://search.yahoo.com/mrss/">
<channel><title>Example</title>
<item>
  <title>Alien: 4K Ultra HD Steelbook announced</title>
  <link>http://www.blu-ray.com/news/?id=1</link>
  <guid>bluray-1</guid>
  <pubDate>Tue, 01 Dec 2026 10:30:00 +0100</pubDate>
  <category>4K</category>
  <description>&lt;p&gt;The sci-fi classic gets a &lt;b&gt;limited edition&lt;/b&gt; preorder.&lt;/p&gt;</description>
  <content:encoded><![CDATA[<p>First paragraph with <a href="https://x">a link</a>.</p>
    <script>alert(1)</script><p>Second paragraph about the restoration, disc extras and much more context here.</p>
    <img src="/images/alien.jpg">]]></content:encoded>
</item>
<item>
  <title>Item without link</title>
</item>
<item>
  <title>Unsafe link</title>
  <link>javascript:alert(1)</link>
</item>
<item>
  <title>Squid Game season 3 renewed</title>
  <link>https://example.com/squid</link>
  <category>Drama</category>
  <media:content url="https://cdn.example.com/squid.jpg" medium="image"/>
  <description>Netflix confirms the next season.</description>
</item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Atom example</title>
  <entry>
    <title>Trailer: new animated movie</title>
    <link rel="alternate" href="https://example.org/trailer"/>
    <id>tag:example.org,2026:1</id>
    <updated>2026-11-30T08:00:00Z</updated>
    <summary>Watch the first teaser.</summary>
    <category term="Animation"/>
  </entry>
</feed>"""

ENTITY_BOMB = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]>
<rss><channel><item><title>&lol2;</title><link>https://e.x/</link></item></channel></rss>"""


def test_rss_items_are_sanitized_classified_and_dated():
    items = parse_feed("Blu-ray.com", RSS, "https://www.blu-ray.com/rss/newsfeed.xml")
    assert [item["title"] for item in items] == [
        "Alien: 4K Ultra HD Steelbook announced",
        "Squid Game season 3 renewed",
    ]
    alien, squid = items
    assert alien["url"] == "https://www.blu-ray.com/news/?id=1"
    assert alien["date"] == "2026-12-01T09:30:00+00:00"
    assert alien["image"] == "https://www.blu-ray.com/images/alien.jpg"
    assert alien["excerpt"] == "The sci-fi classic gets a limited edition preorder."
    assert alien["body"][0] == "First paragraph with a link ."
    assert all("alert" not in paragraph and "<" not in paragraph for paragraph in alien["body"])
    assert alien["publisher_tags"] == ["4K"]
    assert {"steelbook", "uhd", "preorder", "collector"} <= set(alien["tags"])
    # A 4K UHD Blu-ray announcement is not also tagged as a plain Blu-ray.
    assert "bluray" not in alien["tags"]
    assert alien["id"].startswith("rss:")
    assert squid["image"] == "https://cdn.example.com/squid.jpg"
    assert squid["date"] is None
    assert {"renewal", "drama"} <= set(squid["tags"])


def test_atom_entries_and_entity_expansion_is_refused():
    (entry,) = parse_feed("Atom", ATOM)
    assert entry["url"] == "https://example.org/trailer"
    assert entry["date"] == "2026-11-30T08:00:00+00:00"
    assert {"trailer", "animation", "movie"} <= set(entry["tags"])
    with pytest.raises(Exception):  # noqa: B017 - defusedxml refuses entity declarations
        parse_feed("Bomb", ENTITY_BOMB)


def test_classifier_matches_ios_rules():
    soompi = {
        "title": "Ji Chang Wook confirmed",
        "category": "news",
        "source": "Soompi",
        "publisher_tags": ["Dramas"],
        "excerpt": "",
    }
    assert {"series", "kdrama"} <= set(classify(soompi))
    plot = {"title": "Weekend box", "category": "news", "excerpt": "A thrilling action plot."}
    # Genres are never inferred from words in a summary.
    assert "action" not in classify(plot)
    physical = {"title": "Dune", "category": "physical", "excerpt": ""}
    assert set(classify(physical, genres={"scienceFiction"}, kind="movie")) == {
        "movie",
        "scienceFiction",
        "release",
        "physicalEdition",
    }
    assert plain_text("<p>One</p><p></p><div>Two &amp; three</div>") == ["One", "Two & three"]


def test_physical_releases_keep_only_confirmed_regional_dates():
    rows = [
        {
            "id": 1,
            "title": "Dune",
            "poster_path": "/p.jpg",
            "backdrop_path": "/../evil",
            "genre_ids": [878, 12],
            "overview": "Desert planet.",
        },
        {"id": 2, "title": "No date"},
        {"id": "x", "title": "Invalid"},
    ]
    items = physical_release_items(rows, {1: ["2026-12-03"]}, "FR", "fr")
    assert len(items) == 1
    item = items[0]
    assert item["id"] == "physical:FR:1:2026-12-03"
    assert item["poster"] == "https://image.tmdb.org/t/p/w500/p.jpg"
    assert item["image"] is None
    assert item["detail"].startswith("Sortie physique")
    assert {"movie", "scienceFiction", "adventure", "release"} <= set(item["tags"])


def test_service_merges_sources_keeps_previous_rows_and_caches():
    calls = []
    failing = {"fail": False}

    async def fetch(address):
        calls.append(address)
        if failing["fail"] and "highdefdigest" in address:
            raise OSError("down")
        return RSS if "blu-ray" in address else ATOM

    service = NewsService(SimpleNamespace(tmdb_api_token=""), fetch=fetch)
    first = asyncio.run(service.snapshot("physical", "FR", "fr"))
    assert {source["name"]: source["count"] for source in first["sources"]} == {
        "Blu-ray.com": 2,
        "High-Def Digest": 1,
    }
    assert any("TMDB" in warning for warning in first["warnings"])
    assert len(first["items"]) == 3
    assert first["tag_groups"]["format"][0] == "uhd"
    # A fresh snapshot is served from memory.
    asyncio.run(service.snapshot("physical", "FR", "fr"))
    assert len(calls) == 2
    # A failing source keeps its previous rows and reports a warning.
    failing["fail"] = True
    service.snapshots["physical|FR|fr"]["fetched"] -= news.MIN_REFRESH_SECONDS + 1
    refreshed = asyncio.run(service.snapshot("physical", "FR", "fr", refresh=True))
    assert len(calls) == 4
    assert any(warning.startswith("High-Def Digest") for warning in refreshed["warnings"])
    assert len(refreshed["items"]) == 3


def test_feed_list_matches_ios_publishers_and_merge_is_bounded():
    assert [name for name, _ in FEEDS["physical"]] == ["Blu-ray.com", "High-Def Digest"]
    assert len(FEEDS["streaming"]) == 5
    assert all(address.startswith("https://") for group in FEEDS.values() for _, address in group)
    many = [{"id": str(index), "date": f"2026-01-{index % 28 + 1:02d}"} for index in range(500)]
    merged = merge_items(many, many)
    assert len(merged) == news.MAX_ITEMS
    assert merged[0]["date"] >= merged[-1]["date"]


def test_news_endpoint_requires_authentication_and_validates_scope(client, admin, monkeypatch):
    async def fetch(self, address):
        return ATOM

    monkeypatch.setattr(NewsService, "_download", fetch)
    assert client.get("/api/v1/news").status_code == 401
    assert client.get("/api/v1/news?scope=other", headers=admin).status_code == 422
    response = client.get("/api/v1/news?scope=streaming&region=FR&language=fr", headers=admin)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["scope"] == "streaming"
    assert len(payload["sources"]) == 5
    assert payload["items"][0]["title"] == "Trailer: new animated movie"
