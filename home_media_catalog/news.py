"""Editorial film/series news, ported from the iOS News tab.

The iPhone reads RSS feeds directly. Browsers cannot (cross-origin feeds),
so the server fetches a fixed allow-list of publisher feeds plus TMDB
physical releases, classifies them with the same tag taxonomy and keeps a
bounded in-memory snapshot. No URL ever comes from the client.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import re
import time
import unicodedata
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from defusedxml import ElementTree
from fastapi import APIRouter, Depends, HTTPException, Query

from .auth import authenticated
from .connectors.base import ConnectorError
from .enrichment import TmdbRateLimited, tmdb_connection

SCOPES = ("physical", "streaming")
# Same publishers as iOS (MediaNewsStore.feeds). Editorial feeds are not
# regional; only TMDB physical releases depend on the selected country.
FEEDS: dict[str, list[tuple[str, str]]] = {
    "physical": [
        ("Blu-ray.com", "https://www.blu-ray.com/rss/newsfeed.xml"),
        ("High-Def Digest", "https://www.highdefdigest.com/rss/news.xml"),
    ],
    "streaming": [
        ("AlloCiné", "https://www.allocine.fr/rss/news-series.xml"),
        ("Écran Large", "https://www.ecranlarge.com/c/streaming/feed/"),
        ("Deadline", "https://deadline.com/v/tv/feed/"),
        ("What's on Netflix", "https://www.whats-on-netflix.com/feed/"),
        ("Soompi", "https://www.soompi.com/feed"),
    ],
}
TMDB_SOURCE = "TMDB"
MAX_FEED_BYTES = 8_000_000
MAX_FEED_ITEMS = 80
MAX_ITEMS = 350
FRESH_SECONDS = 12 * 3600
RETRY_SECONDS = 15 * 60
MIN_REFRESH_SECONDS = 60

# Tag taxonomy and phrase rules mirror MediaNewsTagClassifier on iOS.
TAG_GROUPS: dict[str, list[str]] = {
    "kind": ["movie", "series", "unknownKind"],
    "genre": [
        "action",
        "adventure",
        "animation",
        "comedy",
        "crime",
        "documentary",
        "drama",
        "family",
        "fantasy",
        "history",
        "horror",
        "music",
        "mystery",
        "romance",
        "scienceFiction",
        "thriller",
        "war",
        "western",
        "kdrama",
        "cdrama",
        "jdrama",
        "unknownGenre",
    ],
    "topic": [
        "release",
        "newSeason",
        "renewal",
        "cancellation",
        "trailer",
        "casting",
        "production",
        "review",
        "ratings",
        "interview",
        "industry",
        "awards",
        "reality",
        "celebrity",
        "kpop",
        "physicalEdition",
        "preorder",
        "collector",
        "steelbook",
        "restoration",
        "deals",
        "hardware",
        "arrival",
        "departure",
        "unknownTopic",
    ],
    "format": ["uhd", "bluray", "bluray3d", "dvd", "unknownFormat"],
}
GROUP_OF = {tag: group for group, tags in TAG_GROUPS.items() for tag in tags}
REGIONAL_DRAMAS = {"kdrama", "cdrama", "jdrama"}
RULES: list[tuple[str, list[str]]] = [
    (tag, phrases.split("|"))
    for tag, phrases in (
        ("movie", "film|films|movie|movies|feature film|long metrage|motion picture"),
        (
            "series",
            "series|tv show|tv shows|serie|series televisees|miniseries|mini serie|sitcom|k drama|korean drama",
        ),
        ("action", "action"),
        ("adventure", "adventure|adventures|aventure|aventures"),
        ("animation", "animation|animated|anime|animes|dessin anime"),
        ("comedy", "comedy|comedies|comedie|sitcom"),
        ("crime", "crime drama|crime|policier|policiere|police procedural"),
        ("documentary", "documentary|documentaries|documentaire|docuseries"),
        ("drama", "drama|dramas|drame|drames"),
        ("family", "family film|family movie|family series|film familial|serie familiale|family"),
        ("fantasy", "fantasy|fantastique"),
        ("history", "historical|period drama|historique|history"),
        ("horror", "horror|horreur|horrifique"),
        ("music", "musical|music film|film musical|comedie musicale|music"),
        ("mystery", "mystery|mysteries|mystere|whodunit"),
        ("romance", "romance|romantic comedy|romantic drama|romantique"),
        ("scienceFiction", "science fiction|sci fi|scifi"),
        ("thriller", "thriller|thrillers|suspense"),
        ("war", "war film|war drama|war movie|film de guerre|war"),
        ("western", "western|westerns"),
        (
            "kdrama",
            "k drama|k dramas|kdrama|kdramas|korean drama|korean dramas|korean series|serie coreenne|series coreennes|drama coreen|dramas coreens",
        ),
        (
            "cdrama",
            "c drama|c dramas|cdrama|cdramas|chinese drama|chinese dramas|chinese series|serie chinoise|series chinoises|drama chinois|dramas chinois",
        ),
        (
            "jdrama",
            "j drama|j dramas|jdrama|jdramas|japanese drama|japanese dramas|japanese series|serie japonaise|series japonaises|drama japonais|dramas japonais",
        ),
        (
            "release",
            "release date|premiere date|premieres on|coming to|release announcement|date de sortie|sortira|sortie prevue|arrive sur|new releases",
        ),
        (
            "newSeason",
            "new season|next season|season premiere|nouvelle saison|saison suivante|season 2|season 3|season 4|saison 2|saison 3|saison 4",
        ),
        ("renewal", "renewed|renewal|renews|renouvele|renouvelee|renouvellement"),
        ("cancellation", "cancelled|canceled|cancellation|annule|annulee|annulation"),
        ("trailer", "trailer|trailers|teaser|teasers|bande annonce|bandes annonces"),
        ("casting", "casting|cast news|joins cast|joins the cast|recrute"),
        ("production", "production|filming|shooting|tournage|in development"),
        ("review", "review|reviews|critique|critiques|recommendations|recommendation"),
        (
            "ratings",
            "ratings|viewership|audiences|top 10|top ten|classement|most watched|most viewed",
        ),
        ("interview", "interview|interviews|entretien"),
        (
            "industry",
            "industry news|business news|corporate restructuring|acquisition|merger|layoffs|earnings|financial results|industrie|economie|licenciements|box office",
        ),
        ("awards", "awards|award|emmys|emmy|oscars|oscar|golden globes|recompenses|palmares"),
        (
            "reality",
            "reality tv|reality show|reality television|telerealite|tele realite|variety show",
        ),
        (
            "celebrity",
            "celebrity news|celebrities|celebrity|people|dating news|vie privee|celebrite",
        ),
        (
            "kpop",
            "k pop|kpop|music news|music video|comeback album|album release|world tour|musique|concert tour|idol group",
        ),
        (
            "physicalEdition",
            "physical edition|physical media|disc release|blu ray|bluray|ultra hd|steelbook|dvd|edition physique|support physique",
        ),
        ("preorder", "preorder|preorders|pre order|pre orders|precommande|precommandes"),
        (
            "collector",
            "collector edition|collectors edition|collector s edition|limited edition|edition collector|edition limitee",
        ),
        ("steelbook", "steelbook|steelbooks"),
        (
            "restoration",
            "restoration|restored|remaster|remastered|remastering|restauration|restaure|remasterise",
        ),
        ("deals", "deals|discount|discounts|sale price|price drop|promotion|promotions|bon plan"),
        (
            "hardware",
            "home theater hardware|home cinema hardware|hardware|projector review|tv review|soundbar|amplifier|videoprojecteur|materiel home cinema",
        ),
        (
            "departure",
            "leaving netflix|leaving soon|leaving the platform|quitte netflix|quitte la plateforme|retire du catalogue",
        ),
        ("uhd", "4k uhd|4k ultra hd|ultra hd blu ray|4k blu ray|uhd blu ray|4k steelbook"),
        ("bluray", "blu ray|bluray"),
        ("bluray3d", "3d blu ray|blu ray 3d|bluray 3d"),
        ("dvd", "dvd|dvds"),
    )
]
TMDB_GENRES = {
    28: "action",
    12: "adventure",
    16: "animation",
    35: "comedy",
    80: "crime",
    99: "documentary",
    18: "drama",
    10751: "family",
    14: "fantasy",
    36: "history",
    27: "horror",
    10402: "music",
    9648: "mystery",
    10749: "romance",
    878: "scienceFiction",
    53: "thriller",
    10752: "war",
    37: "western",
}
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_IMG_RE = re.compile(r"""<img\b[^>]*?\bsrc\s*=\s*["']([^"']+)["']""", re.I)
_BLOCK_RE = re.compile(r"(?i)</?(?:p|div|br|li|h[1-6]|blockquote|section|article|figure)\b[^>]*>")
TMDB_PATH = re.compile(r"/[A-Za-z0-9_.-]{1,150}")
_DROP_RE = re.compile(r"(?is)<(script|style|iframe|noscript|figcaption)\b.*?</\1>")
NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "media": "http://search.yahoo.com/mrss/",
    "dc": "http://purl.org/dc/elements/1.1/",
}


def normalize(text: str) -> str:
    """Accent/case-folded words padded with spaces, as on iOS."""
    folded = unicodedata.normalize("NFKD", text or "")
    folded = "".join(char for char in folded if not unicodedata.combining(char)).lower()
    words = re.split(r"[^0-9a-z]+", folded)
    return " " + " ".join(word for word in words if word) + " "


def _matches(text: str, phrases: list[str]) -> bool:
    return any(" " + phrase + " " in text for phrase in phrases)


def classify(
    item: dict[str, Any], genres: set[str] | None = None, kind: str | None = None
) -> list[str]:
    """Return iOS-compatible news tags (unknown tags are implied, not stored)."""
    editorial = item.get("category") == "news"
    labels = " ".join(item.get("publisher_tags") or [])
    headline = normalize(f"{item.get('title', '')} {labels}")
    context = normalize(f"{item.get('title', '')} {labels} {(item.get('excerpt') or '')[:1000]}")
    result: set[str] = set()
    if editorial:
        for tag, phrases in RULES:
            # Genres and media type come from headlines and publisher labels,
            # never from ordinary words in a plot summary.
            haystack = headline if GROUP_OF[tag] in ("genre", "kind") else context
            if _matches(haystack, phrases):
                result.add(tag)
    if item.get("source") == "Soompi" and any(
        normalize(label) in (" drama ", " dramas ", " k drama ", " k dramas ")
        for label in item.get("publisher_tags") or []
    ):
        result |= {"series", "kdrama"}
    if genres:
        result = {tag for tag in result if GROUP_OF[tag] != "genre" or tag in REGIONAL_DRAMAS}
        result |= genres
    if kind:
        result = {tag for tag in result if GROUP_OF[tag] != "kind"} | {kind}
    elif item.get("category") == "physical":
        result = {tag for tag in result if GROUP_OF[tag] != "kind"} | {"movie"}
    elif result & REGIONAL_DRAMAS:
        result.add("series")
    if item.get("category") == "physical":
        result |= {"release", "physicalEdition"}
    if result & {"uhd", "bluray3d"}:
        remainder = context
        for tag, phrases in RULES:
            if tag in ("uhd", "bluray3d"):
                for phrase in phrases:
                    remainder = remainder.replace(" " + phrase + " ", " ")
        if not _matches(remainder, ["blu ray", "bluray"]):
            result.discard("bluray")
    order = {tag: index for index, tag in enumerate(GROUP_OF)}
    return sorted(result, key=lambda tag: order[tag])


def plain_text(fragment: str, limit: int = 6000) -> list[str]:
    """Readable paragraphs from untrusted publisher HTML (no markup kept)."""
    if not fragment:
        return []
    text = _DROP_RE.sub(" ", fragment)
    text = _BLOCK_RE.sub("\n\n", text)
    text = html.unescape(_TAG_RE.sub(" ", text))
    paragraphs, total = [], 0
    for block in re.split(r"\n\s*\n", text):
        line = _SPACE_RE.sub(" ", block).strip()
        if not line:
            continue
        paragraphs.append(line[: limit - total])
        total += len(paragraphs[-1])
        if total >= limit or len(paragraphs) >= 40:
            break
    return paragraphs


def _https(value: str | None, base: str = "") -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    address = urljoin(base, html.unescape(value.strip()))
    parts = urlsplit(address)
    if parts.scheme == "http" and parts.hostname:
        address = "https" + address[4:]
        parts = urlsplit(address)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        return None
    return address[:2048]


def _date(value: str | None) -> str | None:
    if not value or not value.strip():
        return None
    raw = value.strip()
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat(timespec="seconds")


def _text(element, path: str) -> str:
    found = element.find(path, NS)
    return "".join(found.itertext()).strip() if found is not None else ""


def parse_feed(source: str, data: bytes, base: str = "") -> list[dict[str, Any]]:
    """Parse RSS 2.0 or Atom with defusedxml; malformed entries are skipped."""
    root = ElementTree.fromstring(data)
    rss_items = root.findall("./channel/item") or root.findall(".//item")
    atom_items = root.findall("atom:entry", NS)
    items = []
    for entry in (rss_items or atom_items)[:MAX_FEED_ITEMS]:
        atom = entry.tag.endswith("}entry")
        title = html.unescape(_TAG_RE.sub(" ", _text(entry, "atom:title" if atom else "title")))
        title = _SPACE_RE.sub(" ", title).strip()
        if atom:
            link = None
            for candidate in entry.findall("atom:link", NS):
                if candidate.get("rel", "alternate") == "alternate":
                    link = candidate.get("href")
                    break
            published = _text(entry, "atom:published") or _text(entry, "atom:updated")
            summary = _text(entry, "atom:summary")
            body = _text(entry, "atom:content") or summary
            labels = [c.get("term", "") for c in entry.findall("atom:category", NS)]
            guid = _text(entry, "atom:id")
        else:
            link = _text(entry, "link")
            published = _text(entry, "pubDate") or _text(entry, "dc:date")
            summary = _text(entry, "description")
            body = _text(entry, "content:encoded") or summary
            labels = ["".join(c.itertext()) for c in entry.findall("category")]
            guid = _text(entry, "guid")
        url = _https(link, base)
        if not title or not url:
            continue
        image = None
        for path in ("media:content", "media:thumbnail", "enclosure"):
            for media in entry.findall(path, NS):
                kind = (media.get("type") or media.get("medium") or "image").lower()
                if "image" in kind:
                    image = _https(media.get("url"), url)
                    if image:
                        break
            if image:
                break
        if not image:
            for fragment in (body, summary):
                found = _IMG_RE.search(fragment or "")
                if found and (image := _https(found.group(1), url)):
                    break
        paragraphs = plain_text(body, 3000)
        excerpt_source = plain_text(summary, 1200) or paragraphs
        excerpt = " ".join(excerpt_source)[:600]
        labels = [
            _SPACE_RE.sub(" ", html.unescape(label)).strip()[:80]
            for label in labels
            if label and label.strip()
        ][:12]
        identity = hashlib.sha256(f"{source}\n{guid or url}".encode()).hexdigest()[:24]
        item = {
            "id": "rss:" + identity,
            "title": title[:300],
            "source": source,
            "category": "news",
            "date": _date(published),
            "url": url,
            "image": image,
            "excerpt": excerpt,
            "body": paragraphs if len(" ".join(paragraphs)) > len(excerpt) + 40 else [],
            "publisher_tags": labels,
        }
        item["tags"] = classify(item)
        items.append(item)
    return items


def physical_release_items(
    rows: list[dict], release_dates: dict[int, list[str]], region: str, language: str
) -> list[dict[str, Any]]:
    """TMDB physical (type 5) releases, one item per confirmed regional date."""
    result = []
    for row in rows:
        movie_id = row.get("id")
        title = row.get("title")
        if not isinstance(movie_id, int) or not isinstance(title, str) or not title.strip():
            continue
        poster = row.get("poster_path")
        backdrop = row.get("backdrop_path")
        genres = {TMDB_GENRES[g] for g in row.get("genre_ids") or [] if g in TMDB_GENRES}
        for day in release_dates.get(movie_id, []):
            item = {
                "id": f"physical:{region}:{movie_id}:{day}",
                "title": title.strip()[:300],
                "source": TMDB_SOURCE,
                "category": "physical",
                "date": day,
                "url": f"https://www.themoviedb.org/movie/{movie_id}",
                "image": "https://image.tmdb.org/t/p/w780" + backdrop
                if isinstance(backdrop, str) and TMDB_PATH.fullmatch(backdrop)
                else None,
                "poster": "https://image.tmdb.org/t/p/w500" + poster
                if isinstance(poster, str) and TMDB_PATH.fullmatch(poster)
                else None,
                "excerpt": str(row.get("overview") or "")[:600],
                "body": [],
                "publisher_tags": [],
                "detail": "Sortie physique · format non confirmé"
                if language.startswith("fr")
                else "Physical release · format unconfirmed",
                "tmdb": {"kind": "movie", "id": movie_id},
            }
            item["tags"] = classify(item, genres=genres, kind="movie")
            result.append(item)
    return result


def merge_items(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen, merged = set(), []
    for group in groups:
        for item in group:
            if item["id"] not in seen:
                seen.add(item["id"])
                merged.append(item)
    merged.sort(key=lambda item: item.get("date") or "", reverse=True)
    return merged[:MAX_ITEMS]


class NewsService:
    """Bounded per-scope snapshots; a failed source keeps its previous rows."""

    def __init__(self, settings: Any, fetch=None):
        self.settings = settings
        # Injected in tests; resolved at call time so it can be patched.
        self.fetch = fetch
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.locks: dict[str, asyncio.Lock] = {}

    async def _download(self, address: str) -> bytes:
        async with httpx.AsyncClient(
            timeout=10,
            follow_redirects=True,
            max_redirects=3,
            trust_env=False,
            headers={
                "User-Agent": "HomeMediaCatalog/1.0 (+https://github.com/albaintor/home-media-catalog)",
                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml",
            },
        ) as client:
            async with client.stream("GET", address) as response:
                response.raise_for_status()
                chunks, size = [], 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_FEED_BYTES:
                        raise ValueError("Feed exceeds 8 MB.")
                    chunks.append(chunk)
                return b"".join(chunks)

    async def _feed(self, name: str, address: str) -> list[dict[str, Any]]:
        items = parse_feed(name, await (self.fetch or self._download)(address), address)
        if not items:
            raise ValueError("empty feed")
        return items

    async def _physical(self, region: str, language: str) -> list[dict[str, Any]]:
        token = (self.settings.tmdb_api_token or "").strip()
        today = datetime.now(UTC).date()
        start, end = (
            (today - timedelta(days=31)).isoformat(),
            (today + timedelta(days=60)).isoformat(),
        )
        locale = "fr-FR" if language.startswith("fr") else "en-US"
        async with tmdb_connection(token) as get:
            data = await get(
                "discover/movie",
                region=region,
                with_release_type="5",
                **{"release_date.gte": start, "release_date.lte": end},
                language=locale,
                include_adult="false",
                sort_by="popularity.desc",
                page=1,
            )
            rows = [row for row in data.get("results") or [] if isinstance(row, dict)][:20]
            dates: dict[int, list[str]] = {}
            for row in rows:
                if not isinstance(row.get("id"), int):
                    continue
                releases = await get(f"movie/{row['id']}/release_dates")
                days = sorted(
                    {
                        str(entry.get("release_date") or "")[:10]
                        for country in releases.get("results") or []
                        if isinstance(country, dict) and country.get("iso_3166_1") == region
                        for entry in country.get("release_dates") or []
                        if isinstance(entry, dict)
                        and entry.get("type") == 5
                        and start <= str(entry.get("release_date") or "")[:10] <= end
                    }
                )
                if days:
                    dates[row["id"]] = days
        return physical_release_items(rows, dates, region, language)

    async def snapshot(
        self, scope: str, region: str, language: str, refresh: bool = False
    ) -> dict[str, Any]:
        key = f"{scope}|{region}|{language[:2]}"
        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
            current = self.snapshots.get(key)
            age = time.monotonic() - current["fetched"] if current else None
            if current and (
                age < MIN_REFRESH_SECONDS
                or not refresh
                and age < (RETRY_SECONDS if current["warnings"] else FRESH_SECONDS)
            ):
                return current["value"]
            previous: dict[str, list[dict[str, Any]]] = {}
            for item in (current or {}).get("items", []):
                previous.setdefault(item["source"], []).append(item)
            sources = [(name, self._feed(name, address)) for name, address in FEEDS[scope]]
            token = (self.settings.tmdb_api_token or "").strip()
            warnings: list[str] = []
            if scope == "physical":
                if token:
                    sources.append((TMDB_SOURCE, self._physical(region, language)))
                else:
                    warnings.append(
                        "TMDB : configurez une clé TMDB dans les paramètres pour les sorties physiques."
                    )
            results = await asyncio.gather(*(task for _, task in sources), return_exceptions=True)
            groups, counts = [], []
            for (name, _), result in zip(sources, results, strict=True):
                if isinstance(result, BaseException):
                    if isinstance(result, asyncio.CancelledError):
                        raise result
                    reason = (
                        str(result)
                        if isinstance(result, ConnectorError | TmdbRateLimited)
                        else type(result).__name__
                    )
                    warnings.append(f"{name} : {reason}")
                    result = previous.get(name, [])
                groups.append(result)
                counts.append(
                    {
                        "name": name,
                        "count": len(result),
                        "kind": "tmdb" if name == TMDB_SOURCE else "rss",
                    }
                )
            items = merge_items(*groups)
            value = {
                "scope": scope,
                "region": region,
                "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "sources": counts,
                "warnings": warnings,
                "tag_groups": TAG_GROUPS,
                "items": items,
            }
            self.snapshots[key] = {
                "fetched": time.monotonic(),
                "warnings": warnings,
                "items": items,
                "value": value,
            }
            return value


def build_news_router(settings: Any, service: NewsService | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["News"])
    news = service or NewsService(settings)

    @router.get("/news", dependencies=[Depends(authenticated)])
    async def media_news(
        scope: str = Query("physical", pattern=r"^(physical|streaming)$"),
        region: str = Query("FR", pattern=r"^[A-Z]{2}$"),
        language: str = Query("fr", pattern=r"^[a-z]{2}$"),
        refresh: bool = False,
    ):
        """Physical-media or streaming news from fixed publisher feeds and TMDB."""
        if scope not in SCOPES:
            raise HTTPException(422, "Unknown news scope.")
        return await news.snapshot(scope, region, language, refresh=refresh)

    router.news_service = news
    return router
