"""Chromium checks with synthetic data, also under a Home Assistant URL prefix."""

import json
import os
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import uvicorn
from fastapi import FastAPI
from playwright.sync_api import expect, sync_playwright

from home_media_catalog.app import create_app
from home_media_catalog.connectors.base import Record
from home_media_catalog.settings import Settings
from home_media_catalog.store import Store


def new_flat_catalogue_page(browser, **options):
    """Test pagination in the ungrouped view, without changing app defaults."""
    page = browser.new_page(**options)
    page.add_init_script("""
        (() => {
            const key = 'kodi_library_preferences_v1:' + new URL('.', location.href).pathname;
            if (!localStorage.getItem(key)) {
                localStorage.setItem(key, JSON.stringify({
                    collectionDefaultsVersion: 2, groupBy: '', mergeEquivalentCollections: true
                }));
            }
        })();
    """)
    return page


def choose_filter(page, control, value):
    if control == "collection":
        menu = page.locator("#collection-picker")
        choices = menu.locator("[data-collection-choice]")
        target = menu.locator(f'[data-collection-choice="{value}"]')
    else:
        menu = page.locator("#multi-" + control)
        choices = menu.locator("[data-multi-value]")
        target = menu.locator(f'[data-multi-value="{value}"]')
    filters = page.locator("#filters-panel")
    was_open = filters.evaluate("element => element.open")
    if not was_open:
        page.locator("#toggle-filters").click()
    if not menu.evaluate("element => element.open"):
        menu.locator("summary").click()
    for selected in choices.all():
        if selected.get_attribute("aria-pressed") == "true" and (
            not value or selected.get_attribute("data-multi-value") != value
            and selected.get_attribute("data-collection-choice") != value
        ):
            selected.click()
    if value and target.get_attribute("aria-pressed") != "true":
        target.click()
    if not was_open:
        page.locator("#toggle-filters").click()


def assert_filter(page, control, value):
    if control == "collection":
        locator = page.locator(f'[data-collection-choice="{value}"]')
    elif control in {"source-type", "genre", "watch-status"}:
        locator = page.locator(f'#multi-{control} [data-multi-value="{value}"]')
    else:
        expect(page.locator("#" + control)).to_have_value(value)
        return
    expect(locator).to_have_attribute("aria-pressed", "true")


def main():
    with tempfile.TemporaryDirectory() as directory:
        data = Path(directory)
        store = Store(data / "catalogue.db")
        store.initialize()
        source = store.save_source({"name": "Kodi de démonstration", "type": "kodi"})
        store.apply_snapshot(
            source["id"],
            [
                Record(
                    f"movie:{index}",
                    "movie",
                    f"Film de démonstration {index:03}",
                    genres=["Drame" if index < 80 else "Aventure"],
                    collections=["Collection de démonstration"],
                    identifiers={"imdb": f"tt123{index:04d}"},
                    year=2025,
                    runtime_minutes=125,
                    rating=8.1,
                    plot="Une équipe part à la découverte d'une cité oubliée. " * 6,
                    formats=["4K", "1080p", "3D", "Dolby Vision", "HDR10", "HDR10+", "Dolby Atmos"],
                    poster=["https://example.org/demo.jpg"],
                    fanart=["https://example.org/demo-wide.jpg"],
                    metadata={
                        "kodi_id": index,
                        "file": f"smb://nas/films/film-{index}.mkv",
                        "is_default": True,
                        "cast": [
                            {
                                "name": f"Interprète Exemple {n}",
                                "role": f"Personnage {n}",
                                "order": n,
                            }
                            for n in range(12)
                        ],
                    },
                )
                for index in range(150)
            ],
        )
        player = store.save_player(
            {
                "name": "Kodi Salon",
                "source_id": source["id"],
                "host": "kodi.example",
                "tls": False,
                "port": 8080,
                "username": "",
            }
        )
        settings = Settings(
            data_dir=data,
            api_token="browser-test-admin-token-000000000",
            ingress_token="browser-test-ingress-token-0000000",
            tmdb_api_token="synthetic-browser-tmdb-token",
        )
        app = create_app(settings)

        enriched_calls = []
        trailer_options = ["https://www.youtube.com/watch?v=C6PbWhWGUrY"]
        play_calls = []

        async def enrichment(detail, _token):
            enriched_calls.append(detail["id"])
            return {
                "people": [
                    *(
                        {
                            "name": f"Interprète Exemple {n}",
                            "role": f"Personnage {n}",
                            "category": "cast",
                            "tmdb_id": str(100 + n),
                            "photos": ["https://example.org/portrait.jpg"],
                        }
                        for n in range(12)
                    ),
                    {
                        "name": "Camille Musique",
                        "category": "composer",
                        "role": "Original Music Composer",
                        "tmdb_id": "500",
                        "photos": ["https://example.org/portrait.jpg"],
                    },
                ],
                "trailers": list(trailer_options),
            }

        async def playback(player, detail, edition_id, resume):
            play_calls.append((player["id"], detail["id"], edition_id, resume))
            return {
                "player_id": player["id"],
                "media_id": detail["id"],
                "edition_id": edition_id,
                "status": "started",
            }

        enrichment_patch = patch("home_media_catalog.app.enrich_tmdb", side_effect=enrichment)
        playback_patch = patch("home_media_catalog.app.play", side_effect=playback)
        tmdb_probe_patch = patch("home_media_catalog.app.probe_tmdb")
        player_probe_patch = patch(
            "home_media_catalog.app.probe_player",
            return_value={"version": "22.0", "playback_allowed": True},
        )
        enrichment_patch.start()
        playback_patch.start()
        tmdb_probe_patch.start()
        player_probe_patch.start()

        @asynccontextmanager
        async def lifespan(_root):
            async with app.router.lifespan_context(app):
                yield

        root = FastAPI(lifespan=lifespan)

        @root.middleware("http")
        async def ingress(request, call_next):
            request.scope["headers"].append(
                (b"x-kodi-library-ingress-token", b"browser-test-ingress-token-0000000")
            )
            return await call_next(request)

        root.mount("/api/ingress/home_media_catalog", app)
        server = uvicorn.Server(
            uvicorn.Config(
                root, host="127.0.0.1", port=8768, log_level="error", proxy_headers=False
            )
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE"),
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                page = new_flat_catalogue_page(
                    browser, locale="fr-FR", viewport={"width": 1440, "height": 1000}
                )
                errors, requests = [], []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on(
                    "request",
                    lambda request: (
                        requests.append(parse_qs(urlsplit(request.url).query))
                        if urlsplit(request.url).path.endswith("/api/v1/media")
                        else None
                    ),
                )
                page.route(
                    "**/artwork/**",
                    lambda route: route.fulfill(
                        content_type="image/svg+xml",
                        body='<svg xmlns="http://www.w3.org/2000/svg" width="600" height="900"><rect width="600" height="900" fill="#30415b"/><text x="50" y="480" fill="#bcdb80" font-size="70">CINÉMA</text></svg>',
                    ),
                )
                page.route(
                    "**/people/*/artwork",
                    lambda route: route.fulfill(
                        content_type="image/svg+xml",
                        body='<svg xmlns="http://www.w3.org/2000/svg" width="100" height="140"><rect width="100" height="140" fill="#30415b"/><circle cx="50" cy="47" r="25" fill="#b2a5ef"/><path d="M10 140V110Q50 55 90 110V140" fill="#bcdb80"/></svg>',
                    ),
                )
                page.route(
                    "https://www.themoviedb.org/assets/**",
                    lambda route: route.fulfill(
                        content_type="image/svg+xml",
                        body='<svg xmlns="http://www.w3.org/2000/svg" width="100" height="30"><text y="25" fill="#01b4e4">TMDB</text></svg>',
                    ),
                )
                prefix = "http://127.0.0.1:8768/api/ingress/home_media_catalog/"
                page.goto(prefix, wait_until="domcontentloaded")
                try:
                    expect(page.locator(".media-card")).to_have_count(60)
                except AssertionError as exc:
                    raise AssertionError(
                        f"Catalogue startup: JS errors={errors!r}; "
                        f"banner={page.locator('#error-banner').text_content()!r}; "
                        f"requests={requests!r}"
                    ) from exc
                expect(page).to_have_title("Home Media Catalog")
                expect(page.locator(".heading-row h1")).to_have_count(0)
                expect(page.locator(".heading-row .eyebrow")).to_have_count(0)
                expect(page.locator("#catalogue-status")).to_be_visible()
                expect(page.locator(".view-switch")).to_be_visible()
                expect(page.locator("#filters")).to_be_hidden()
                expect(page.locator("#search")).to_be_visible()
                expect(page.locator("#clear-search")).to_be_hidden()
                page.locator("#search").fill("démonstration")
                expect(page.locator("#clear-search")).to_be_visible()
                page.locator("#clear-search").click()
                expect(page.locator("#search")).to_have_value("")
                expect(page.locator("#clear-search")).to_be_hidden()
                expect(page.locator(".media-card")).to_have_count(60)
                assert "q" not in requests[-1]
                expect(page.locator("#scan-all-kodi")).to_be_visible()
                assert page.locator("#search").evaluate(
                    "element => !element.closest('#filters-panel')"
                )
                expect(page.locator("#filters-panel")).not_to_have_attribute("open", "")
                expect(page.locator("#toggle-filters")).to_have_attribute("aria-expanded", "false")
                for label in ["Tout", "À voir", "En cours", "Vus", "Derniers ajouts"]:
                    expect(page.locator(".quick-filters button", has_text=label)).to_be_visible()
                page.locator("#toggle-filters").click()
                expect(page.locator("#filters")).to_be_visible()
                expect(page.locator("#search")).to_be_visible()
                expect(page.locator("#toggle-filters")).to_have_attribute("aria-expanded", "true")
                # A job started by another client / the scheduler must be
                # visible even without reopening the settings dialog.
                background = store.new_job(source["id"])
                store.start_job(background["id"])
                expect(page.locator("#activity-indicator")).to_be_visible(timeout=8000)
                expect(page.locator("#activity-label")).to_contain_text("MariaDB")
                store.finish_job(
                    background["id"], result={"database": "MyVideos131", "removed_editions": 0}
                )
                expect(page.locator("#activity-indicator")).to_be_hidden(timeout=8000)
                page.locator("#lists-button").click()
                expect(page.locator("#new-list-form")).to_be_visible()
                expect(page.locator("#new-list-form input")).to_be_focused()
                page.locator('[data-close="lists-dialog"]').click()
                first = page.locator(".media-card").first.element_handle()
                page.locator("#load-more-trigger").scroll_into_view_if_needed()
                expect(page.locator(".media-card")).to_have_count(120)
                assert first.evaluate("element=>element===document.querySelector('.media-card')")
                assert page.evaluate("scrollY") > 0
                page.locator("#load-more-trigger").scroll_into_view_if_needed()
                expect(page.locator(".media-card")).to_have_count(150)
                expect(page.locator("#load-more")).to_be_hidden()
                expect(page.locator("#load-more-status")).to_contain_text("Tous les résultats")
                assert [r["offset"][0] for r in requests][-3:] == ["0", "60", "120"]
                ids = page.locator(".media-card").evaluate_all(
                    "elements=>elements.map(element=>element.dataset.media)"
                )
                assert len(set(ids)) == 150
                page.locator("#list-view").click()
                expect(page.locator(".media-card")).to_have_count(150)
                choose_filter(page, "genre", "Drame")
                expect(page.locator(".media-card")).to_have_count(60)
                page.locator("#load-more-trigger").scroll_into_view_if_needed()
                expect(page.locator(".media-card")).to_have_count(80)
                assert requests[-1]["genre"] == ["Drame"] and requests[-1]["offset"] == ["60"]
                failed = [False]

                def fail_once(route):
                    query = parse_qs(urlsplit(route.request.url).query)
                    if query.get("offset") == ["60"] and not query.get("genre") and not failed[0]:
                        failed[0] = True
                        return route.fulfill(
                            status=503,
                            content_type="application/json",
                            body=json.dumps({"error": {"message": "Erreur temporaire simulée"}}),
                        )
                    return route.continue_()

                page.route("**/api/v1/media?*", fail_once)
                page.locator("#reset-filters").click()
                page.locator("#group-by").select_option("")
                expect(page.locator(".media-card")).to_have_count(60)
                page.locator("#load-more-trigger").scroll_into_view_if_needed()
                expect(page.locator("#load-more")).to_have_text("Réessayer")
                expect(page.locator(".media-card")).to_have_count(60)
                page.locator("#load-more").click()
                expect(page.locator(".media-card")).to_have_count(120)
                page.unroute("**/api/v1/media?*", fail_once)
                pending = []

                def delay_last_page(route):
                    if parse_qs(urlsplit(route.request.url).query).get("offset") == ["120"]:
                        pending.append(route)
                    else:
                        route.continue_()

                page.route("**/api/v1/media?*", delay_last_page)
                with page.expect_request("**/api/v1/media?*offset=120*"):
                    page.locator("#load-more-trigger").scroll_into_view_if_needed()
                choose_filter(page, "genre", "Aventure")
                expect(page.locator(".media-card")).to_have_count(60)
                for route in pending:
                    try:
                        route.fulfill(
                            content_type="application/json",
                            body=json.dumps({"items": [], "total": 150, "has_more": False}),
                        )
                    except Exception:
                        pass  # The obsolete fetch may already have been aborted.
                expect(page.locator("#result-count")).to_contain_text("70 résultats")
                page.unroute("**/api/v1/media?*", delay_last_page)
                page.locator("#grid-view").click()
                # All catalogue controls survive a reload, including dynamic facets.
                selections = {
                    "kind": "movie",
                    "source-type": "kodi",
                    "genre": "Aventure",
                    "collection": "Collection de démonstration",
                    "watch-status": "unknown",
                    "sort": "title",
                }
                for control, value in selections.items():
                    if control in {"source-type", "genre", "watch-status", "collection"}:
                        choose_filter(page, control, value)
                    else:
                        page.locator("#" + control).select_option(value)
                page.locator('[data-toggle-format="4K"]').click()
                page.locator('[data-toggle-format="HDR10+"]').click()
                page.locator('[data-toggle-format="Dolby Atmos"]').click()
                expect(page.locator('.format-option[aria-pressed="true"]')).to_have_count(3)
                assert (
                    page.locator("#video-formats").evaluate("e=>getComputedStyle(e).flexWrap")
                    == "wrap"
                )
                assert page.locator("#video-formats .format-option").count() >= 3
                assert (
                    page.locator("#format-selection-count")
                    .inner_text()
                    .startswith("3 sélectionnés")
                )
                page.locator("#deep-search").check()
                assert requests[-1].get("deep_search") == ["true"]
                page.locator("#deep-search").uncheck()
                assert requests[-1].get("format") == ["4K", "HDR10+", "Dolby Atmos"]
                page.locator("#search").fill("démonstration")
                # Like iOS, choosing title sorting selects ascending order.
                # Toggle twice: the explicit direction must survive a reload.
                expect(page.locator("#sort-order")).to_have_text("↑ Croissant")
                page.locator("#sort-order").click()
                expect(page.locator("#sort-order")).to_have_text("↓ Décroissant")
                page.locator("#sort-order").click()
                page.locator("#toggle-filters").click()
                page.evaluate("scrollTo(0,0)")
                page.reload(wait_until="domcontentloaded")
                expect(page.locator(".media-card")).to_have_count(60)
                for control, value in selections.items():
                    assert_filter(page, control, value)
                expect(page.locator("#search")).to_have_value("démonstration")
                expect(page.locator('.format-option[aria-pressed="true"]')).to_have_count(3)
                assert requests[-1].get("format") == ["4K", "HDR10+", "Dolby Atmos"]
                expect(page.locator("#sort-order")).to_have_text("↑ Croissant")
                expect(page.locator("#filters")).to_be_hidden()
                expect(page.locator("#search")).to_be_visible()
                expect(page.locator(".quick-filters")).to_be_visible()
                assert requests[-1]["order"] == ["asc"] and requests[-1]["sort"] == ["title"]
                page.locator("#toggle-filters").click()
                page.locator(".media-card").first.click()
                expect(page.locator("#detail-dialog")).to_be_visible()
                # Copying the heading is not a navigation action.
                title = page.locator("#copy-media-title").inner_text()
                page.locator("#copy-media-title").click()
                expect(page.locator("#toast")).to_have_text("Titre copié.")
                assert page.locator("#copy-media-title").inner_text() == title
                # The poster opens a modal above the detail; both existing
                # poster and fanart can be browsed without cropping.
                page.locator("#open-artwork-gallery").click()
                expect(page.locator("#artwork-gallery-dialog")).to_be_visible()
                expect(page.locator("#artwork-gallery-counter")).to_have_text("1 / 2")
                assert (
                    page.locator("#artwork-gallery-image").evaluate(
                        "image=>getComputedStyle(image).objectFit"
                    )
                    == "contain"
                )
                page.locator("#artwork-gallery-next").click()
                expect(page.locator("#artwork-gallery-counter")).to_have_text("2 / 2")
                page.keyboard.press("ArrowLeft")
                expect(page.locator("#artwork-gallery-counter")).to_have_text("1 / 2")
                page.locator('[data-close="artwork-gallery-dialog"]').click()
                expect(page.locator("#artwork-gallery-dialog")).to_be_hidden()
                expect(page.locator("#detail-dialog")).to_be_visible()
                assert page.locator("html").evaluate("e=>e.classList.contains('modal-open')")
                expect(page.locator(".cast-member")).to_have_count(13)
                expect(page.locator(".person-photo img")).to_have_count(13)
                expect(page.locator(".person-photo img").first).to_have_js_property(
                    "complete", True
                )
                assert page.locator(".person-photo img").first.evaluate(
                    "image=>image.naturalWidth>0"
                )
                expect(
                    page.locator('.person-links a[href="https://www.themoviedb.org/person/100"]')
                ).to_have_count(1)
                expect(page.locator(".credits-section").last).to_contain_text("MUSIQUE")
                expect(page.locator(".person-name").first).to_have_attribute(
                    "data-search-person", "Interprète Exemple 0"
                )
                expect(page.locator(".person-photo").first).to_have_attribute(
                    "data-search-person", "Interprète Exemple 0"
                )
                expect(page.locator(".person-photo").first).to_have_attribute(
                    "aria-label", "Rechercher Interprète Exemple 0 dans la médiathèque"
                )
                # Wheel scrolling at a modal edge never moves or loads the catalogue.
                locked_top = page.locator("body").evaluate("e=>e.style.top")
                request_count = len(requests)
                dialog = page.locator("#detail-dialog")
                dialog.evaluate("e=>e.scrollTop=e.scrollHeight")
                bounds = dialog.bounding_box()
                page.mouse.move(
                    bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] - 20
                )
                page.mouse.wheel(0, 700)
                page.evaluate(
                    "()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))"
                )
                assert page.locator("body").evaluate("e=>e.style.top") == locked_top
                assert page.evaluate("scrollY") == 0 and len(requests) == request_count
                dialog.evaluate("e=>e.scrollTop=0")
                expect(page.locator(".detail-actions a").first).to_have_attribute(
                    "href", "https://www.youtube.com/watch?v=C6PbWhWGUrY"
                )
                expect(page.locator(".file-row code")).to_have_count(0)
                page.locator(".edition summary").first.click()
                expect(page.locator(".edition-grid")).to_contain_text("smb://nas/films/")
                page.locator(".edition summary").first.click()
                expect(page.locator("#personal-form")).to_have_count(0)
                expect(page.locator("#playback-section")).to_have_count(0)
                expect(page.locator("#test-play-target")).to_have_count(0)
                expect(page.locator("#trailer-link")).to_have_count(1)
                expect(page.locator("#connections-button")).to_have_text("Paramètres")
                page.locator("#open-playback").click()
                expect(page.locator("#play-dialog")).to_be_visible()
                selected_edition = page.locator("#play-edition").input_value()
                page.locator("#play-resume").uncheck()
                page.locator("#play-button").click()
                # Acknowledged playback closes the media dialogs and opens the
                # Kodi remote, rather than leaving a transient status behind.
                expect(page.locator("#kodi-remote-dialog")).to_be_visible(timeout=15000)
                assert play_calls[-1][2] == selected_edition and play_calls[-1][3] is False
                expect(page.locator("#play-dialog")).to_be_hidden()
                expect(page.locator("#detail-dialog")).to_be_hidden()
                page.locator("#remote-close").click()
                expect(page.locator("#kodi-remote-dialog")).to_be_hidden()
                # Reopening the same title retains its playback selection.
                page.locator(".media-card").first.click()
                expect(page.locator("#detail-dialog")).to_be_visible()
                page.locator("#open-playback").click()
                expect(page.locator("#play-edition")).to_have_value(selected_edition)
                expect(page.locator("#play-resume")).not_to_be_checked()
                page.locator('[data-close="play-dialog"]').click()
                assert page.locator("html").evaluate("e=>e.classList.contains('modal-open')")
                page.locator("#rating-button").hover()
                expect(page.locator("#rating-popover")).to_be_visible()
                expect(page.locator(".rating-choice")).to_have_count(10)
                page.locator('[data-rating="9"]').click()
                expect(page.locator("#rating-button .rating-value")).to_have_text("9")
                expect(page.locator("#rating-popover")).to_be_hidden()
                expect(page.locator("#watch-button")).to_be_enabled()
                page.locator("#watch-button").click()
                expect(page.locator("#watch-button")).to_have_attribute("aria-pressed", "true")
                expect(page.locator("#watch-button")).to_be_enabled()
                page.locator("#watch-button").click()
                expect(page.locator("#watch-button")).to_have_attribute("aria-pressed", "false")
                expect(page.locator("#watch-button")).to_be_enabled()
                page.locator("#watch-button").click()
                expect(page.locator("#watch-button")).to_be_enabled()
                page.locator("#rating-button").click()
                page.locator("#rating-slider").evaluate(
                    "input=>{input.value='8.5';input.dispatchEvent(new Event('input',{bubbles:true}));input.dispatchEvent(new Event('change',{bubbles:true}));}"
                )
                expect(page.locator("#rating-button .rating-value")).to_have_text("8.5")
                expect(page.locator("#rating-button")).to_be_enabled()
                expect(page.locator(".detail-intro .status-chip")).to_have_text("Vu")

                # A failed immediate save restores the confirmed value.
                def refuse_personal(route):
                    route.fulfill(
                        status=502,
                        content_type="application/json",
                        body=json.dumps({"error": {"message": "Échec simulé"}}),
                    )

                page.route("**/personal", refuse_personal)
                page.locator("#watch-button").click()
                expect(page.locator("#toast")).to_contain_text("Échec simulé")
                expect(page.locator("#watch-button")).to_have_attribute("aria-pressed", "true")
                page.unroute("**/personal", refuse_personal)
                expect(page.locator("#watch-button")).to_be_enabled()
                # Keyboard users can dismiss the editor without closing the film.
                page.locator("#rating-button").focus()
                expect(page.locator("#rating-popover")).to_be_visible()
                page.keyboard.press("Escape")
                expect(page.locator("#rating-popover")).to_be_hidden()
                expect(page.locator("#detail-dialog")).to_be_visible()
                page.locator("#add-to-list").click()
                page.locator("#choose-new-list input").fill("À voir ensemble")
                page.locator("#choose-new-list button").click()
                expect(page.locator("#choose-list-dialog")).not_to_be_visible()
                assert page.locator("html").evaluate("e=>e.classList.contains('modal-open')")
                expect(page.locator(".detail-intro")).to_contain_text("À voir ensemble")
                initial_calls = len(enriched_calls)
                page.locator("#refresh-metadata").click()
                expect(page.locator("#refresh-metadata")).to_be_enabled()
                assert len(enriched_calls) == initial_calls + 1
                trailer_options.append("https://www.youtube.com/watch?v=anotherDemo")
                page.locator("#refresh-metadata").click()
                expect(page.locator("#refresh-metadata")).to_be_enabled()
                expect(page.locator("#open-trailers")).to_have_count(1)
                expect(page.locator("#trailer-link")).to_have_count(0)
                page.locator("#open-trailers").click()
                expect(page.locator("#trailers-dialog")).to_be_visible()
                expect(page.locator(".trailer-choices a")).to_have_count(2)
                expect(page.locator(".trailer-choices a").last).to_have_attribute(
                    "href", trailer_options[-1]
                )
                page.context.route(
                    "https://www.youtube.com/**",
                    lambda route: route.fulfill(body="Synthetic trailer"),
                )
                with page.expect_popup() as trailer_popup:
                    page.locator(".trailer-choices a").last.click()
                trailer_popup.value.close()
                expect(page.locator("#trailers-dialog")).not_to_be_visible()
                assert page.locator("html").evaluate("e=>e.classList.contains('modal-open')")
                page.locator("#open-playback").click()
                expect(page.locator("#play-resume")).not_to_be_checked()
                page.locator('[data-close="play-dialog"]').click()
                expect(page.locator(".cast-member").first).to_contain_text("Personnage 0")
                expect(page.locator(".detail-intro .format-badge")).to_have_count(7)
                expect(page.locator(".detail-intro .format-badge img")).to_have_count(6)
                assert (
                    page.request.get(prefix + "static/format-icons/format-dolby-atmos.png").status
                    == 200
                )
                # Individual format logos are distinct; 1080p has no FHD caption.
                assert page.request.get(prefix + "static/format-logos.svg").status == 200
                intro = page.locator(".detail-intro").bounding_box()
                body = page.locator(".detail-body").bounding_box()
                assert abs(intro["x"] - body["x"]) < 2 and body["width"] > 500
                page.locator(".edition summary").click()
                expect(page.locator(".edition-formats")).to_be_visible()
                assert page.request.get(prefix + "static/cinema.svg").status == 200
                assert page.request.get(prefix + "static/format-logos.svg").status == 200
                screenshots = os.getenv("UI_SCREENSHOT_DIR")
                page.locator("#detail-dialog").evaluate("element=>element.scrollTop=0")
                if screenshots:
                    Path(screenshots).mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(Path(screenshots) / "detail-desktop.png"))
                page.set_viewport_size({"width": 390, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert page.locator("#detail-dialog").evaluate(
                    "element=>element.scrollWidth<=element.clientWidth"
                )
                mobile_body = page.locator(".detail-body").bounding_box()
                mobile_intro = page.locator(".detail-intro").bounding_box()
                assert mobile_body["width"] > 300 and mobile_body["y"] > mobile_intro["y"]
                if screenshots:
                    page.screenshot(path=str(Path(screenshots) / "detail-mobile.png"))
                page.locator('[data-close="detail-dialog"]').click()
                page.wait_for_function("!document.documentElement.classList.contains('modal-open')")
                assert not page.locator("html").evaluate("e=>e.classList.contains('modal-open')")
                page.set_viewport_size({"width": 1440, "height": 1000})
                page.locator("#lists-button").click()
                expect(page.locator(".saved-list-row")).to_have_count(1)
                page.locator("#list-add-button").click()
                page.locator("#list-search").fill("démonstration 001")
                expect(page.locator(".search-list-result")).to_have_count(1)
                page.locator("[data-add-list-media]").click()
                expect(page.locator(".saved-list-row")).to_have_count(2)
                page.locator('.saved-row-actions [data-direction="-1"]').nth(1).click()
                expect(page.locator(".saved-list-row").first).to_contain_text("001")
                page.locator("#list-sort").select_option("title")
                expect(page.locator("[data-move-list]")).to_have_count(0)
                page.locator("#list-sort").select_option("position")
                expect(page.locator(".saved-list-row").first).to_contain_text("001")
                page.set_viewport_size({"width": 390, "height": 844})
                assert page.locator("#lists-dialog").evaluate("e=>e.scrollWidth<=e.clientWidth")
                if screenshots:
                    page.screenshot(path=str(Path(screenshots) / "lists-mobile.png"))
                page.locator(".saved-list-row").first.locator("[data-remove-list-media]").click()
                expect(page.locator(".saved-list-row")).to_have_count(1)
                page.locator('[data-close="lists-dialog"]').click()
                # Opening the cached film again does not contact TMDB.
                # It was marked watched above, so clear the persisted unknown-state filter.
                choose_filter(page, "watch-status", "")
                expect(page.locator(".media-card").first).to_contain_text("080")
                page.locator(".media-card").first.click()
                expect(page.locator("#detail-dialog")).to_be_visible()
                assert len(enriched_calls) == initial_calls + 2
                page.locator('[data-close="detail-dialog"]').click()
                page.locator("#connections-button").click()
                # Kodi source details should never be squeezed by five action buttons.
                # Check actual geometry in both the mobile and desktop settings dialogs.
                for viewport in ({"width": 390, "height": 844}, {"width": 1280, "height": 850}):
                    page.set_viewport_size(viewport)
                    layout = page.locator(".kodi-source-card").first.evaluate("""
                        card => {
                            const summary = card.querySelector(':scope > div:first-child');
                            const actions = card.querySelector(':scope > .connection-actions');
                            const outer = card.getBoundingClientRect();
                            const info = summary.getBoundingClientRect();
                            const toolbar = actions.getBoundingClientRect();
                            return {
                                summaryWidth: info.width,
                                cardWidth: outer.width,
                                summaryBottom: info.bottom,
                                toolbarTop: toolbar.top,
                                toolbarWidth: toolbar.width,
                                horizontalOverflow: card.scrollWidth > card.clientWidth
                            };
                        }
                    """)
                    assert layout["summaryWidth"] >= layout["cardWidth"] * 0.8, layout
                    assert layout["toolbarTop"] >= layout["summaryBottom"] - 1, layout
                    assert layout["toolbarWidth"] >= layout["cardWidth"] * 0.8, layout
                    assert not layout["horizontalOverflow"], layout
                page.set_viewport_size({"width": 390, "height": 844})
                expect(page.locator("#settings-preferences-title")).to_have_count(0)
                expect(page.locator("#settings-language")).to_have_count(0)
                expect(page.locator("#header-language")).to_have_value("fr")
                page.locator("#connections-dialog").evaluate(
                    "element => element.scrollTop = element.scrollHeight"
                )
                page.locator('[data-close="connections-dialog"]').click()
                page.locator("#connections-button").click()
                assert page.locator("#connections-dialog").evaluate(
                    "element => element.scrollTop === 0"
                )
                expect(page.locator("#settings-language")).to_have_count(0)
                page.locator("#connection-tab-ai").click()
                page.locator("#test-tmdb").click()
                expect(page.locator("#tmdb-test-result")).to_contain_text("Connexion TMDB réussie")
                page.locator("#connection-tab-sources").click()
                page.locator("[data-test-player]").click()
                expect(page.locator('[id^="player-result-"]')).to_contain_text(
                    "Connexion Kodi réussie"
                )
                page.locator('[data-close="connections-dialog"]').click()
                # Closing a film restores a nonzero catalogue scroll position.
                card_down = page.locator(".media-card").nth(25)
                card_down.scroll_into_view_if_needed()
                card_down.click()
                expect(page.locator("#detail-dialog")).to_be_visible()
                saved_y = -float(page.locator("body").evaluate("e=>e.style.top").removesuffix("px"))
                assert saved_y > 0
                page.locator('[data-close="detail-dialog"]').click()
                expect(page.locator("#detail-dialog")).not_to_be_visible()
                page.wait_for_function("!document.documentElement.classList.contains('modal-open')")
                assert abs(page.evaluate("scrollY") - saved_y) < 2
                # A catalogue shortcut creates a list, then adds a whole TV show.
                series_source = store.save_source(
                    {"name": "Séries de démonstration", "type": "kodi"}
                )
                store.apply_snapshot(
                    series_source["id"],
                    [
                        Record(
                            "tvshow:1",
                            "tvshow",
                            "Série de démonstration",
                            identifiers={"tmdb": "9999"},
                        )
                    ],
                )
                page.locator("#create-list-button").click()
                expect(page.locator("#new-list-form")).to_be_visible()
                page.locator("#new-list-form input").fill("Séries à suivre")
                page.locator("#new-list-form button").click()
                expect(page.locator("#selected-list option:checked")).to_contain_text(
                    "Séries à suivre"
                )
                new_list_id = page.locator("#selected-list").input_value()
                page.locator("#list-add-button").click()
                page.locator("#list-search").fill("Série de démonstration")
                expect(page.locator(".search-list-result")).to_have_count(1)
                page.locator("[data-add-list-media]").click()
                expect(page.locator(".saved-media")).to_contain_text("Série de démonstration")
                page.locator(".saved-media").click()
                expect(page.locator(".detail-intro")).to_contain_text("Séries à suivre")
                page.locator('[data-close="detail-dialog"]').click()
                page.locator('[data-close="lists-dialog"]').click()
                page.reload(wait_until="domcontentloaded")
                expect(page.locator("#create-list-button")).to_be_visible()
                page.locator("#lists-button").click()
                expect(page.locator("#selected-list")).to_have_value(new_list_id)
                expect(page.locator(".saved-media")).to_contain_text("Série de démonstration")
                page.set_viewport_size({"width": 390, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
                if screenshots:
                    page.screenshot(path=str(Path(screenshots) / "series-list-mobile.png"))
                page.locator('[data-close="lists-dialog"]').click()
                if screenshots:
                    page.evaluate("scrollTo(0,0)")
                    page.screenshot(path=str(Path(screenshots) / "lists-catalogue-mobile.png"))
                fallback = new_flat_catalogue_page(
                    browser,                     locale="fr-FR", viewport={"width": 1440, "height": 1000}
                )
                fallback.add_init_script("delete window.IntersectionObserver")
                fallback.goto(prefix, wait_until="domcontentloaded")
                expect(fallback.locator(".media-card")).to_have_count(60)
                fallback.locator("#load-more").click()
                expect(fallback.locator(".media-card")).to_have_count(120)
                # Missing configuration leaves explicit actions in the film sheet.
                settings.tmdb_api_token = ""
                store.delete_player(player["id"])
                unconfigured = new_flat_catalogue_page(
                    browser,                     locale="fr-FR", viewport={"width": 390, "height": 844}
                )
                unconfigured.goto(prefix, wait_until="domcontentloaded")
                expect(unconfigured.locator("#filters")).to_be_hidden()
                expect(unconfigured.locator("#search")).to_be_visible()
                expect(unconfigured.locator(".quick-filters")).to_be_visible()
                unconfigured.locator("#toggle-filters").click()
                unconfigured.locator("#kind").select_option("movie")
                unconfigured.locator(".media-card").first.click()
                expect(unconfigured.locator("#enrichment-status")).to_contain_text(
                    "TMDB n’est pas configuré"
                )
                unconfigured.locator("#open-playback").click()
                expect(
                    unconfigured.get_by_role(
                        "button", name="Configurer une instance Kodi", exact=True
                    )
                ).to_be_visible()
                unconfigured.locator('[data-close="play-dialog"]').click()
                unconfigured.get_by_role(
                    "button", name="Configurer TMDB dans les paramètres", exact=True
                ).click()
                expect(unconfigured.locator("#test-tmdb")).to_be_disabled()
                expect(unconfigured.locator("#connection-content")).to_contain_text(
                    "TMDB_API_TOKEN"
                )
                reader = new_flat_catalogue_page(browser, locale="fr-FR", viewport={"width": 390, "height": 844})
                reader.route(
                    "**/auth/session",
                    lambda route: route.fulfill(
                        content_type="application/json",
                        body=json.dumps(
                            {"role": "read", "csrf_token": None, "access_method": "session"}
                        ),
                    ),
                )
                reader.goto(prefix, wait_until="domcontentloaded")
                expect(reader.locator(".media-card")).to_have_count(60)
                expect(reader.locator("#create-list-button")).to_be_hidden()
                reader.locator(".media-card").first.click()
                expect(reader.locator("#rating-button")).to_be_disabled()
                expect(reader.locator("#watch-button")).to_be_disabled()
                reader.locator('[data-close="detail-dialog"]').click()
                reader.locator('[data-action="lists"]').click()
                expect(reader.locator("#lists-content")).to_contain_text("Accès en lecture seule")
                expect(reader.locator("#new-list-form")).to_have_count(0)
                # English follows browser language, including async-rendered text.
                english = new_flat_catalogue_page(browser, locale="en-US", viewport={"width": 1150, "height": 800})
                english_errors = []
                english.on("pageerror", lambda error: english_errors.append(str(error)))
                english.goto(prefix, wait_until="domcontentloaded")
                expect(english).to_have_title("Home Media Catalog")
                expect(english.locator("html")).to_have_attribute("lang", "en")
                expect(english.locator("#header-language")).to_have_value("en")
                expect(english.locator("#lists-button")).to_have_text("My lists")
                expect(english.locator(".media-card")).to_have_count(60)
                expect(english.locator("#toggle-filters")).to_contain_text("Filters and sorting")
                expect(english.locator("#search")).to_have_attribute(
                    "placeholder", "Search original or localized titles…"
                )
                expect(english.locator('[data-quick="unwatched"]')).to_have_text("To watch")
                english.locator(".media-card").first.click()
                expect(english.locator("#add-to-list")).to_contain_text("Add to a list")
                # Both portrait and name search local indexed credits, not
                # the external TMDB person page.
                english.locator(".person-photo").first.click()
                expect(english.locator("#detail-dialog")).not_to_be_visible()
                expect(english.locator("#search")).to_have_value("Interprète Exemple 0")
                expect(english.locator("#deep-search")).to_be_checked()
                expect(english.locator(".media-card")).to_have_count(60)
                english.locator(".media-card").first.click()
                english.locator(".person-name").first.click()
                expect(english.locator("#detail-dialog")).not_to_be_visible()
                expect(english.locator("#search")).to_have_value("Interprète Exemple 0")
                expect(english.locator(".media-card")).to_have_count(60)
                english.locator("#connections-button").click()
                expect(english.locator("#connections-dialog h2")).to_have_text("Settings")
                expect(english.locator("#settings-preferences-title")).to_have_count(0)
                expect(english.locator("#header-language")).to_have_value("en")
                expect(english.locator("#connection-content")).to_contain_text(
                    "Generate pairing code"
                )
                english.locator('[data-close="connections-dialog"]').click()
                english.locator("#header-language").select_option("fr")
                expect(english.locator("html")).to_have_attribute("lang", "fr")
                expect(english.locator("#lists-button")).to_have_text("Mes listes")
                expect(english.locator("#header-language")).to_have_value("fr")
                english.reload(wait_until="domcontentloaded")
                expect(english.locator("#header-language")).to_have_value("fr")
                english.locator("#connections-button").click()
                expect(english.locator("#header-language")).to_have_value("fr")
                english.locator('[data-close="connections-dialog"]').click()
                english.locator("#header-language").select_option("en")
                expect(english.locator("html")).to_have_attribute("lang", "en")
                expect(english.locator("#header-language")).to_have_value("en")
                english.close()
                assert not english_errors, english_errors
                assert not errors, errors
                browser.close()
                print(
                    "Browser checks passed: scroll batches, preserved cards/position, filters, list/grid, retry, cancellation, mobile/desktop detail, casting/portraits/TMDB cache/refresh, personal edits, ordered lists/search, Kodi edition playback/path, format logos, favicon, manual fallback, Ingress prefix."
                )
        finally:
            enrichment_patch.stop()
            playback_patch.stop()
            tmdb_probe_patch.stop()
            player_probe_patch.stop()
            server.should_exit = True
            thread.join(timeout=5)


if __name__ == "__main__":
    main()
