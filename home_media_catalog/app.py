"""Versioned REST API consumed identically by the web UI and native clients."""

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import math
import os
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from cryptography.fernet import InvalidToken
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, UnidentifiedImageError
from starlette.middleware.cors import CORSMiddleware

from . import DATA_MODEL_VERSION, __version__
from .ai import (
    AIConfiguration,
    AISearchInput,
    AISettingsInput,
    interpret_prompt,
    interpret_result_refinement,
)
from .ai_hybrid import hybrid_page
from .ai_single_model import single_model_page
from .ai_streaming import StreamingAIInput, recommend_streaming
from .ai_usage import (
    AIBudgetExceeded,
    AIPriceUnavailable,
    AIUsageLedger,
    usage_session,
)
from .ai_vectors import SemanticIndex, embed
from .artwork import Artwork, ArtworkError
from .auth import COOKIE, Auth, Principal, authenticated, secure_equal, writable
from .backup import MAX_BACKUP_BYTES, export_backup, import_backup
from .compatibility import mobile_compatibility
from .connectors.base import ConnectorError, Record
from .connectors.kodi import KodiConnector
from .device_secrets import (
    expected_revision,
    read_private_secret,
    secret_revision,
    write_private_secret,
)
from .enrichment import (
    TmdbRateLimited,
    enrich_tmdb,
    enrich_tmdb_season_guide,
    probe_tmdb,
    resolve_tmdb_poster,
    tmdb_connection,
    tmdb_metrics_lookup,
    tmdb_poster_gallery,
)
from .internal_catalog import (
    find_tmdb,
    is_multi_season_boxset,
    lookup_disc_barcode,
    physical_season_in_title,
    tmdb_physical_season,
    tmdb_season_profile_from_identifiers,
    tmdb_series_season_profile,
)
from .list_thumbnails import CollectionThumbnails, ListThumbnails
from .models import (
    CatalogueStatus,
    ConnectionResult,
    CustomTitleInput,
    DeviceCollectionSnapshot,
    EditionHDRInput,
    EditionTechnicalFormatsInput,
    EpisodeWatchInput,
    EpisodeWatchResult,
    ErrorResponse,
    Facets,
    FavoriteInput,
    FavoriteOrderInput,
    FavoriteView,
    LikedPersonInput,
    LikedPersonView,
    InternalEditionUpdate,
    InternalMediaInput,
    JobView,
    Kind,
    KodiConnectionInput,
    ListBulkAddInput,
    ListBulkAddResult,
    ListInput,
    ListItemInput,
    ListOrderInput,
    ListPage,
    ListView,
    ManualCollectionInput,
    ManualCollectionItemsInput,
    MariaDBConnectionInput,
    MariaDBDatabasesResult,
    MediaDetail,
    MediaMetadataInput,
    MediaPage,
    PairingRedeem,
    PairingRequest,
    PersonalInput,
    PlaybackFallbackState,
    PlaybackFallbackUpdate,
    PlaybackLocationInput,
    PlaybackLocationView,
    PlaybackResumeInput,
    PlayerInput,
    PlayerView,
    PlayInput,
    PlayResult,
    ReplayResponse,
    SeasonGuideEpisode,
    SeasonSummary,
    SessionInput,
    SessionView,
    SortField,
    SourceConversionInput,
    SourceInput,
    SourceView,
    TmdbPosterChoiceInput,
    WatchStatus,
    WritebackStatus,
)
from .news import build_news_router
from .playback_browser import _credentials, browse_location, safe_path, stream_location
from .playback_cloud import CloudOAuth, CloudOAuthError
from .playback_discovery import discover_upnp
from .playback_media import (
    media_stream,
    network_source,
    onedrive_source,
    parse_video_copy,
    probe,
    subtitle_vtt,
)
from .playback_operations import mutate_location, search_location
from .playback_thumbnails import thumbnail_location
from .playback_transcode import browser_transcode
from .players import play
from .players import probe as probe_player
from .settings import Settings
from .store import Store
from .streaming import (
    _bootstrap_catalogue_watch_progress,
    _merge,
    _mirror_catalogue_episode_edit,
    _mirror_catalogue_personal,
    _reconcile_catalogue_personal,
    _reconcile_streaming_catalogue,
    _reconcile_watch_progress,
    build_streaming_router,
)
from .sync import BusyError, SyncManager
from .utils import client_modified_at
from .writeback import propagate_personal

_LOG = logging.getLogger(__name__)

API = "/api/v1"
STATIC = Path(__file__).parent / "static"


def unsecret(model) -> dict:
    value = model.model_dump()
    config = value.get("config", value)
    for secret in ("password", "remote_api_key"):
        if config.get(secret) is not None:
            config[secret] = config[secret].get_secret_value()
    return value


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.validate()
    # An explicitly configured environment credential always wins. The
    # provisioned secret lives outside catalogue DB, exports and static files.
    tmdb_secret_path = settings.data_dir / "tmdb-device-token"
    # An environment key cannot be replaced or removed from a device.
    tmdb_environment_managed = bool(settings.tmdb_api_token.strip())
    if not settings.tmdb_api_token.strip():
        try:
            settings.tmdb_api_token = tmdb_secret_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            pass
    tmdb_credential_lock = asyncio.Lock()
    streaming_availability_secret_path = settings.data_dir / "streaming-availability-key"
    streaming_availability_lock = asyncio.Lock()
    store = Store(settings.data_dir / "catalogue.db")
    sync = SyncManager(store, settings)
    auth = Auth(settings, store)
    ai_config = AIConfiguration(settings.data_dir)
    ai_usage = AIUsageLedger(settings.data_dir)
    ai_index = SemanticIndex(settings.data_dir)
    ai_index_lock = asyncio.Lock()
    ai_index_task: asyncio.Task | None = None
    ai_index_error: str | None = None
    ai_index_dirty = asyncio.Event()
    ai_limit = asyncio.Semaphore(3)
    ai_rate_lock = asyncio.Lock()
    ai_attempts: dict[str, deque[float]] = defaultdict(deque)
    personal_edit_lock = asyncio.Lock()
    cloud_auth = CloudOAuth(settings, store)

    @asynccontextmanager
    async def lifespan(app):
        await asyncio.to_thread(store.initialize)
        # The catalogue tables exist only after initialize() within lifespan.
        # Recover streaming hearts that arrived before local-first media uploads.
        await asyncio.to_thread(
            lambda: _reconcile_streaming_catalogue(store, _merge(store, []))
        )
        # Migrate legacy per-media and per-episode watch state once, before
        # projecting any newer synced episode inventories.
        await asyncio.to_thread(_bootstrap_catalogue_watch_progress, store)
        # Replay locally committed iPhone ratings and film watch flags after
        # server restart or catalogue reimport, then derive TV episode states.
        await asyncio.to_thread(
            lambda: _reconcile_catalogue_personal(store, _merge(store, []))
        )
        await asyncio.to_thread(
            lambda: _reconcile_watch_progress(store, _merge(store, []))
        )
        await asyncio.to_thread(auth.load_devices)
        await sync.bootstrap_empty_catalogue()
        # Reconcile the persisted vector index on every server start. Scheduling
        # is immediate and non-blocking; unchanged documents cost no API calls.
        start_ai_index(immediate=True)
        start_artwork_repair()
        nonlocal tmdb_worker_task
        tmdb_worker_task = asyncio.create_task(periodic_tmdb_enrichment())
        # A running bulk rating refresh resumes after a container restart.
        nonlocal rating_worker_task
        rating_worker_task = asyncio.create_task(periodic_tmdb_rating_refresh())
        # Network outages, transient TMDB throttling and late imports must not
        # leave a poster permanently missing until a container restart.
        nonlocal artwork_repair_timer
        artwork_repair_timer = asyncio.create_task(periodic_artwork_repair())
        discovery = None
        if settings.discovery_enabled:
            from .discovery import BonjourPublisher

            discovery = BonjourPublisher(settings.discovery_name, settings.discovery_port)
            await asyncio.to_thread(discovery.start)
        try:
            yield
        finally:
            if discovery:
                await asyncio.to_thread(discovery.stop)
            await sync.close()
            if tmdb_worker_task and not tmdb_worker_task.done():
                tmdb_worker_task.cancel()
                try:
                    await tmdb_worker_task
                except asyncio.CancelledError:
                    pass
            if rating_worker_task and not rating_worker_task.done():
                rating_worker_task.cancel()
                try:
                    await rating_worker_task
                except asyncio.CancelledError:
                    pass
            if artwork_repair_timer and not artwork_repair_timer.done():
                artwork_repair_timer.cancel()
                try:
                    await artwork_repair_timer
                except asyncio.CancelledError:
                    pass
            if artwork_repair_task and not artwork_repair_task.done():
                artwork_repair_task.cancel()
                try:
                    await artwork_repair_task
                except asyncio.CancelledError:
                    pass
            if ai_index_task and not ai_index_task.done():
                ai_index_task.cancel()
                try:
                    await ai_index_task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(
        title="Home Media Catalog API",
        version=__version__,
        lifespan=lifespan,
        description="API v1 for Kodi MariaDB and physical collections. Bearer authentication for native clients; the web interface uses the same endpoints. Watch status unknown is distinct from unwatched.",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        responses={
            code: {"model": ErrorResponse} for code in (401, 403, 404, 409, 413, 422, 429, 502)
        },
    )
    app.state.store, app.state.auth, app.state.sync = store, auth, sync
    app.include_router(build_streaming_router(store, settings))
    app.include_router(build_news_router(settings))
    app.state.playback_oauth = cloud_auth
    app.state.playback_nfs_mounts = settings.playback_nfs_mounts
    app.state.artwork = Artwork(settings)
    app.state.data_dir = settings.data_dir
    thumbnails = ListThumbnails(store, app.state.artwork, settings.data_dir)
    app.state.list_thumbnails = thumbnails
    collection_thumbnails = CollectionThumbnails(store, app.state.artwork, settings.data_dir)
    app.state.collection_thumbnails = collection_thumbnails
    enrichment_lock = asyncio.Lock()
    tmdb_worker_task: asyncio.Task | None = None
    tmdb_wakeup = asyncio.Event()
    rating_worker_task: asyncio.Task | None = None
    rating_wakeup = asyncio.Event()
    tmdb_worker_status = {"running": False, "last_media_id": None,
                          "last_completed": None, "last_error": None}
    artwork_repair_task: asyncio.Task | None = None
    artwork_repair_timer: asyncio.Task | None = None
    artwork_repair_pending = False
    # Avoid repeatedly calling TMDB for an ID known to be unavailable.
    poster_on_demand_retry_after: dict[str, float] = {}
    artwork_repair_status = {
        "running": False, "checked": 0, "repaired": 0, "failed": 0,
        "unmatched": 0, "last_error": None, "last_media_id": None,
        "last_run_started": None, "last_run_finished": None,
    }
    def tmdb_cooldown_active() -> bool:
        retry_at = store.tmdb_retry_state().get("retry_at")
        if retry_at:
            try:
                return datetime.fromisoformat(retry_at) > datetime.now(UTC)
            except (TypeError, ValueError):
                pass
        return False

    async def note_tmdb_rate_limit(exc: TmdbRateLimited) -> None:
        previous = await asyncio.to_thread(store.tmdb_retry_state)
        new_retry_at = datetime.now(UTC) + timedelta(seconds=exc.retry_after)
        old_retry_at = previous.get("retry_at")
        if old_retry_at:
            try:
                new_retry_at = max(new_retry_at, datetime.fromisoformat(old_retry_at))
            except (TypeError, ValueError):
                pass
        previous["retry_at"] = new_retry_at.isoformat()
        previous["last_error"] = str(exc)
        await asyncio.to_thread(store.save_tmdb_retry_state, previous)

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "X-CSRF-Token", "X-Modified-At"],
        )

    @app.middleware("http")
    async def client_modification_time(request, call_next):
        # Devices replaying journaled edits send the time of the original change.
        token = client_modified_at.set(request.headers.get("X-Modified-At"))
        try:
            return await call_next(request)
        finally:
            client_modified_at.reset(token)

    @app.middleware("http")
    async def security_headers(request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        # SAMEORIGIN preserves embedding under Home Assistant ingress.
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        # Format badges reuse a small fixed set of public PNG/SVG files across
        # thousands of cards. Cache them locally instead of downloading the
        # same logos again whenever the page is opened or scrolled.
        # Do not apply this policy to API data or mutable application scripts.
        path = request.url.path
        is_format_asset = (
            "/static/format-icons/" in path
            or path.endswith("/static/format-logos.svg")
        )
        if is_format_asset and response.status_code in (200, 304):
            # No 'immutable': updated logos must eventually refresh even
            # though these static filenames are not content-hashed.
            response.headers["Cache-Control"] = "public, max-age=604800"
        elif (
            "/lists/" in path
            and "/thumbnails/" in path
            and response.status_code == 200
        ):
            response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        elif (
            "/api/v1/media/" in path
            and "/artwork/" in path
            and response.status_code in (200, 304)
            and response.headers.get("ETag")
        ):
            # Media artwork is private (authenticated), but rarely changes.
            # The content ETag avoids downloading unchanged bytes after one
            # day; the artwork-change cursor busts only the affected browser
            # URL immediately when an administrator replaces a poster.
            response.headers["Cache-Control"] = "private, max-age=86400, must-revalidate"
            # Never reuse an authenticated image across bearer/cookie sessions
            # merely because the media URL happens to match.
            response.headers["Vary"] = "Authorization, Cookie"
        else:
            response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        codes = {
            401: "unauthorized",
            403: "forbidden",
            404: "not_found",
            409: "conflict",
            413: "payload_too_large",
            422: "invalid_request",
            429: "rate_limited",
            502: "upstream_error",
        }
        return JSONResponse(
            {
                "error": {
                    "code": codes.get(exc.status_code, "request_error"),
                    "message": str(exc.detail),
                }
            },
            status_code=exc.status_code,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Do not echo input values: a malformed request may include passwords.
        details = [
            {"location": list(e["loc"]), "message": e["msg"], "type": e["type"]}
            for e in exc.errors()
        ]
        return JSONResponse(
            {
                "error": {
                    "code": "invalid_request",
                    "message": "Invalid request parameters.",
                    "details": details,
                }
            },
            status_code=422,
        )

    @app.get("/healthz", include_in_schema=False)
    def health():
        return {"status": "ok"}

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/service-worker.js", include_in_schema=False)
    def service_worker():
        # Serve from the site root so it can recover the application shell
        # after a reload while the server is temporarily offline.
        return FileResponse(STATIC / "service-worker.js", media_type="text/javascript")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/docs", include_in_schema=False, dependencies=[Depends(authenticated)])
    def docs():
        return get_swagger_ui_html(
            openapi_url="api/v1/openapi.json", title="Home Media Catalog API v1"
        )

    @app.get(API + "/openapi.json", include_in_schema=False, dependencies=[Depends(authenticated)])
    def schema():
        return app.openapi()

    @app.get(API + "/discovery", include_in_schema=False)
    def discovery_info(response: Response):
        # Negotiation must never use a stale reverse-proxy response after a
        # Docker upgrade. No credentials or sensitive server data are exposed.
        response.headers["Cache-Control"] = "no-store, max-age=0"
        return {
            "service": "home-kodi-library",
            "api_version": "v1",
            "server_version": __version__,
            "data_model_version": DATA_MODEL_VERSION,
            "pairing": True,
            "mobile_compatibility": mobile_compatibility(),
            # Additive capabilities allow newer mobile clients to avoid calling
            # routes missing on an older, otherwise contract-compatible NAS.
            "capabilities": [
                "ai_search",
                "ai_streaming_recommendations",
                "bulk_list_add",
                "ai_refine_results",
                "kodi_local_stream",
                "playback_locations",
                "playback_fallback_sync",
                "playback_trusted_device_sync",
                "playback_discovery",
                "playback_cloud_oauth",
                "kodi_clean",
                "media_details_batch",
                "tmdb_device_credentials",
                "tmdb_rating_refresh",
                "streaming_tmdb_discovery",
                "streaming_chart_fallback",
                "streaming_state_sync",
                "streaming_reference_unscoped",
                "catalogue_popularity",
                "client_work_ids",
                "kodi_source_identities",
                "internal_genres",
                # 3D side-by-side/top-and-bottom resolution is per eye.
                "kodi_stereoscopic_resolution",
            ],
        }

    @app.post(
        API + "/pairing/start",
        dependencies=[Depends(writable)],
        tags=["Authentication"],
    )
    def start_pairing(request: PairingRequest, http_request: Request):
        """Bootstrap an authenticated TLS pin through a physical QR scan."""
        import base64
        import io
        import os
        from urllib.parse import urlencode

        import qrcode

        from .tls import fingerprint

        result = auth.start_pairing(request.role)
        host = http_request.url.hostname or ""
        if not host:
            raise HTTPException(422, "Server hostname unavailable for pairing.")
        # The QR transports the certificate fingerprint out-of-band.
        # The iPhone must not fetch this fingerprint from an untrusted URL.
        port = int(os.getenv("TLS_PUBLIC_PORT", "8443"))
        hostname = "[" + host + "]" if ":" in host and not host.startswith("[") else host
        address = f"https://{hostname}:{port}/"
        payload = "home-media-catalog://pair?" + urlencode({
            "url": address, "code": result["code"],
            "pin": fingerprint(settings.data_dir),
        })
        image = qrcode.make(payload)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return {**result, "https_url": address,
                "fingerprint": fingerprint(settings.data_dir),
                "qr_png": base64.b64encode(buffer.getvalue()).decode("ascii")}

    @app.post(API + "/pairing/redeem", tags=["Authentication"])
    def redeem_pairing(request: PairingRedeem, http_request: Request):
        # The sole unauthenticated mutation; bounded lifetime, one use,
        # per-peer and global throttles, with five failures per issued code.
        peer = http_request.client.host if http_request.client else "unknown"
        return auth.redeem_pairing(request.code, request.device_name, peer)

    @app.get(
        API + "/pairing/devices",
        dependencies=[Depends(writable)],
        tags=["Authentication"],
    )
    def paired_devices():
        return store.device_tokens()

    @app.delete(
        API + "/pairing/devices/{token_hash}",
        status_code=204,
        dependencies=[Depends(writable)],
        tags=["Authentication"],
    )
    def revoke_paired_device(token_hash: str):
        if len(token_hash) != 64 or any(char not in "0123456789abcdef" for char in token_hash):
            raise HTTPException(404, "Unknown paired device.")
        if not auth.revoke_device(token_hash):
            raise HTTPException(404, "Unknown paired device.")

    @app.post(API + "/auth/session", response_model=SessionView, tags=["Authentication"])
    def login(data: SessionInput, request: Request, response: Response):
        address = request.client.host if request.client else "unknown"
        session_id, principal = app.state.auth.login(data.token.get_secret_value(), address)
        response.set_cookie(
            COOKIE,
            session_id,
            max_age=12 * 3600,
            httponly=True,
            secure=settings.secure_cookie or request.url.scheme == "https",
            samesite="lax",
            path="/",
        )
        return {"role": principal.role, "csrf_token": principal.csrf}

    @app.get(API + "/auth/session", response_model=SessionView, tags=["Authentication"])
    def session(principal: Principal = Depends(authenticated)):
        return {
            "role": principal.role,
            "csrf_token": principal.csrf,
            "access_method": principal.via,
        }

    @app.delete(API + "/auth/session", status_code=204, tags=["Authentication"])
    def logout(request: Request, response: Response, principal: Principal = Depends(authenticated)):
        if principal.via == "session" and not secure_equal(
            request.headers.get("X-CSRF-Token", ""), principal.csrf or ""
        ):
            raise HTTPException(403, "Invalid CSRF token.")
        app.state.auth.sessions.pop(request.cookies.get(COOKIE, ""), None)
        response.delete_cookie(COOKIE, path="/")

    @app.get(
        API + "/status",
        response_model=CatalogueStatus,
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    def status():
        return {
            "version": __version__,
            "data_model_version": DATA_MODEL_VERSION,
            "api_version": "v1",
            "mobile_compatibility": mobile_compatibility(),
            **store.status(),
            "tmdb_available": bool(settings.tmdb_api_token.strip()),
            "tmdb_enrichment": {
                "pending": len(store.tmdb_enrichment_candidates())
                if settings.tmdb_api_token.strip() else 0,
                "running": tmdb_worker_status["running"],
                "last_completed": tmdb_worker_status["last_completed"],
                "last_media_id": tmdb_worker_status["last_media_id"],
                **store.tmdb_retry_state(),
            },
        }

    def ai_index_status():
        if ai_config.status()["provider"] != "openai":
            return None
        docs = store.ai_documents()
        model = ai_config.status()["embedding_model"]
        return {
            **ai_index.status(docs, model),
            "running": bool(ai_index_task and not ai_index_task.done()),
            "error": ai_index_error,
        }

    async def run_ai_index():
        nonlocal ai_index_error
        async with ai_index_lock:
            if ai_config.status()["provider"] != "openai":
                return
            credentials = ai_config.credentials()
            if not credentials:
                return
            ai_index_error = None
            try:
                documents = await asyncio.to_thread(store.ai_documents)
                with usage_session(ai_usage, ai_config.status()["monthly_budget_usd"], "indexing"):
                    await ai_index.refresh(
                        documents, ai_config.status()["embedding_model"], credentials[1]
                    )
            except (AIBudgetExceeded, AIPriceUnavailable) as exc:
                ai_index_error = str(exc)
            except (httpx.HTTPError, ValueError, OSError) as exc:
                _LOG.warning("AI indexing failed: %s", type(exc).__name__)
                ai_index_error = "Could not build vector index. Check API key and embedding model."

    async def run_ai_index_debounced(*, immediate: bool = False):
        # Startup reconciliation begins immediately. Later catalogue changes
        # retain the debounce to coalesce imports and Kodi synchronizations.
        while ai_index_dirty.is_set():
            ai_index_dirty.clear()
            if not immediate:
                await asyncio.sleep(3)
            immediate = False
            await run_ai_index()

    def start_ai_index(*, immediate: bool = False):
        nonlocal ai_index_task
        if ai_config.status()["provider"] != "openai" or not ai_config.credentials():
            return
        ai_index_dirty.set()
        if ai_index_task is None or ai_index_task.done():
            ai_index_task = asyncio.create_task(run_ai_index_debounced(immediate=immediate))

    async def warm_poster_dependents(media_id: str) -> None:
        members = await asyncio.to_thread(store.artwork_dependents, media_id)
        await asyncio.gather(
            *(collection_thumbnails.warm(item) for item in members["collections"]),
            *(thumbnails.warm(item) for item in members["lists"]),
            return_exceptions=True,
        )

    async def recover_poster_on_demand(
        media_id: str, *, broken_source: bool = False
    ) -> tuple[bytes, str] | None:
        """Resolve an exact provider ID when a visible image is absent or broken.

        A failed CLZ source URL must not prevent TMDB recovery; server and iOS
        can request the same authenticated image endpoint.
        """
        if not settings.tmdb_api_token.strip() or tmdb_cooldown_active():
            return None
        if poster_on_demand_retry_after.get(media_id, 0) > time.monotonic():
            return None
        try:
            async with enrichment_lock:
                detail = await asyncio.to_thread(store.detail, media_id)
                if not detail or detail.get("kind") not in ("movie", "tvshow"):
                    return None
                reference = await resolve_tmdb_poster(detail, settings.tmdb_api_token)
                if reference is None:
                    poster_on_demand_retry_after[media_id] = time.monotonic() + 3600
                    return None
                data, mime = await app.state.artwork.get([reference])
                changed = await asyncio.to_thread(
                    store.save_poster_artwork, media_id, reference,
                    replace_broken=broken_source
                )
            if changed:
                await warm_poster_dependents(media_id)
            poster_on_demand_retry_after.pop(media_id, None)
            return data, mime
        except asyncio.CancelledError:
            raise
        except TmdbRateLimited as exc:
            await note_tmdb_rate_limit(exc)
            poster_on_demand_retry_after[media_id] = (
                time.monotonic() + exc.retry_after)
            return None
        except (ConnectorError, ArtworkError, OSError, ValueError) as exc:
            poster_on_demand_retry_after[media_id] = time.monotonic() + 300
            _LOG.warning("Targeted poster repair for %s failed: %s", media_id, exc)
            return None

    async def repair_missing_posters() -> None:
        nonlocal artwork_repair_pending, artwork_repair_status
        artwork_repair_status = {
            "running": True, "checked": 0, "repaired": 0, "failed": 0,
            "unmatched": 0, "last_error": None, "last_media_id": None,
            "last_run_started": datetime.now(UTC).isoformat(),
            "last_run_finished": None,
        }
        try:
            ids = await asyncio.to_thread(store.missing_poster_ids)
            for media_id in ids:
                if tmdb_cooldown_active():
                    break
                await asyncio.sleep(0.35)  # Bounded TMDB traffic; never parallelize bulk find calls.
                try:
                    async with enrichment_lock:
                        detail = await asyncio.to_thread(store.detail, media_id)
                        if not detail or detail.get("artwork", {}).get("poster"):
                            continue
                        reference = await resolve_tmdb_poster(detail, settings.tmdb_api_token)
                        if reference:
                            # Only publish a poster after its actual JPEG/PNG bytes
                            # were fetched and validated by the image pipeline.
                            await app.state.artwork.get([reference])
                            changed = await asyncio.to_thread(
                                store.save_poster_artwork, media_id, reference
                            )
                        else:
                            changed = False
                            artwork_repair_status["unmatched"] += 1
                    if changed:
                        artwork_repair_status["repaired"] += 1
                        await warm_poster_dependents(media_id)
                except asyncio.CancelledError:
                    raise
                except TmdbRateLimited as exc:
                    await note_tmdb_rate_limit(exc)
                    artwork_repair_status["failed"] += 1
                    artwork_repair_status["last_media_id"] = media_id
                    artwork_repair_status["last_error"] = str(exc)
                    break
                except Exception as exc:
                    artwork_repair_status["failed"] += 1
                    artwork_repair_status["last_media_id"] = media_id
                    artwork_repair_status["last_error"] = str(exc)
                    _LOG.warning("Artwork repair failed for %s: %s", media_id, exc)
                    if isinstance(exc, ConnectorError) and "limite temporairement" in str(exc):
                        # Do not hammer TMDB while it is returning HTTP 429.
                        break
                finally:
                    artwork_repair_status["checked"] += 1
        finally:
            artwork_repair_status["running"] = False
            artwork_repair_status["last_run_finished"] = datetime.now(UTC).isoformat()
            if artwork_repair_pending:
                artwork_repair_pending = False
                # The current worker is still marked running in its own
                # finally block. Schedule a fresh pass after it has completed.
                asyncio.get_running_loop().call_later(0.1, start_artwork_repair)

    def start_artwork_repair() -> None:
        nonlocal artwork_repair_task, artwork_repair_pending
        if not settings.tmdb_api_token.strip() or tmdb_cooldown_active():
            return
        if artwork_repair_task and not artwork_repair_task.done():
            artwork_repair_pending = True
            return
        artwork_repair_task = asyncio.create_task(repair_missing_posters())

    async def periodic_artwork_repair() -> None:
        while True:
            await asyncio.sleep(30 * 60)
            if settings.tmdb_api_token.strip():
                start_artwork_repair()

    async def periodic_tmdb_enrichment() -> None:
        """Idempotent, resumable background enrichment of physical works.

        A saved 429 cooldown survives container restarts. The worker operates
        on the canonical work, never on a disc/edition, and never re-fetches
        completed credits/trailers during a CLZ or My Movies reimport.
        """
        while True:
            try:
                if settings.tmdb_api_token.strip():
                    saved = await asyncio.to_thread(store.tmdb_retry_state)
                    skips = saved.get("skipped") or {}
                    now_at = datetime.now(UTC)
                    resume_at = saved.get("retry_at")
                    try:
                        blocked_until = datetime.fromisoformat(resume_at) if resume_at else None
                        if blocked_until and blocked_until.tzinfo is None:
                            blocked_until = blocked_until.replace(tzinfo=UTC)
                    except (TypeError, ValueError):
                        blocked_until = None
                    if blocked_until is None or blocked_until <= now_at:
                        pending = await asyncio.to_thread(store.tmdb_enrichment_candidates)
                        eligible = []
                        for work_id in pending:
                            until = skips.get(work_id)
                            try:
                                skip_date = datetime.fromisoformat(until) if until else None
                                if skip_date and skip_date.tzinfo is None:
                                    skip_date = skip_date.replace(tzinfo=UTC)
                            except (TypeError, ValueError):
                                skip_date = None
                            if not skip_date or skip_date <= now_at:
                                eligible.append(work_id)
                        # Drop obsolete cooldowns when a work was successfully
                        # enriched or removed; this also bounds SQLite metadata.
                        skips = {work_id: expires for work_id, expires in skips.items()
                                 if work_id in pending}
                        saved["skipped"] = skips
                        errors = {key: value for key, value in (saved.get("skip_errors") or {}).items()
                                  if key in pending}
                        saved["skip_errors"] = errors
                        tmdb_worker_status["running"] = bool(eligible)
                        limited = False
                        for media_id in eligible[:20]:
                            async with enrichment_lock:
                                detail = await asyncio.to_thread(store.detail, media_id)
                                if not detail or detail.get("enriched_at"):
                                    continue
                                tmdb_worker_status["last_media_id"] = media_id
                                try:
                                    payload = await enrich_tmdb(
                                        detail, settings.tmdb_api_token)
                                    await asyncio.to_thread(
                                        store.save_enrichment, media_id, payload)
                                    tmdb_worker_status["last_completed"] = (
                                        datetime.now(UTC).isoformat())
                                    tmdb_worker_status["last_error"] = None
                                    skips.pop(media_id, None)
                                    errors.pop(media_id, None)
                                except TmdbRateLimited as exc:
                                    saved["retry_at"] = (
                                        datetime.now(UTC) +
                                        timedelta(seconds=exc.retry_after)
                                    ).isoformat()
                                    saved["last_error"] = str(exc)
                                    tmdb_worker_status["last_error"] = str(exc)
                                    limited = True
                                    break
                                except ConnectorError as exc:
                                    # A missing mapping or a temporary API
                                    # outage must not hammer TMDB every minute.
                                    skips[media_id] = (
                                        datetime.now(UTC) + timedelta(hours=24)
                                    ).isoformat()
                                    errors[media_id] = str(exc)
                                    tmdb_worker_status["last_error"] = str(exc)
                            await asyncio.to_thread(store.save_tmdb_retry_state, saved)
                        tmdb_worker_status["running"] = False
                        if not limited:
                            saved["retry_at"] = None
                            saved["last_error"] = None
                        await asyncio.to_thread(store.save_tmdb_retry_state, saved)
                        if len(eligible) > 20 and not limited:
                            await asyncio.sleep(1.0)
                            continue
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOG.exception("Deferred TMDB enrichment pass failed")
                tmdb_worker_status["running"] = False
            try:
                await asyncio.wait_for(tmdb_wakeup.wait(), timeout=60.0)
            except TimeoutError:
                pass
            finally:
                tmdb_wakeup.clear()

    def tmdb_blocked_until() -> datetime | None:
        retry_at = store.tmdb_retry_state().get("retry_at")
        try:
            blocked = datetime.fromisoformat(retry_at) if retry_at else None
        except (TypeError, ValueError):
            return None
        if blocked and blocked.tzinfo is None:
            blocked = blocked.replace(tzinfo=UTC)
        return blocked if blocked and blocked > datetime.now(UTC) else None

    async def periodic_tmdb_rating_refresh():
        """Resumable bulk refresh of public TMDB ratings, 20 works per checkpoint.

        The persisted queue survives restarts; a stop request is honoured
        between two works. TMDB 429 cooldowns are shared with enrichment.
        """
        while True:
            pause = 60.0
            try:
                job = await asyncio.to_thread(store.tmdb_rating_job)
                token = settings.tmdb_api_token.strip()
                if job.get("status") == "running" and token:
                    blocked = await asyncio.to_thread(tmdb_blocked_until)
                    queue = list(job.get("queue") or [])
                    if blocked:
                        pause = min(60.0, max(1.0, (blocked - datetime.now(UTC)).total_seconds()))
                    elif not queue:
                        job.update(status="completed", finished_at=datetime.now(UTC).isoformat(timespec="seconds"))
                        await asyncio.to_thread(store.save_tmdb_rating_job, job)
                    else:
                        done: list[str] = []
                        counts = {"updated": 0, "unchanged": 0, "failed": 0}
                        failure: str | None = None
                        try:
                            async with tmdb_connection(token) as get:
                                for media_id in queue[:20]:
                                    current = await asyncio.to_thread(store.tmdb_rating_job)
                                    if current.get("status") != "running" or current.get("started_at") != job.get("started_at"):
                                        break
                                    detail = await asyncio.to_thread(store.detail, media_id)
                                    found = None
                                    if detail:
                                        async with enrichment_lock:
                                            found = await tmdb_metrics_lookup(get, detail)
                                    if found and found[1] is not None:
                                        outcome = await asyncio.to_thread(
                                            store.save_tmdb_rating, media_id, found[1], found[2])
                                        counts["updated" if outcome == "accepted" else "unchanged"] += 1
                                    else:
                                        counts["failed"] += 1
                                    done.append(media_id)
                        except TmdbRateLimited as exc:
                            state = await asyncio.to_thread(store.tmdb_retry_state)
                            state["retry_at"] = (datetime.now(UTC) + timedelta(seconds=exc.retry_after)).isoformat()
                            state["last_error"] = str(exc)
                            await asyncio.to_thread(store.save_tmdb_retry_state, state)
                        except ConnectorError as exc:
                            # Network or TMDB outage: keep the queue and retry later.
                            failure = str(exc)
                        # Merge progress into the latest persisted job so a stop
                        # request made during this batch is never overwritten.
                        latest = await asyncio.to_thread(store.tmdb_rating_job)
                        if latest.get("started_at") == job.get("started_at"):
                            finished = set(done)
                            latest["queue"] = [m for m in latest.get("queue") or [] if m not in finished]
                            latest["processed"] = latest.get("processed", 0) + len(done)
                            for key, value in counts.items():
                                latest[key] = latest.get(key, 0) + value
                            if failure:
                                latest["last_error"] = failure
                            elif done:
                                latest.pop("last_error", None)
                            await asyncio.to_thread(store.save_tmdb_rating_job, latest)
                        if done and not failure:
                            pause = 0.0
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOG.exception("TMDB rating refresh pass failed")
            if pause <= 0:
                continue
            try:
                await asyncio.wait_for(rating_wakeup.wait(), timeout=pause)
            except TimeoutError:
                pass
            finally:
                rating_wakeup.clear()

    def on_catalog_changed() -> None:
        start_ai_index()
        start_artwork_repair()
        tmdb_wakeup.set()

    sync.on_catalog_changed = on_catalog_changed

    def tmdb_key_fingerprint() -> str | None:
        token = settings.tmdb_api_token.strip().removeprefix("Bearer ").strip()
        return hashlib.sha256(token.encode("utf-8")).hexdigest() if token else None

    def require_secure_tmdb_device(request: Request, principal: Principal) -> None:
        # The bundled TLS relay forwards from a dedicated loopback address.
        # Never trust a caller-supplied Forwarded/X-Forwarded-Proto header.
        relay = (os.getenv("HMC_TLS_RELAY_ACTIVE") == "1"
                 and request.client is not None and request.client.host == "127.0.0.2")
        if request.url.scheme != "https" and not relay:
            raise HTTPException(403, "TMDB credential synchronization requires HTTPS.")
        if principal.role != "admin" or principal.via != "bearer":
            raise HTTPException(403, "TMDB credentials require an administrator bearer token.")

    def private_credential_response(response: Response) -> None:
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"

    def current_tmdb_device_token() -> str:
        return settings.tmdb_api_token.strip().removeprefix("Bearer ").strip()

    def tmdb_device_state() -> dict:
        token = current_tmdb_device_token()
        return {"token": token or None, "revision": secret_revision(token),
                "managed": tmdb_environment_managed}

    @app.get(API + "/catalogue/tmdb/device-credentials", include_in_schema=False)
    def read_tmdb_device_credential(
        request: Request, response: Response, principal: Principal = Depends(authenticated)
    ):
        require_secure_tmdb_device(request, principal)
        private_credential_response(response)
        return tmdb_device_state()

    @app.put(API + "/catalogue/tmdb/device-credentials", include_in_schema=False)
    async def provision_tmdb_device_credential(
        request: Request, response: Response, principal: Principal = Depends(authenticated)
    ):
        require_secure_tmdb_device(request, principal)
        private_credential_response(response)
        try:
            raw = await request.json()
            expected = expected_revision(raw)
        except (ValueError, UnicodeError):
            raise HTTPException(422, "Invalid TMDB credential request.") from None
        token = raw.get("token") if isinstance(raw, dict) else None
        if not isinstance(token, str):
            raise HTTPException(422, "Invalid TMDB credential.")
        token = token.strip().removeprefix("Bearer ").strip()
        # Without a revision (older clients), an upload only fills a missing
        # credential. With one, the device replaces or removes the server key
        # unless another device changed it since (compare-and-swap).
        if expected is not None and tmdb_environment_managed:
            raise HTTPException(409, "The TMDB key is managed by the server environment.")
        if expected is None and not token:
            raise HTTPException(422, "Invalid TMDB credential.")
        if token and (len(token) > 4096 or any(not 33 <= ord(ch) <= 126 for ch in token)):
            raise HTTPException(422, "Invalid TMDB credential.")
        async with tmdb_credential_lock:
            current = current_tmdb_device_token()
            if expected is None and current:
                return {"configured": True, "imported": False,
                        "revision": secret_revision(current)}
            if expected is not None and expected != secret_revision(current):
                raise HTTPException(409, "The TMDB key changed on the server; synchronize again.")
            if token == current:
                return {"configured": bool(token), "imported": False,
                        "revision": secret_revision(token)}
            if token:
                try:
                    await probe_tmdb(token)
                except (ConnectorError, ValueError, httpx.HTTPError):
                    raise HTTPException(422, "Unable to validate the TMDB credential.") from None
            write_private_secret(tmdb_secret_path, token)
            settings.tmdb_api_token = token
            if token:
                start_artwork_repair()
                tmdb_wakeup.set()
            return {"configured": bool(token), "imported": True,
                    "revision": secret_revision(token)}

    @app.get(API + "/streaming/availability/device-credentials", include_in_schema=False)
    def read_streaming_availability_device_credential(
        request: Request, response: Response, principal: Principal = Depends(authenticated)
    ):
        # Same TLS + administrator bearer policy as the TMDB device key.
        require_secure_tmdb_device(request, principal)
        private_credential_response(response)
        key = read_private_secret(streaming_availability_secret_path)
        return {"api_key": key or None, "revision": secret_revision(key)}

    @app.put(API + "/streaming/availability/device-credentials", include_in_schema=False)
    async def replace_streaming_availability_device_credential(
        request: Request, response: Response, principal: Principal = Depends(authenticated)
    ):
        """Store the Streaming Availability key used by iOS News > Streaming.

        The server never calls the provider itself: the device validates the
        key before saving it, and the server only shares it between devices.
        """
        require_secure_tmdb_device(request, principal)
        private_credential_response(response)
        try:
            raw = await request.json()
            expected = expected_revision(raw)
        except (ValueError, UnicodeError):
            raise HTTPException(422, "Invalid Streaming API key request.") from None
        key = raw.get("api_key") if isinstance(raw, dict) else None
        if expected is None or not isinstance(key, str):
            raise HTTPException(422, "Invalid Streaming API key request.")
        key = key.strip()
        if len(key) > 512 or any(not 33 <= ord(ch) <= 126 for ch in key):
            raise HTTPException(422, "Invalid Streaming API key.")
        async with streaming_availability_lock:
            current = read_private_secret(streaming_availability_secret_path)
            if expected != secret_revision(current):
                raise HTTPException(
                    409, "The Streaming API key changed on the server; synchronize again.")
            if key != current:
                write_private_secret(streaming_availability_secret_path, key)
            return {"api_key": key or None, "revision": secret_revision(key)}

    @app.get(
        API + "/catalogue/enrichment/coordination",
        tags=["Enrichment"],
        dependencies=[Depends(authenticated)],
    )
    def enrichment_coordination():
        """Only clients using this same TMDB credential share its cooldown."""
        state = store.tmdb_retry_state()
        return {
            "key_fingerprint": tmdb_key_fingerprint(),
            "retry_at": state.get("retry_at"),
            "last_error": state.get("last_error"),
        }

    @app.post(
        API + "/catalogue/enrichment/coordination",
        tags=["Enrichment"],
        dependencies=[Depends(writable)],
    )
    async def report_device_tmdb_rate_limit(request: Request):
        """Merge a device's 429 Retry-After monotonically for the same key.

        Clients with different credentials must not throttle one another.
        A stale device notification can never shorten the server deadline.
        """
        data = await request.json()
        if not isinstance(data, dict):
            raise HTTPException(422, "Invalid TMDB coordination body.")
        fingerprint = data.get("key_fingerprint")
        expected = tmdb_key_fingerprint()
        if not expected or not isinstance(fingerprint, str) or not secure_equal(
            fingerprint, expected
        ):
            return {"shared": False, "retry_at": None}
        requested = data.get("retry_at")
        if not isinstance(requested, str):
            raise HTTPException(422, "Invalid retry_at.")
        try:
            deadline = datetime.fromisoformat(requested.replace("Z", "+00:00"))
            if deadline.tzinfo is None:
                raise ValueError("timezone required")
        except ValueError as exc:
            raise HTTPException(422, "Invalid retry_at timestamp.") from exc
        now_at = datetime.now(UTC)
        if deadline <= now_at:
            return {"shared": True, "retry_at": store.tmdb_retry_state().get("retry_at")}
        # Do not let a faulty client impose an unbounded pause.
        if deadline > now_at + timedelta(hours=24):
            raise HTTPException(422, "Retry deadline exceeds 24 hours.")
        async with enrichment_lock:
            state = await asyncio.to_thread(store.tmdb_retry_state)
            current = state.get("retry_at")
            if current:
                try:
                    deadline = max(deadline, datetime.fromisoformat(current))
                except (ValueError, TypeError):
                    pass
            state["retry_at"] = deadline.isoformat()
            state["last_error"] = "TMDB HTTP 429 received by paired iOS device."
            await asyncio.to_thread(store.save_tmdb_retry_state, state)
            return {"shared": True, "retry_at": state["retry_at"]}

    @app.post(
        API + "/catalogue/enrichment/device",
        tags=["Enrichment"],
        dependencies=[Depends(writable)],
    )
    async def publish_device_tmdb_enrichment(request: Request, diagnostics: bool = False):
        """Accept pending iOS metadata without importing physical editions.

        Only canonical works with matching provider identities can be changed.
        The server merges rather than replacing previously enriched metadata.
        """
        body = await request.body()
        if len(body) > 32 * 1024 * 1024:
            raise HTTPException(413, "TMDB enrichment batch exceeds 32 MiB.")
        data = await request.json()
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise HTTPException(422, "Expected an items array.")
        try:
            outcome = await asyncio.to_thread(store.merge_device_tmdb_enrichment, items, diagnostics=diagnostics)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if outcome["accepted"]:
            start_ai_index()
        return outcome

    @app.get(
        API + "/catalogue/enrichment/pending",
        tags=["Enrichment"],
        dependencies=[Depends(authenticated)],
    )
    async def pending_tmdb_enrichment():
        saved = await asyncio.to_thread(store.tmdb_retry_state)
        pending = await asyncio.to_thread(store.tmdb_enrichment_candidates)
        items = []
        for media_id in pending:
            detail = await asyncio.to_thread(store.detail, media_id)
            if not detail:
                continue
            items.append({
                "id": media_id, "title": detail["title"],
                "poster": detail.get("artwork", {}).get("poster"),
                "reason": (saved.get("skip_errors") or {}).get(media_id),
                "retry_at": (saved.get("skipped") or {}).get(media_id) or saved.get("retry_at"),
            })
        return {"items": items, "retry_at": saved.get("retry_at")}

    @app.post(
        API + "/catalogue/enrichment/pending/retry",
        tags=["Enrichment"],
        dependencies=[Depends(writable)],
    )
    async def retry_pending_tmdb_enrichment(media_id: str | None = None):
        # Retry per-work cooldowns but never override a provider HTTP 429.
        async with enrichment_lock:
            saved = await asyncio.to_thread(store.tmdb_retry_state)
            skips = saved.get("skipped") or {}
            errors = saved.get("skip_errors") or {}
            if media_id is None:
                skips.clear()
                errors.clear()
            else:
                skips.pop(media_id, None)
                errors.pop(media_id, None)
            saved["skipped"] = skips
            saved["skip_errors"] = errors
            await asyncio.to_thread(store.save_tmdb_retry_state, saved)
        tmdb_wakeup.set()
        return {"queued": True}

    def rating_job_summary(job: dict) -> dict:
        state = store.tmdb_retry_state()
        return {
            "status": job.get("status", "idle"),
            "total": job.get("total", 0),
            "processed": job.get("processed", 0),
            "updated": job.get("updated", 0),
            "unchanged": job.get("unchanged", 0),
            "failed": job.get("failed", 0),
            "remaining": len(job.get("queue") or []),
            "started_at": job.get("started_at"),
            "finished_at": job.get("finished_at"),
            "last_error": job.get("last_error"),
            "retry_at": state.get("retry_at") if tmdb_blocked_until() else None,
            "tmdb_configured": bool(settings.tmdb_api_token.strip()),
        }

    @app.get(
        API + "/catalogue/ratings/refresh",
        tags=["Enrichment"],
        dependencies=[Depends(authenticated)],
    )
    async def tmdb_rating_refresh_status():
        job = await asyncio.to_thread(store.tmdb_rating_job)
        return await asyncio.to_thread(rating_job_summary, job)

    @app.post(
        API + "/catalogue/ratings/refresh",
        tags=["Enrichment"],
        dependencies=[Depends(writable)],
    )
    async def start_tmdb_rating_refresh(resume: bool = True):
        """Start (or resume a stopped) refresh of every public TMDB rating."""
        if not settings.tmdb_api_token.strip():
            raise HTTPException(409, "Configure a TMDB API token on the server first.")
        job = await asyncio.to_thread(store.tmdb_rating_job)
        if job.get("status") == "running":
            return await asyncio.to_thread(rating_job_summary, job)
        if not (resume and job.get("status") == "stopped" and job.get("queue")):
            queue = await asyncio.to_thread(store.tmdb_rating_candidates)
            job = {"total": len(queue), "queue": queue, "processed": 0, "updated": 0,
                   "unchanged": 0, "failed": 0,
                   "started_at": datetime.now(UTC).isoformat(timespec="seconds")}
        job["status"] = "running"
        job.pop("finished_at", None)
        await asyncio.to_thread(store.save_tmdb_rating_job, job)
        rating_wakeup.set()
        return await asyncio.to_thread(rating_job_summary, job)

    @app.delete(
        API + "/catalogue/ratings/refresh",
        tags=["Enrichment"],
        dependencies=[Depends(writable)],
    )
    async def stop_tmdb_rating_refresh():
        job = await asyncio.to_thread(store.tmdb_rating_job)
        if job.get("status") == "running":
            job["status"] = "stopped"
            await asyncio.to_thread(store.save_tmdb_rating_job, job)
        return await asyncio.to_thread(rating_job_summary, job)

    @app.post(
        API + "/catalogue/ratings/device",
        tags=["Enrichment"],
        dependencies=[Depends(writable)],
    )
    async def publish_device_tmdb_ratings(request: Request):
        """Local-first publication of ratings refreshed on an iOS device."""
        data = await request.json()
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise HTTPException(422, "Expected an items array.")
        try:
            return await asyncio.to_thread(store.merge_device_tmdb_ratings, items)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get(
        API + "/catalogue/ratings/changes",
        tags=["Enrichment"],
        dependencies=[Depends(authenticated)],
    )
    def tmdb_rating_changes(after: int = Query(0, ge=0)):
        """Incremental public-rating changes for iOS local-first replicas."""
        return store.rating_changes(after)

    @app.get(
        API + "/catalogue/enrichment/revisions",
        tags=["Enrichment"],
        dependencies=[Depends(authenticated)],
    )
    def catalogue_enrichment_revisions():
        """Small metadata-only change index for iOS local-first replication."""
        return {"items": store.tmdb_enrichment_revisions()}

    @app.get(
        API + "/catalogue/artwork/changes",
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    def catalogue_artwork_changes(after: int = Query(0, ge=0)):
        """Authenticated incremental invalidations for web/mobile caches."""
        return store.artwork_changes(after)

    @app.post(
        API + "/catalogue/artwork/repair",
        tags=["Enrichment"],
        dependencies=[Depends(writable)],
    )
    async def start_missing_poster_repair():
        if not settings.tmdb_api_token.strip():
            raise HTTPException(503, "TMDB is not configured.")
        start_artwork_repair()
        return {"status": "scheduled", **artwork_repair_status}

    @app.get(
        API + "/catalogue/artwork/repair",
        tags=["Enrichment"],
        dependencies=[Depends(writable)],
    )
    def missing_poster_repair_status():
        return {
            **artwork_repair_status,
            "tmdb_configured": bool(settings.tmdb_api_token.strip()),
            "pending": len(store.missing_poster_ids(limit=100000)),
            "retry_interval_minutes": 30,
        }

    @app.get(API + "/ai/device-credentials", include_in_schema=False)
    def read_ai_device_credential(
        request: Request, response: Response, principal: Principal = Depends(authenticated),
    ):
        # Reuse the strict TLS + administrator bearer + pin-compatible relay
        # policy already established for exchanging the TMDB device key.
        require_secure_tmdb_device(request, principal)
        private_credential_response(response)
        return ai_config.device_credential()

    @app.put(API + "/ai/device-credentials", include_in_schema=False)
    async def provision_ai_device_credential(
        request: Request, response: Response, principal: Principal = Depends(authenticated),
    ):
        require_secure_tmdb_device(request, principal)
        private_credential_response(response)
        try:
            raw = await request.json()
        except (ValueError, UnicodeError):
            raise HTTPException(422, "Invalid AI credential request.") from None
        if not isinstance(raw, dict) or not all(
            isinstance(raw.get(field), str) for field in ("provider", "model", "api_key")
        ):
            raise HTTPException(422, "Invalid AI credential request.")
        if raw.get("mode") == "replace":
            revision = raw.get("expected_revision")
            if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
                raise HTTPException(422, "Missing AI configuration revision.")
            try:
                updated = ai_config.replace_device_credential(
                    raw["provider"], raw["model"], raw["api_key"], revision,
                )
            except ValueError:
                raise HTTPException(422, "Invalid AI credential request.") from None
            except RuntimeError:
                raise HTTPException(409, "AI configuration changed; refresh before saving.") from None
            return updated
        if raw.get("mode") not in (None, "fill"):
            raise HTTPException(422, "Invalid AI synchronization mode.")
        try:
            imported = ai_config.provision_device_credential(
                raw["provider"], raw["model"], raw["api_key"],
            )
        except ValueError:
            raise HTTPException(422, "Invalid AI credential request.") from None
        return {"configured": True, "imported": imported}

    @app.get(API + "/ai/status", tags=["AI"], dependencies=[Depends(authenticated)])
    def ai_status():
        return {**ai_config.status(), "index": ai_index_status()}

    @app.get(API + "/ai/settings", tags=["AI"], dependencies=[Depends(writable)])
    def ai_settings():
        return {
            **ai_config.status(),
            "index": ai_index_status(),
            "usage": ai_usage.status(ai_config.status()["monthly_budget_usd"]),
        }

    @app.put(API + "/ai/settings", tags=["AI"], dependencies=[Depends(writable)])
    async def update_ai_settings(value: AISettingsInput):
        previous = ai_config.status()["provider"]
        try:
            status = ai_config.update(value)
            if previous == "openai" and status["provider"] != "openai":
                if ai_index_task and not ai_index_task.done():
                    ai_index_task.cancel()
            elif status["provider"] == "openai" and status["configured"]:
                start_ai_index()
            return {
                **status,
                "index": ai_index_status(),
                "usage": ai_usage.status(status["monthly_budget_usd"]),
            }
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get(API + "/ai/usage", tags=["AI"], dependencies=[Depends(writable)])
    def ai_usage_report():
        return ai_usage.status(ai_config.status()["monthly_budget_usd"])

    def ai_probe_failure(exc: Exception) -> str:
        """Do not echo third-party error bodies or secrets to API clients."""
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            if status == 401:
                return "invalid_key"
            if status == 403:
                return "access_denied"
            if status == 404:
                return "model_unavailable"
            if status == 429:
                return "quota_or_rate_limit"
            if status == 400:
                return "model_or_request_incompatible"
            if status >= 500:
                return "provider_unavailable"
            return "provider_error"
        if isinstance(exc, httpx.TimeoutException):
            return "timeout"
        if isinstance(exc, httpx.RequestError):
            return "network_error"
        return "invalid_response"

    @app.post(API + "/ai/connection/test", tags=["AI"], dependencies=[Depends(writable)])
    async def test_ai_connection():
        """Test the active provider and, for OpenAI only, its vector embeddings."""
        credentials = ai_config.credentials()
        if not credentials:
            raise HTTPException(503, "Configure and save the provider API key first.")
        model, key = credentials
        provider = ai_config.status()["provider"]
        results = {}
        async with ai_limit:
            try:
                with usage_session(
                    ai_usage, ai_config.status()["monthly_budget_usd"], "connection_test"
                ):
                    provider_kwargs = {"provider": provider} if provider != "openai" else {}
                    await interpret_prompt(
                        "Trouve les films après 2015.", model, key,
                        {"genres": [], "formats": []}, **provider_kwargs
                    )
                results["language"] = {"ok": True, "model": model}
            except (AIBudgetExceeded, AIPriceUnavailable):
                raise HTTPException(429, "AI budget limit reached or model pricing unknown.") from None
            except (httpx.HTTPError, ValueError) as exc:
                _LOG.warning("AI language model connection test failed: %s", type(exc).__name__)
                results["language"] = {
                    "ok": False, "model": model, "reason": ai_probe_failure(exc)
                }
            if provider == "openai":
                embedding_model = ai_config.status()["embedding_model"]
                try:
                    with usage_session(
                        ai_usage, ai_config.status()["monthly_budget_usd"], "connection_test"
                    ):
                        vectors = await embed(["Test de recherche sémantique."], embedding_model, key)
                    if not vectors or not vectors[0]:
                        raise ValueError("Empty embedding vector")
                    results["embedding"] = {"ok": True, "model": embedding_model}
                except (AIBudgetExceeded, AIPriceUnavailable):
                    raise HTTPException(
                        429, "AI budget limit reached or model pricing unknown."
                    ) from None
                except (httpx.HTTPError, ValueError) as exc:
                    _LOG.warning("OpenAI embedding connection test failed: %s", type(exc).__name__)
                    results["embedding"] = {
                        "ok": False, "model": embedding_model, "reason": ai_probe_failure(exc)
                    }
        return {"ok": all(item["ok"] for item in results.values()), **results}

    @app.post(API + "/ai/index/refresh", tags=["AI"], dependencies=[Depends(writable)])
    async def refresh_ai_index():
        if ai_config.status()["provider"] != "openai":
            return {"status": "not_required", "index": None}
        if not ai_config.credentials():
            raise HTTPException(503, "AI is not configured.")
        start_ai_index()
        return {"status": "started", "index": await asyncio.to_thread(ai_index_status)}

    @app.post(API + "/ai/search", tags=["AI"], dependencies=[Depends(authenticated)])
    async def search_with_ai(value: AISearchInput, request: Request):
        credentials = ai_config.credentials()
        if not credentials:
            raise HTTPException(503, "AI search is not configured. Use standard search.")
        provider = ai_config.status()["provider"]

        async def retrieve(plan, *, prompt="", exclude_ids=None):
            if provider == "openai":
                return await hybrid_page(
                    store, plan, ai_index, ai_config.status()["embedding_model"],
                    credentials[1], prompt=prompt,
                    language_model=credentials[0] if prompt else "",
                    exclude_ids=exclude_ids,
                )
            return await single_model_page(
                store, plan, prompt=prompt or plan.semantic_query,
                model=credentials[0], key=credentials[1],
                provider=provider, exclude_ids=exclude_ids,
            )

        client_ip = request.client.host if request.client else "unknown"
        async with ai_rate_lock:
            attempts = ai_attempts[client_ip]
            current = time.monotonic()
            while attempts and attempts[0] < current - 60:
                attempts.popleft()
            if len(attempts) >= 10:
                raise HTTPException(429, "AI search limit reached. Try again in one minute.")
            attempts.append(current)
        if ai_limit.locked():
            raise HTTPException(429, "Too many AI searches in progress.")
        async with ai_limit:
            try:
                with usage_session(ai_usage, ai_config.status()["monthly_budget_usd"], "search"):
                    facets = await asyncio.to_thread(store.facets)
                    if value.previous_plan is not None and value.previous_ids:
                        # Source metadata from the server, never trust client-supplied titles.
                        previous_ids = list(dict.fromkeys(value.previous_ids))
                        documents = await asyncio.to_thread(store.ai_documents)
                        by_id = {doc["id"]: doc for doc in documents}
                        candidates = [
                            {
                                "id": media_id,
                                "title": by_id[media_id].get("title", ""),
                                "year": by_id[media_id].get("year"),
                                "watch_status": by_id[media_id].get("watch_status"),
                                "kind": by_id[media_id].get("kind"),
                                "plot": (by_id[media_id].get("plot") or "")[:350],
                            }
                            for media_id in previous_ids
                            if media_id in by_id
                        ]
                        if candidates:
                            refinement = await interpret_result_refinement(
                                value.prompt, credentials[0], credentials[1], candidates,
                                **({"provider": provider} if provider != "openai" else {}),
                            )
                            if refinement["operation"] == "expand":
                                # Reuse the original criteria, not the phrase "add more"
                                # as a new semantic or lexical query.
                                more = await retrieve(
                                    value.previous_plan, exclude_ids=set(previous_ids)
                                )
                                existing = await asyncio.to_thread(
                                    store.media, ids=previous_ids, limit=60
                                )
                                positions = {media_id: i for i, media_id in enumerate(previous_ids)}
                                existing["items"].sort(
                                    key=lambda item: positions.get(item["id"], len(positions))
                                )
                                merged = existing["items"] + more["items"]
                                merged = merged[:60]
                                return {
                                    "items": merged,
                                    "total": len(merged),
                                    "has_more": more["has_more"]
                                    or len(existing["items"] + more["items"]) > 60,
                                    "plan": value.previous_plan.model_dump(),
                                    "mode": "expand",
                                    "episode_matches": more.get("episode_matches", {}),
                                    "relevance_reasons": more.get("relevance_reasons", {}),
                                    "assistant_message": (
                                        f"{len(merged) - len(existing['items'])} "
                                        "additional titles found."
                                    ),
                                    "note": more.get("note"),
                                    "index": await asyncio.to_thread(ai_index_status),
                                }
                            if refinement["operation"] == "filter":
                                retained_ids = refinement["keep_ids"]
                                if retained_ids:
                                    page = await asyncio.to_thread(
                                        store.media, ids=retained_ids, limit=60
                                    )
                                    order = {media_id: i for i, media_id in enumerate(retained_ids)}
                                    page["items"].sort(
                                        key=lambda item: order.get(item["id"], len(order))
                                    )
                                else:
                                    page = {
                                        "items": [],
                                        "total": 0,
                                        "limit": 60,
                                        "offset": 0,
                                        "has_more": False,
                                    }
                                page["total"] = len(page["items"])
                                page["has_more"] = False
                                return {
                                    **page,
                                    "plan": value.previous_plan.model_dump(),
                                    "mode": "refine",
                                    "episode_matches": {},
                                    "relevance_reasons": {},
                                    "assistant_message": refinement["assistant_message"],
                                    "note": None,
                                    "index": await asyncio.to_thread(ai_index_status),
                                }
                    if value.previous_plan is None:
                        plan = await interpret_prompt(
                            value.prompt, *credentials, facets,
                            **({"provider": provider} if provider != "openai" else {}),
                        )
                    else:
                        plan = await interpret_prompt(
                            value.prompt, *credentials, facets, value.previous_plan,
                            **({"provider": provider} if provider != "openai" else {}),
                        )
                    output = await retrieve(plan, prompt=value.prompt)
            except AIBudgetExceeded as exc:
                raise HTTPException(429, str(exc)) from None
            except AIPriceUnavailable as exc:
                raise HTTPException(422, str(exc)) from None
            except (httpx.HTTPError, ValueError) as exc:
                _LOG.warning("AI search failed: %s", type(exc).__name__)
                raise HTTPException(502, "AI provider unavailable or invalid model.") from None
        if provider == "openai":
            if plan.semantic_query and not output["index"]["complete"]:
                start_ai_index()
            output["index"] = await asyncio.to_thread(ai_index_status)
        else:
            output.pop("index", None)
        return output


    @app.post(API + "/ai/streaming/search", tags=["AI"], dependencies=[Depends(authenticated)])
    async def search_streaming_with_ai(value: StreamingAIInput, request: Request):
        """Personalized streaming results, without changing the local AI search contract."""
        credentials = ai_config.credentials()
        if not credentials:
            raise HTTPException(503, "Configure the AI provider for streaming recommendations.")
        if not settings.tmdb_api_token.strip():
            raise HTTPException(503, "Configure TMDB for streaming recommendations.")
        provider = ai_config.status()["provider"]
        client_ip = request.client.host if request.client else "unknown"
        async with ai_rate_lock:
            attempts = ai_attempts[client_ip]
            current = time.monotonic()
            while attempts and attempts[0] < current - 60:
                attempts.popleft()
            if len(attempts) >= 10:
                raise HTTPException(429, "AI search limit reached. Try again in one minute.")
            attempts.append(current)
        if ai_limit.locked():
            raise HTTPException(429, "Too many AI searches in progress.")
        async with ai_limit:
            try:
                with usage_session(ai_usage, ai_config.status()["monthly_budget_usd"], "search"):
                    facets = await asyncio.to_thread(store.facets)
                    prompt = value.prompt
                    if value.previous_prompt:
                        prompt = (
                            "Previous search: " + value.previous_prompt + "\n"
                            "Refine using: " + value.prompt
                        )[:1000]
                    plan = await interpret_prompt(
                        prompt, *credentials, facets,
                        **({"provider": provider} if provider != "openai" else {}),
                    )
                    return await recommend_streaming(
                        store, settings.tmdb_api_token.strip(), value, plan,
                        model=credentials[0], api_key=credentials[1], provider=provider,
                    )
            except AIBudgetExceeded as exc:
                raise HTTPException(429, str(exc)) from None
            except AIPriceUnavailable as exc:
                raise HTTPException(422, str(exc)) from None
            except (httpx.HTTPError, ValueError) as exc:
                _LOG.warning("Streaming AI search failed: %s", type(exc).__name__)
                raise HTTPException(502, "AI provider unavailable or invalid model.") from None

    @app.get(
        API + "/internal/search",
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    async def search_internal_media(
        q: str = Query("", max_length=120),
    ):
        if not settings.tmdb_api_token.strip():
            raise HTTPException(503, "Configure TMDB_API_TOKEN for progressive metadata search.")
        try:
            return {"items": await find_tmdb(q, settings.tmdb_api_token)}
        except ConnectorError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.get(
        API + "/internal/barcode/{barcode}",
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    async def search_internal_barcode(barcode: str):
        from .internal_catalog import valid_barcode

        if not valid_barcode(barcode):
            raise HTTPException(422, "Invalid EAN/UPC/GTIN barcode or check digit.")
        local = await asyncio.to_thread(store.find_barcode, barcode)
        if local:
            return local
        try:
            return await lookup_disc_barcode(barcode)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ConnectorError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.get(
        API + "/internal/tv/{tmdb_id}/season-profile",
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    async def internal_tmdb_season_profile(tmdb_id: str):
        if not settings.tmdb_api_token.strip():
            raise HTTPException(503, "TMDB is not configured.")
        try:
            return await tmdb_series_season_profile(tmdb_id, settings.tmdb_api_token)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ConnectorError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.get(
        API + "/internal/tv/{tmdb_id}/seasons/{season}",
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    async def internal_tmdb_season(tmdb_id: str, season: int):
        if not settings.tmdb_api_token.strip():
            raise HTTPException(503, "TMDB is not configured.")
        try:
            return await tmdb_physical_season(tmdb_id, season, settings.tmdb_api_token)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ConnectorError as exc:
            raise HTTPException(502, str(exc)) from exc

    async def store_internal_poster(item_id: str, encoded: str) -> str:
        """Store a bounded, verified JPEG under a content-versioned reference."""
        try:
            data = base64.b64decode(encoded, validate=True)
            if not data or len(data) > 1024 * 1024:
                raise ValueError("Poster exceeds 1 MiB.")
            with Image.open(BytesIO(data)) as image:
                if image.format != "JPEG" or max(image.size) > 4096:
                    raise ValueError("Unsupported JPEG dimensions.")
                image.verify()
        except (binascii.Error, UnidentifiedImageError, OSError, ValueError,
                Image.DecompressionBombError) as exc:
            raise HTTPException(422, "Invalid JPEG poster.") from exc
        key = item_id.lower() + ":" + hashlib.sha256(data).hexdigest()
        return await asyncio.to_thread(app.state.artwork.save_uploaded_poster, key, data)

    @app.post(
        API + "/internal/items",
        tags=["Catalogue"],
        dependencies=[Depends(writable)],
        status_code=201,
    )
    async def create_internal_media(data: InternalMediaInput):
        edition = data.model_dump(exclude={"poster_jpeg"})
        if data.poster_jpeg:
            edition["_poster_reference"] = await store_internal_poster(data.id, data.poster_jpeg)
        if data.kind == "tvshow":
            season = data.physical_season
            if season is None:
                season, _ = physical_season_in_title(data.physical_title or data.title)
            if season is None:
                season, _ = physical_season_in_title(data.title)
            if (season is None and data.tmdb_id and settings.tmdb_api_token.strip()
                    and not is_multi_season_boxset(data.physical_title or data.title)):
                # A barcode does not imply Season 1. Assign it only if the
                # provider confirms that this TV series has exactly one season.
                try:
                    profile = await tmdb_series_season_profile(
                        data.tmdb_id, settings.tmdb_api_token)
                    if profile["single_season"]:
                        season = 1
                        edition["physical_episode_count"] = (
                            edition.get("physical_episode_count") or
                            profile.get("episode_count")
                        )
                        edition["season_poster_path"] = (
                            edition.get("season_poster_path") or
                            profile.get("poster_path")
                        )
                except (ValueError, ConnectorError):
                    pass
            if season is not None:
                edition["physical_season"] = season
                edition["physical_title"] = data.physical_title or data.title
                if data.tmdb_id and settings.tmdb_api_token.strip() and (
                    not data.season_poster_path or data.physical_episode_count is None
                ):
                    try:
                        details = await tmdb_physical_season(
                            data.tmdb_id, season, settings.tmdb_api_token
                        )
                        edition["season_poster_path"] = (
                            edition.get("season_poster_path") or details.get("poster_path")
                        )
                        if edition.get("physical_episode_count") is None:
                            edition["physical_episode_count"] = details.get("episode_count")
                    except (ConnectorError, ValueError):
                        # The physical edition must remain addable when TMDB is down.
                        pass
        try:
            saved = await asyncio.to_thread(store.save_internal_media, edition)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        # Index and metadata workers operate on the canonical work; a second
        # scanned physical edition reuses the same cached TMDB metadata.
        start_ai_index()
        tmdb_wakeup.set()
        return saved

    @app.patch(
        API + "/media/{media_id}/metadata",
        response_model=MediaDetail,
        tags=["Catalogue"],
        dependencies=[Depends(writable)],
    )
    async def update_media_metadata(media_id: str, data: MediaMetadataInput):
        changes = data.model_dump(exclude_unset=True, exclude={"poster_jpeg"})
        if data.remove_poster and data.poster_jpeg:
            raise HTTPException(422, "Choose either a new poster or removal.")
        if data.poster_jpeg:
            changes["poster"] = await store_internal_poster(media_id, data.poster_jpeg)
        try:
            await asyncio.to_thread(store.update_media_metadata, media_id, changes)
        except KeyError as exc:
            raise HTTPException(404, "Unknown media.") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if data.poster_jpeg or data.remove_poster:
            await warm_poster_dependents(media_id)
        start_ai_index()
        return media_detail(media_id)

    @app.patch(
        API + "/media/{media_id}/editions/{edition_id}/hdr",
        response_model=MediaDetail,
        tags=["Catalogue"],
        dependencies=[Depends(writable)],
    )
    async def update_edition_hdr(media_id: str, edition_id: str, data: EditionHDRInput):
        try:
            await asyncio.to_thread(store.set_edition_hdr, media_id, edition_id, data.hdr_formats)
        except KeyError as exc:
            raise HTTPException(404, "Unknown edition.") from exc
        return media_detail(media_id)

    @app.patch(
        API + "/media/{media_id}/editions/{edition_id}/formats",
        response_model=MediaDetail,
        tags=["Catalogue"],
        dependencies=[Depends(writable)],
    )
    async def update_edition_formats(
        media_id: str, edition_id: str, data: EditionTechnicalFormatsInput
    ):
        try:
            await asyncio.to_thread(
                store.set_edition_technical_formats, media_id, edition_id,
                data.model_dump(exclude_unset=True),
            )
        except KeyError as exc:
            raise HTTPException(404, "Unknown edition.") from exc
        return media_detail(media_id)

    @app.patch(
        API + "/media/{media_id}/custom-title",
        response_model=MediaDetail,
        tags=["Catalogue"],
        dependencies=[Depends(writable)],
    )
    async def update_custom_title(media_id: str, data: CustomTitleInput):
        try:
            await asyncio.to_thread(store.set_custom_title, media_id, data.custom_title)
        except KeyError as exc:
            raise HTTPException(404, "Unknown media.") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        start_ai_index()
        return media_detail(media_id)

    @app.patch(
        API + "/internal/items/{item_id}",
        tags=["Catalogue"],
        dependencies=[Depends(writable)],
    )
    async def update_internal_edition(item_id: UUID, data: InternalEditionUpdate):
        try:
            manual = (data.manual_metadata.model_dump(exclude={"poster_jpeg"})
                      if data.manual_metadata else None)
            if data.manual_metadata and data.manual_metadata.poster_jpeg and manual is not None:
                manual["_poster_reference"] = await store_internal_poster(
                    str(item_id), data.manual_metadata.poster_jpeg
                )
            saved = await asyncio.to_thread(
                store.update_internal_edition, str(item_id), data.format, data.barcode, manual,
                data.technical_formats, data.fill_missing_only,
                data.edition_details.model_dump(exclude_none=True) if data.edition_details else None,
                data.replace_scanned_metadata,
            )
        except KeyError as exc:
            raise HTTPException(404, "Internal edition not found.") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        start_ai_index()
        if data.manual_metadata and data.manual_metadata.poster_jpeg:
            await warm_poster_dependents(saved["id"])
        return saved

    @app.delete(
        API + "/internal/items/{item_id}",
        tags=["Catalogue"],
        dependencies=[Depends(writable)],
        status_code=204,
    )
    async def remove_internal_media(item_id: UUID):
        try:
            await asyncio.to_thread(store.delete_internal_media, str(item_id))
        except KeyError as exc:
            raise HTTPException(404, "Internal edition not found.") from exc
        # This must run on the event loop when OpenAI indexing is configured.
        start_ai_index()

    @app.get(
        API + "/media",
        response_model=MediaPage,
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    def list_media(
        q: str = Query("", max_length=300),
        deep_search: bool = False,
        person_tmdb_id: str | None = Query(None, pattern=r"^[0-9]+$", max_length=24),
        person_imdb_id: str | None = Query(None, pattern=r"^nm[0-9]+$", max_length=24),
        person_name: str | None = Query(None, max_length=200),
        kind: Kind | None = None,
        watch_status: list[WatchStatus] | None = Query(None),
        genre: list[str] | None = Query(None),
        format: list[str] | None = Query(None),
        collection: list[str] | None = Query(None, max_length=40),
        collection_id: str | None = Query(None, max_length=120),
        source_type: list[Literal["kodi", "clz", "mymovies", "filmotech", "icollect", "bluraycom", "moviebuddy", "dvdprofiler", "letterboxd", "imdb", "internal"]] | None = Query(None),
        streaming_mode: Literal["all", "selected", "none"] = "all",
        streaming_service: list[Literal["netflix", "disney_plus", "prime_video", "apple_tv_plus", "hbo_max", "paramount_plus", "crunchyroll", "rakuten_viki", "mubi"]] | None = Query(None),
        include_streaming_personal: bool = True,
        source_id: str | None = None,
        parent_id: str | None = None,
        season: int | None = Query(None, ge=0, le=10000),
        year: int | None = Query(None, ge=1800, le=2200),
        recent_days: int | None = Query(None, ge=1, le=3650),
        rating_min: float | None = Query(None, ge=0, le=10),
        rating_max: float | None = Query(None, ge=0, le=10),
        user_rating_min: float | None = Query(None, ge=0, le=10),
        user_rating_max: float | None = Query(None, ge=0, le=10),
        rating_gt: float | None = Query(None, ge=0, le=10),
        rating_lt: float | None = Query(None, ge=0, le=10),
        user_rating_gt: float | None = Query(None, ge=0, le=10),
        user_rating_lt: float | None = Query(None, ge=0, le=10),
        sort: SortField = SortField.DATE_ADDED,
        order: Literal["asc", "desc"] = "desc",
        limit: int = Query(60, ge=1, le=200),
        offset: int = Query(0, ge=0),
        fast_scroll_target: str | None = Query(None, max_length=10),
    ):
        return store.media(
            q=q,
            deep_search=deep_search,
            person_tmdb_id=person_tmdb_id,
            person_imdb_id=person_imdb_id,
            person_name=person_name,
            kind=kind,
            watch_status=watch_status,
            genre=genre,
            format=format,
            collection=collection,
            collection_id=collection_id,
            source_type=source_type,
            streaming_mode=streaming_mode,
            streaming_service=streaming_service,
            include_streaming_personal=include_streaming_personal,
            source_id=source_id,
            parent_id=parent_id,
            season=season,
            year=year,
            recent_days=recent_days,
            rating_min=rating_min,
            rating_max=rating_max,
            user_rating_min=user_rating_min,
            user_rating_max=user_rating_max,
            rating_gt=rating_gt,
            rating_lt=rating_lt,
            user_rating_gt=user_rating_gt,
            user_rating_lt=user_rating_lt,
            sort=sort,
            order=order,
            limit=limit,
            offset=offset,
            fast_scroll_target=fast_scroll_target,
        )

    @app.get(
        API + "/collections",
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    def list_collections():
        return store.collection_index()

    @app.post(
        API + "/collections",
        tags=["Catalogue"],
        dependencies=[Depends(writable)],
        status_code=201,
    )
    def create_manual_collection(data: ManualCollectionInput):
        try:
            return store.save_manual_collection(data.name)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.patch(
        API + "/collections/{collection_id}",
        tags=["Catalogue"],
        dependencies=[Depends(writable)],
    )
    def rename_manual_collection(collection_id: str, data: ManualCollectionInput):
        try:
            return store.save_manual_collection(data.name, collection_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.delete(
        API + "/collections/{collection_id}",
        tags=["Catalogue"],
        dependencies=[Depends(writable)],
        status_code=204,
    )
    def remove_manual_collection(collection_id: str):
        try:
            store.delete_manual_collection(collection_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post(
        API + "/collections/{collection_id}/items",
        tags=["Catalogue"],
        dependencies=[Depends(writable)],
    )
    def add_manual_collection_items(
        collection_id: str, data: ManualCollectionItemsInput, background_tasks: BackgroundTasks
    ):
        try:
            outcome = store.add_manual_collection_items(collection_id, data.media_ids)
            if outcome['added']:
                background_tasks.add_task(collection_thumbnails.warm, collection_id)
            return outcome
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.delete(
        API + "/collections/{collection_id}/items/{media_id}",
        tags=["Catalogue"],
        dependencies=[Depends(writable)],
        status_code=204,
    )
    def remove_manual_collection_item(
        collection_id: str, media_id: str, background_tasks: BackgroundTasks
    ):
        try:
            if not store.remove_manual_collection_item(collection_id, media_id):
                raise HTTPException(404, "Media is not in this collection.")
            background_tasks.add_task(collection_thumbnails.warm, collection_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.put(
        API + "/collections/{collection_id}/order",
        status_code=204,
        tags=["Catalogue"],
        dependencies=[Depends(writable)],
    )
    def order_manual_collection(collection_id: str, data: ListOrderInput):
        try:
            store.reorder_manual_collection(collection_id, data.media_ids, data.revision)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get(
        API + "/collections/{collection_id}/media",
        response_model=MediaPage,
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    def collection_media(
        collection_id: str,
        limit: int = Query(60, ge=1, le=200),
        offset: int = Query(0, ge=0),
        sort: SortField = SortField.TITLE,
        order: Literal["asc", "desc"] = "asc",
    ):
        if collection_id != "uncategorized" and not store.collection_thumbnail_input(collection_id):
            raise HTTPException(404, "Unknown collection.")
        return store.media(collection_id=collection_id, limit=limit, offset=offset, sort=sort, order=order)

    @app.get(
        API + "/collections/{collection_id}/thumbnails/{revision}.png",
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
        responses={200: {"content": {"image/png": {}}}},
    )
    @app.get(
        API + "/collections/{collection_id}/thumbnails/{revision}.jpg",
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
        responses={200: {"content": {"image/png": {}}}},
    )
    async def collection_thumbnail(collection_id: str, revision: int):
        source = await asyncio.to_thread(store.collection_thumbnail_input, collection_id)
        if source is None or revision != source["revision"]:
            raise HTTPException(404, "Unknown collection thumbnail revision.")
        data = await collection_thumbnails.ensure(collection_id, revision)
        if data is None:
            raise HTTPException(404, "Collection changed while loading.")
        return Response(data, media_type="image/png")

    @app.get(
        API + "/media/{media_id}/seasons",
        response_model=list[SeasonSummary],
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    async def media_seasons(media_id: str):
        """Navigate Kodi episodes and physical discs, including old CLZ imports."""
        result = await asyncio.to_thread(store.seasons, media_id)
        if result is None:
            raise HTTPException(404, "Unknown TV show.")
        if (not any(row["owned_physical"] for row in result)
                and settings.tmdb_api_token.strip()
                and await asyncio.to_thread(store.has_legacy_clz_single_season, media_id)):
            detail = await asyncio.to_thread(store.detail, media_id)
            identifiers = (detail or {}).get("identifiers") or {}
            try:
                profile = await tmdb_season_profile_from_identifiers(
                    identifiers.get("tmdb") or [],
                    identifiers.get("imdb") or [],
                    settings.tmdb_api_token,
                )
                if profile and profile["single_season"]:
                    changed = await asyncio.to_thread(
                        store.repair_legacy_clz_single_season,
                        media_id, profile.get("episode_count"),
                    )
                    if changed:
                        result = await asyncio.to_thread(store.seasons, media_id)
            except (ConnectorError, ValueError):
                # A provider outage must not break the regular season listing.
                pass
        return result

    @app.get(
        API + "/media/{media_id}/seasons/{season}/guide",
        response_model=list[SeasonGuideEpisode],
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    async def physical_season_guide(media_id: str, season: int):
        """Read-only TMDB episode metadata for CLZ discs, never playback entries."""
        if not 0 <= season <= 10000:
            raise HTTPException(422, "Invalid season.")
        seasons = await asyncio.to_thread(store.seasons, media_id)
        if seasons is None:
            raise HTTPException(404, "Unknown TV show.")
        if not any(row["season"] == season and row["owned_physical"] for row in seasons):
            raise HTTPException(404, "No physical edition for this season.")
        cached = await asyncio.to_thread(store.cached_season_guide, media_id, season)
        if cached is not None:
            return cached
        if not settings.tmdb_api_token.strip():
            raise HTTPException(503, "TMDB is not configured; episode guide unavailable.")
        async with enrichment_lock:
            # Check again after the lock: simultaneous UI requests share the cache.
            cached = await asyncio.to_thread(store.cached_season_guide, media_id, season)
            if cached is not None:
                return cached
            detail = await asyncio.to_thread(store.detail, media_id)
            if detail is None:
                raise HTTPException(404, "Unknown TV show.")
            try:
                episodes = await enrich_tmdb_season_guide(detail, season, settings.tmdb_api_token)
            except ConnectorError as exc:
                raise HTTPException(502, str(exc)) from exc
            if not await asyncio.to_thread(store.save_season_guide, media_id, season, episodes):
                raise HTTPException(404, "TV show removed while loading guide.")
            return episodes

    @app.get(
        API + "/media/{media_id}/seasons/{season}/episodes",
        response_model=MediaPage,
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    def season_episodes(
        media_id: str,
        season: int,
        limit: int = Query(100, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ):
        if season < 0 or season > 10000:
            raise HTTPException(422, "Invalid season.")
        if store.seasons(media_id) is None:
            raise HTTPException(404, "Unknown TV show.")
        return store.media(
            kind="episode",
            parent_id=media_id,
            season=season,
            sort="episode",
            order="asc",
            limit=limit,
            offset=offset,
        )

    async def finish_episode_watch_writebacks(episode_ids: list[str], watched: bool):
        # Changes and their pending writebacks are saved before responding.
        # Subsequent contradictory edits supersede older queued values.
        async with personal_edit_lock:
            players = [
                await asyncio.to_thread(store.player, player["id"])
                for player in await asyncio.to_thread(store.players)
            ]
            source_cache = {}
            for episode_id in episode_ids:
                try:
                    detail = await asyncio.to_thread(store.detail, episode_id)
                    if not detail or detail.get("personal", {}).get("watched") != watched:
                        continue
                    sources = []
                    for source_id in {e["source_id"] for e in detail["editions"]}:
                        if source_id not in source_cache:
                            source_cache[source_id] = await asyncio.to_thread(
                                store.source, source_id, private=True
                            )
                        if source_cache[source_id]:
                            sources.append(source_cache[source_id])
                    changes = {"watched": watched}
                    results = await propagate_personal(detail, changes, sources, players)
                    if results:
                        await asyncio.to_thread(
                            store.record_writebacks, episode_id, changes, results
                        )
                except Exception:
                    # The per-episode retry record remains durable.
                    _LOG.exception("Bulk watch writeback failed for %s", episode_id)

    @app.patch(
        API + "/media/{media_id}/episodes/watch",
        response_model=EpisodeWatchResult,
        tags=["Personal"],
        dependencies=[Depends(writable)],
    )
    async def edit_episode_watches(
        media_id: str, data: EpisodeWatchInput, background_tasks: BackgroundTasks,
        request: Request,
    ):
        """Mark a season, all episodes, or those through an inclusive cutoff."""
        if data.up_to_episode is not None and data.season is None:
            raise HTTPException(422, "up_to_episode requires a season.")
        async with personal_edit_lock:
            result = await asyncio.to_thread(
                store.set_episode_watch_status,
                media_id,
                data.watched,
                data.season,
                data.up_to_episode,
            )
            if result is None:
                raise HTTPException(404, "Unknown TV show.")
            state_replication = request.headers.get("x-hmc-state-replication") == "1"
            # A local-first iOS client already owns Kodi/MariaDB propagation.
            # Its NAS replay mirrors state only and must not schedule a second write.
            source_cache = {}
            for episode_id in [] if state_replication else result["ids"]:
                detail = await asyncio.to_thread(store.detail, episode_id)
                sources = []
                for source_id in {e["source_id"] for e in detail["editions"]}:
                    if source_id not in source_cache:
                        source_cache[source_id] = await asyncio.to_thread(
                            store.source, source_id, private=True
                        )
                    if source_cache[source_id]:
                        sources.append(source_cache[source_id])
                await asyncio.to_thread(
                    store.stage_writebacks, episode_id, detail, {"watched": data.watched}, sources
                )
            if result["ids"] and not state_replication:
                background_tasks.add_task(
                    finish_episode_watch_writebacks, result["ids"], data.watched
                )
            if result["updated"]:
                # If journal reconciliation already applied the device edit,
                # avoid rewriting its revision with a newer NAS timestamp.
                await asyncio.to_thread(
                    _mirror_catalogue_episode_edit, store, media_id,
                    watched=data.watched, season=data.season,
                    up_to_episode=data.up_to_episode,
                )
            return {key: value for key, value in result.items() if key != "ids"}

    @app.get(
        API + "/facets",
        response_model=Facets,
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    def facets():
        return store.facets()

    @app.get(
        API + "/catalogue/detail-revisions",
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    def catalogue_detail_revisions():
        return {"items": store.detail_revisions()}

    @app.post(
        API + "/media/details/batch",
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    def media_details_batch(data: dict):
        """Bounded rich-detail endpoint for mobile catalogue synchronization."""
        ids = data.get("ids")
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 100
                or any(not isinstance(value, str) or not value or len(value) > 128
                       for value in ids)):
            raise HTTPException(422, "Supply 1 to 100 valid media identifiers.")
        known = data.get("known_revisions")
        if known is not None and (
            not isinstance(known, dict) or len(known) > 100
            or any(key not in ids or not isinstance(value, str) or len(value) != 64
                   for key, value in known.items())
        ):
            raise HTTPException(422, "Invalid known detail revisions.")
        include_revisions = data.get("include_revisions") is True or known is not None
        details = store.details_bulk(ids, known_revisions=known,
                                     include_revisions=include_revisions)
        tmdb_available = bool(settings.tmdb_api_token.strip())
        # Preserve the old response unless a client opts into revisions.
        items = []
        for detail in details:
            if detail.get("identity_only") is True:
                items.append(detail)
                continue
            item = MediaDetail.model_validate(
                {**detail, "tmdb_available": tmdb_available}
            ).model_dump(mode="json")
            if include_revisions and detail.get("detail_revision"):
                item["detail_revision"] = detail["detail_revision"]
            items.append(item)
        return {"items": items}

    @app.get(
        API + "/media/{media_id}",
        response_model=MediaDetail,
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
    )
    def media_detail(media_id: str):
        if value := store.detail(media_id):
            return {
                **value,
                "tmdb_available": bool(settings.tmdb_api_token.strip()),
                "writeback_state": store.writeback_state(media_id),
            }
        raise HTTPException(404, "Unknown media.")

    @app.get(
        API + "/media/{media_id}/seasons/{season}/poster",
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
        responses={200: {"content": {"image/jpeg": {}, "image/png": {}, "image/webp": {}}}},
    )
    async def tv_season_poster(media_id: str, season: int):
        candidates = await asyncio.to_thread(store.season_poster, media_id, season)
        if not candidates:
            raise HTTPException(404, "No season-specific poster.")
        try:
            data, content_type = await app.state.artwork.get(candidates)
            return Response(data, media_type=content_type)
        except ArtworkError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get(
        API + "/media/{media_id}/diagnostics",
        tags=["Catalogue"],
        dependencies=[Depends(writable)],
    )
    async def diagnose_media(media_id: str):
        """Inspect Kodi's movie-navigation SQL using MariaDB only."""
        detail = await asyncio.to_thread(store.detail, media_id)
        if not detail:
            raise HTTPException(404, "Unknown media.")
        by_source = {}
        for edition in detail["editions"]:
            sid = edition["source_id"]
            report = by_source.setdefault(
                sid,
                {
                    "source_id": sid,
                    "source_name": edition["source_name"],
                    "source_type": edition["source_type"],
                    "editions": [],
                },
            )
            metadata = edition["metadata"]
            report["editions"].append(
                {
                    "external_key": edition["external_key"],
                    "kodi_id": metadata.get("kodi_id"),
                    "file_id": metadata.get("file_id"),
                    "file": metadata.get("file"),
                    "database_at_import": metadata.get("database"),
                    "exists_in_movie": None,
                    "in_library": None,
                }
            )

        reports = []
        for sid, report in by_source.items():
            if report["source_type"] == "kodi":
                source = await asyncio.to_thread(store.source, sid, private=True)
                if not source:
                    report["error"] = "Source no longer exists."
                else:
                    report["configured_database"] = source["config"].get("database") or None
                    movie_ids = [
                        edition["kodi_id"]
                        for edition in report["editions"]
                        if isinstance(edition["kodi_id"], int)
                    ]
                    if detail["kind"] == "movie" and movie_ids:
                        try:
                            inspected = await asyncio.to_thread(
                                KodiConnector(source["config"]).inspect_movie_links, movie_ids
                            )
                            report["queried_database"] = inspected["database"]
                            report["library_rule"] = inspected["library_rule"]
                            report["library_verified"] = inspected["library_verified"]
                            listed = set(inspected["library_visible_movie_ids"])
                            movie_rows = {int(k): v for k, v in inspected["movies"].items()}
                            for edition in report["editions"]:
                                movie_id = edition["kodi_id"]
                                if isinstance(movie_id, int):
                                    edition["exists_in_movie"] = movie_id in movie_rows
                                    edition["sql_links"] = movie_rows.get(movie_id)
                                    edition["in_library"] = movie_id in listed
                        except ConnectorError as exc:
                            report["error"] = str(exc)
                    else:
                        report["note"] = "Movie navigation applies to films only."
            reports.append(report)
        return {
            "media_id": detail["id"],
            "title": detail["title"],
            "sources": reports,
            "has_clz": any(report["source_type"] == "clz" for report in reports),
        }

    @app.patch(
        API + "/media/{media_id}/personal",
        response_model=MediaDetail,
        tags=["Personal"],
        dependencies=[Depends(writable)],
    )
    async def edit_personal(media_id: str, data: PersonalInput, request: Request):
        # Serialize edits so two concurrent PATCH requests cannot reach Kodi out
        # of order. The user's local value remains saved if Kodi is offline;
        # the response explicitly reports each upstream outcome.
        async with personal_edit_lock:
            detail = await asyncio.to_thread(store.detail, media_id)
            if detail is None:
                # A pre-UUIDv5 iPhone may have queued an edit before its
                # reference episode was materialized by the NAS.
                canonical_id = await asyncio.to_thread(store.resolve_legacy_streaming_episode_id, media_id)
                if canonical_id is not None:
                    media_id = canonical_id
                    detail = await asyncio.to_thread(store.detail, media_id)
            if detail is None:
                raise HTTPException(404, "Unknown media.")
            # PATCH is the sole outbound-write trigger. Unchanged values must
            # not retry a failed propagation or overwrite a third-party edit.
            changes = {
                key: value
                for key, value in data.model_dump(exclude_unset=True).items()
                if detail.get("personal", {}).get(key) != value
                # Removing a rating imported from a source (no personal value)
                # is still a change: the displayed rating must disappear.
                or (key == "user_rating" and value is None
                    and detail.get("user_rating") is not None)
            }
            if changes:
                await asyncio.to_thread(store.update_personal, media_id, changes)
                if detail["kind"] == "episode" and "watched" in changes:
                    # A web/older-iOS single-episode edit must update the same
                    # Streaming journal, not merely the canonical work table.
                    parent = detail.get("parent_id")
                    season = detail.get("season")
                    number = detail.get("episode")
                    if parent and isinstance(season, int) and isinstance(number, int):
                        await asyncio.to_thread(
                            _mirror_catalogue_episode_edit, store, parent,
                            watched=changes["watched"], season=season,
                            up_to_episode=None, targeted_episode=number,
                        )
                elif "watched" in changes or "user_rating" in changes:
                    await asyncio.to_thread(
                        _mirror_catalogue_personal, store, media_id,
                        watched=changes.get("watched"),
                        rating_changed="user_rating" in changes,
                        rating=changes.get("user_rating"),
                    )
                if "user_rating" in changes:
                    # Personal ratings are embedded; watch-state-only edits are not.
                    pass  # No vector index in single-model mode.
            state_replication = request.headers.get("x-hmc-state-replication") == "1"
            if state_replication:
                updated = await asyncio.to_thread(store.detail, media_id)
                updated["writeback"] = []
                updated["writeback_state"] = await asyncio.to_thread(
                    store.writeback_state, media_id
                )
                return updated
            relevant_source_ids = {edition["source_id"] for edition in detail["editions"]}
            sources = [
                await asyncio.to_thread(store.source, source_id, private=True)
                for source_id in relevant_source_ids
            ]
            await asyncio.to_thread(store.stage_writebacks, media_id, detail, changes, sources)
            public_players = await asyncio.to_thread(store.players)
            players = [
                await asyncio.to_thread(store.player, player["id"])
                for player in public_players
                if any(
                    edition["source_id"] == player["source_id"] and edition["source_type"] == "kodi"
                    for edition in detail["editions"]
                )
            ]
            writeback = await propagate_personal(detail, changes, sources, players)
            if writeback:
                await asyncio.to_thread(store.record_writebacks, media_id, changes, writeback)
            updated = await asyncio.to_thread(store.detail, media_id)
            updated["writeback"] = writeback
            updated["writeback_state"] = await asyncio.to_thread(store.writeback_state, media_id)
            return updated

    @app.patch(
        API + "/media/{media_id}/playback",
        tags=["Personal"],
        dependencies=[Depends(writable)],
    )
    async def save_media_playback(media_id: str, data: PlaybackResumeInput):
        """Persist per-edition resume without mutating imported Kodi records.

        Older offline retries cannot overwrite a newer position already held
        by this server. Kodi JSON-RPC writeback is performed by the iPhone
        after receiving the persisted server acknowledgement.
        """
        try:
            stamp = datetime.fromisoformat(data.updated_at.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                raise ValueError("Missing timezone")
            stamp = stamp.astimezone(UTC)
            if stamp > datetime.now(UTC) + timedelta(minutes=10):
                raise ValueError("Playback timestamp is too far in the future")
            if data.total_seconds > 0 and data.position_seconds > data.total_seconds:
                raise ValueError("Playback position exceeds the video duration")
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        async with personal_edit_lock:
            saved = await asyncio.to_thread(
                store.save_playback_resume,
                media_id, data.edition_id,
                data.position_seconds, data.total_seconds,
                stamp.isoformat(timespec="milliseconds"),
            )
            if saved is None:
                raise HTTPException(404, "Unknown media edition.")
            return saved

    @app.get(
        API + "/media/{media_id}/writeback",
        tags=["Personal"],
        dependencies=[Depends(authenticated)],
    )
    def media_writeback_history(media_id: str, limit: int = Query(default=50, ge=1, le=200)):
        if not store.detail(media_id):
            raise HTTPException(404, "Unknown media.")
        return store.writeback_history(work_id=media_id, limit=limit)

    @app.get(
        API + "/writebacks/status",
        response_model=WritebackStatus,
        tags=["Personal"],
        dependencies=[Depends(authenticated)],
    )
    def writeback_status():
        """Current outgoing synchronization indicators for web and iOS."""
        return {
            "pending_count": store.writeback_pending_count(),
            "pending": store.pending_writebacks(),
            "recent": store.writeback_state(limit=10),
        }

    @app.get(
        API + "/writebacks/pending",
        tags=["Personal"],
        dependencies=[Depends(authenticated)],
    )
    def pending_writebacks():
        return store.pending_writebacks()

    async def replay_writeback_item(pending_id: str) -> dict:
        row = await asyncio.to_thread(store.pending_writebacks, pending_id=pending_id)
        if not row:
            raise HTTPException(404, "Pending synchronization not found.")
        pending = row[0]
        media_id = pending["media_id"]
        detail = await asyncio.to_thread(store.detail, media_id)
        if detail is None:
            raise HTTPException(409, "The media no longer exists.")
        if not any(e["source_id"] == pending["source_id"] for e in detail["editions"]):
            raise HTTPException(409, "The original source edition is no longer associated.")
        changes = pending["changes"]
        # Reject stale data: never overwrite a third-party service with values
        # which are no longer the user's explicit local preferences.
        if any(detail.get("personal", {}).get(k) != v for k, v in changes.items()):
            raise HTTPException(
                409, "Pending values do not match the current personal preferences."
            )
        source = await asyncio.to_thread(store.source, pending["source_id"], private=True)
        if not source:
            raise HTTPException(409, "The original source no longer exists.")
        if source["type"] == "mymovies" and not source["config"].get("remote_enabled"):
            raise HTTPException(409, "My Movies writeback is not enabled.")
        players = (
            [
                await asyncio.to_thread(store.player, player["id"])
                for player in await asyncio.to_thread(store.players)
                if player["source_id"] == pending["source_id"]
            ]
            if source["type"] == "kodi"
            else []
        )
        scoped = {
            **detail,
            "editions": [
                edition
                for edition in detail["editions"]
                if edition["source_id"] == pending["source_id"]
            ],
        }
        result = await propagate_personal(scoped, changes, [source], players)
        if not result:
            raise HTTPException(409, "The source no longer supports these fields.")
        await asyncio.to_thread(store.record_writebacks, media_id, changes, result, replay=True)
        return {"pending_id": pending_id, "media_id": media_id, "result": result[0]}

    async def retry_pending_source_writebacks(source_id: str) -> None:
        """Retry only this source's pending records after its SQL settings change."""
        async with personal_edit_lock:
            pending = await asyncio.to_thread(store.pending_writebacks, limit=500)
            for item in pending:
                if item["source_id"] != source_id:
                    continue
                try:
                    await replay_writeback_item(item["id"])
                except HTTPException as exc:
                    _LOG.warning(
                        "Pending Kodi writeback %s cannot be replayed: %s",
                        item["id"], exc.detail,
                    )
                except Exception:
                    _LOG.exception(
                        "Unexpected source writeback retry error for %s", item["id"]
                    )

    @app.post(
        API + "/writebacks/pending/{pending_id}/retry",
        response_model=ReplayResponse,
        tags=["Personal"],
        dependencies=[Depends(writable)],
    )
    async def retry_writeback(pending_id: str):
        async with personal_edit_lock:
            result = await replay_writeback_item(pending_id)
            return {
                "results": [result],
                "pending_count": await asyncio.to_thread(store.writeback_pending_count),
            }

    @app.post(
        API + "/writebacks/retry",
        response_model=ReplayResponse,
        tags=["Personal"],
        dependencies=[Depends(writable)],
    )
    async def retry_all_writebacks():
        """User-initiated only; partial failures stay queued for another replay."""
        async with personal_edit_lock:
            pending = await asyncio.to_thread(store.pending_writebacks)
            results = []
            for item in pending:
                try:
                    result = await replay_writeback_item(item["id"])
                    results.append(result)
                except HTTPException as exc:
                    # A missing/obsolete entry stays cached; do not replay or
                    # delete it silently, and continue with independent items.
                    results.append(
                        {
                            "pending_id": item["id"],
                            "media_id": item["media_id"],
                            "result": {
                                "source_id": item["source_id"],
                                "source_name": item["source_name"],
                                "source_type": item["source_type"],
                                "status": "failed",
                                "message": str(exc.detail),
                            },
                        }
                    )
            return {
                "results": results,
                "pending_count": await asyncio.to_thread(store.writeback_pending_count),
            }

    @app.post(
        API + "/media/{media_id}/enrich",
        response_model=MediaDetail,
        tags=["Enrichment"],
        dependencies=[Depends(writable)],
    )
    async def enrich_media(media_id: str, refresh: bool = False):
        async with enrichment_lock:
            detail = await asyncio.to_thread(store.detail, media_id)
            if not detail:
                raise HTTPException(404, "Unknown media.")
            updated = detail.get("enriched_at")
            if (
                not refresh
                and updated
                and datetime.fromisoformat(updated) > datetime.now(UTC) - timedelta(days=30)
                # Enrichments made before countries of origin were stored.
                and (detail.get("country") or detail.get("origin_countries") is not None)
                and (detail["kind"] != "tvshow" or detail.get("season_posters_cached"))
                and (detail.get("external_ids_checked") or detail.get("identifiers", {}).get("imdb")
                     or not any(e.get("source_type") == "internal" for e in detail.get("editions", [])))
            ):
                return {**detail, "tmdb_available": bool(settings.tmdb_api_token.strip())}
            retry_state = await asyncio.to_thread(store.tmdb_retry_state)
            retry_at = retry_state.get("retry_at")
            if retry_at:
                try:
                    if datetime.fromisoformat(retry_at) > datetime.now(UTC):
                        raise HTTPException(429, "Limitation TMDB : reprise automatique différée.")
                except (ValueError, TypeError):
                    pass
            try:
                payload = await enrich_tmdb(detail, settings.tmdb_api_token)
                if isinstance(payload.get("poster"), str) and payload["poster"] and not detail.get("artwork", {}).get("poster"):
                    try:
                        await app.state.artwork.get([payload["poster"]])
                    except ArtworkError:
                        payload.pop("poster", None)  # Retry on the next enrichment.
            except TmdbRateLimited as exc:
                retry_state["retry_at"] = (
                    datetime.now(UTC) + timedelta(seconds=exc.retry_after)
                ).isoformat()
                retry_state["last_error"] = str(exc)
                await asyncio.to_thread(store.save_tmdb_retry_state, retry_state)
                raise HTTPException(429, str(exc)) from exc
            except ConnectorError as exc:
                raise HTTPException(502, str(exc)) from exc
            if refresh and payload.get("tmdb_rating") is not None:
                # An explicit refresh replaces the public rating with the
                # current TMDB vote; automatic enrichment only fills gaps.
                payload["tmdb_rating_refreshed_at"] = datetime.now(UTC).isoformat(timespec="seconds")
            if not await asyncio.to_thread(store.save_enrichment, media_id, payload):
                raise HTTPException(404, "Media was removed during enrichment.")
            if payload.get("poster") and not detail.get("artwork", {}).get("poster"):
                await warm_poster_dependents(media_id)
            pass  # No vector index in single-model mode.
            if refresh:
                photos = [
                    url
                    for member in [*detail["people"], *payload.get("people", [])]
                    for url in member.get("photos") or []
                ]
                await asyncio.to_thread(app.state.artwork.invalidate, photos)
            return media_detail(media_id)

    @app.post(
        API + "/media/{media_id}/artwork/repair",
        response_model=MediaDetail,
        tags=["Enrichment"],
        dependencies=[Depends(writable)],
    )
    async def repair_single_poster(media_id: str):
        """Repair both missing posters and dead CLZ/Kodi image references."""
        detail = await asyncio.to_thread(store.detail, media_id)
        if not detail:
            raise HTTPException(404, "Unknown media.")
        if detail["kind"] not in ("movie", "tvshow"):
            raise HTTPException(422, "Only movies and series can have TMDB posters.")
        candidates = await asyncio.to_thread(store.artwork, media_id, "poster")
        if candidates:
            try:
                await app.state.artwork.get(candidates)
                return media_detail(media_id)
            except ArtworkError:
                pass
        if not settings.tmdb_api_token.strip():
            raise HTTPException(503, "TMDB is not configured.")
        result = await recover_poster_on_demand(media_id, broken_source=bool(candidates))
        if not result:
            raise HTTPException(502, "TMDB poster could not be resolved or downloaded.")
        return media_detail(media_id)

    @app.get(
        API + "/media/{media_id}/artwork/tmdb-posters",
        tags=["Enrichment"],
        dependencies=[Depends(writable)],
    )
    async def tmdb_poster_choices(media_id: str):
        """List the work's TMDB poster gallery (all languages), like iOS."""
        detail = await asyncio.to_thread(store.detail, media_id)
        if not detail:
            raise HTTPException(404, "Unknown media.")
        if detail["kind"] not in ("movie", "tvshow"):
            raise HTTPException(422, "Only movies and series have TMDB posters.")
        if not settings.tmdb_api_token.strip():
            raise HTTPException(503, "TMDB is not configured.")
        try:
            return await tmdb_poster_gallery(detail, settings.tmdb_api_token)
        except TmdbRateLimited as exc:
            raise HTTPException(429, str(exc)) from exc
        except ConnectorError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.post(
        API + "/media/{media_id}/artwork/tmdb-poster",
        response_model=MediaDetail,
        tags=["Enrichment"],
        dependencies=[Depends(writable)],
    )
    async def use_tmdb_poster(media_id: str, data: TmdbPosterChoiceInput):
        """Store a chosen TMDB poster as the work's custom poster.

        Only the fixed TMDB image CDN is contacted; the download goes through
        the public-address artwork fetcher and the usual JPEG verification.
        """
        current = await asyncio.to_thread(store.detail, media_id)
        if not current:
            raise HTTPException(404, "Unknown media.")
        if current["kind"] not in ("movie", "tvshow"):
            raise HTTPException(422, "Only movies and series have TMDB posters.")
        try:
            image, content_type = await app.state.artwork.get(
                ["https://image.tmdb.org/t/p/w780" + data.file_path], persist=False
            )
        except ArtworkError as exc:
            raise HTTPException(502, "The TMDB poster could not be downloaded.") from exc
        if content_type != "image/jpeg":
            raise HTTPException(415, "TMDB returned an unsupported poster format.")
        reference = await store_internal_poster(media_id, base64.b64encode(image).decode())
        try:
            await asyncio.to_thread(store.update_media_metadata, media_id, {"poster": reference})
        except KeyError as exc:
            raise HTTPException(404, "Unknown media.") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        await warm_poster_dependents(media_id)
        return media_detail(media_id)

    @app.post(
        API + "/media/{media_id}/artwork/poster",
        response_model=MediaDetail,
        tags=["Enrichment"],
        dependencies=[Depends(writable)],
    )
    async def upload_recovered_poster(media_id: str, request: Request):
        """Accept an admin's validated JPEG; never allow arbitrary filesystem paths."""
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "image/jpeg":
            raise HTTPException(415, "Only image/jpeg is supported for poster upload.")
        maximum = 5 * 1024 * 1024
        if request.headers.get("content-length", "").isdigit() and int(request.headers["content-length"]) > maximum:
            raise HTTPException(413, "Poster exceeds 5 MiB.")
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > maximum:
                raise HTTPException(413, "Poster exceeds 5 MiB.")
            chunks.append(chunk)
        data = b"".join(chunks)
        try:
            if not data or app.state.artwork._image_type(data) != "image/jpeg":
                raise HTTPException(415, "The upload is not a JPEG.")
        except ArtworkError as exc:
            raise HTTPException(415, "The upload is not a supported image.") from exc
        try:
            with Image.open(BytesIO(data)) as jpeg:
                if jpeg.format != "JPEG" or jpeg.width > 10000 or jpeg.height > 10000:
                    raise ValueError("Unsupported image dimensions.")
                jpeg.verify()
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
            raise HTTPException(422, "JPEG artwork is corrupt or unsafe.") from exc
        async with enrichment_lock:
            current = await asyncio.to_thread(store.detail, media_id)
            if not current:
                raise HTTPException(404, "Unknown media.")
            if current["kind"] not in ("movie", "tvshow"):
                raise HTTPException(422, "Posters can only be repaired for movies or series.")
            if current.get("artwork", {}).get("poster"):
                return media_detail(media_id)
            reference = await asyncio.to_thread(
                app.state.artwork.save_uploaded_poster, media_id, data
            )
            try:
                changed = await asyncio.to_thread(
                    store.save_poster_artwork, media_id, reference
                )
            except KeyError as exc:
                raise HTTPException(404, "Media disappeared during upload.") from exc
        if changed:
            await warm_poster_dependents(media_id)
        return media_detail(media_id)

    @app.get(
        API + "/media/{media_id}/people/{index}/artwork",
        tags=["Enrichment"],
        dependencies=[Depends(authenticated)],
    )
    async def person_artwork(media_id: str, index: int):
        detail = await asyncio.to_thread(store.detail, media_id)
        if not detail or not 0 <= index < len(detail["people"]):
            raise HTTPException(404, "Unknown credit.")
        try:
            data, content_type = await app.state.artwork.get(
                detail["people"][index].get("photos") or []
            )
            return Response(data, media_type=content_type)
        except ArtworkError as exc:
            raise HTTPException(404, str(exc)) from exc

    def list_error(operation):
        try:
            return operation()
        except KeyError as exc:
            raise HTTPException(404, str(exc.args[0])) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get(
        API + "/catalogue/maintenance/preview",
        tags=["Maintenance"],
        dependencies=[Depends(writable)],
    )
    def catalogue_maintenance_preview():
        return store.catalogue_maintenance_preview()

    @app.post(
        API + "/catalogue/maintenance/{action}",
        tags=["Maintenance"],
        dependencies=[Depends(writable)],
    )
    async def catalogue_maintenance(action: Literal["clean", "reset", "reset_content"], request: Request):
        if request.headers.get("X-Confirm-Catalogue-Maintenance") != action:
            raise HTTPException(422, "Explicit maintenance confirmation is required.")
        if sync.active:
            raise HTTPException(409, "Wait for source synchronization jobs to finish.")
        async with personal_edit_lock:
            try:
                return await asyncio.to_thread(
                    store.maintain_catalogue,
                    reset=action == "reset",
                    reset_content=action == "reset_content",
                )
            except (RuntimeError, ValueError) as exc:
                raise HTTPException(409, str(exc)) from exc

    @app.get(
        API + "/backup",
        tags=["Backup"],
        dependencies=[Depends(authenticated)],
    )
    def download_backup():
        return export_backup(store)

    @app.post(
        API + "/backup",
        tags=["Backup"],
        dependencies=[Depends(writable)],
    )
    async def restore_backup(request: Request, background_tasks: BackgroundTasks):
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise HTTPException(422, "A JSON backup is required.")
        if (
            request.headers.get("content-length", "").isdigit()
            and int(request.headers["content-length"]) > MAX_BACKUP_BYTES
        ):
            raise HTTPException(413, "Backup exceeds 512 MiB.")
        # Bound chunked uploads before accumulating the entire request.
        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > MAX_BACKUP_BYTES:
                raise HTTPException(413, "Backup exceeds 512 MiB.")
            payload.extend(chunk)
        try:
            document = await asyncio.to_thread(json.loads, payload)
            del payload
            async with personal_edit_lock:
                previous, restored = await asyncio.to_thread(import_backup, store, document)
                # Rebuild the canonical Streaming editions and personal/episode
                # projections before the restore endpoint reports success. This
                # is also idempotent when the backed-up works are already present.
                restored_streaming = await asyncio.to_thread(_merge, store, [])
                await asyncio.to_thread(
                    _reconcile_streaming_catalogue, store, restored_streaming)
                await asyncio.to_thread(
                    _reconcile_catalogue_personal, store, restored_streaming)
                await asyncio.to_thread(
                    _reconcile_watch_progress, store, restored_streaming)
        except (ValueError, UnicodeError) as exc:
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc

        async def rebuild_thumbnails():
            # Purge cached mosaics even if a restored list reuses the same revision.
            ids = set(previous) | set(restored)
            await asyncio.gather(*(thumbnails.delete(item) for item in ids))
            await asyncio.gather(*(thumbnails.warm(item) for item in restored))

        background_tasks.add_task(rebuild_thumbnails)
        return {
            "status": "restored",
            "lists": len(restored),
            "media": len(document["tables"]["works"]),
        }

    # AVPlayer cannot attach the app's bearer token to every Range request.
    # Issue per-file 4-hour, high-entropy tickets without exposing NAS secrets.
    playback_tickets: dict[str, dict] = {}

    @app.post(
        API + "/playback/tickets/{location_id}",
        dependencies=[Depends(authenticated)],
        tags=["Playback"],
    )
    async def create_playback_ticket(location_id: str, payload: dict):
        import secrets
        import time
        from pathlib import PurePosixPath

        from .playback_browser import safe_path

        location = await asyncio.to_thread(store.playback_location, location_id)
        if not location:
            raise HTTPException(404, "Unknown playback location.")
        if location["kind"] not in {
            "smb",
            "ftp",
            "sftp",
            "nfs",
            "onedrive",
            "google_drive",
            "dropbox",
            "box",
            "pcloud",
        }:
            raise HTTPException(501, "Native streaming is unavailable for this protocol.")
        relative = safe_path(payload.get("path", ""))
        if not relative:
            raise HTTPException(422, "A file path is required.")
        # Cloud paths often contain opaque IDs without an extension. iOS also
        # supplies the visible filename to select a safe media content type.
        filename = (
            payload.get("filename", "")
            if location["kind"] in {"onedrive", "google_drive", "dropbox", "box", "pcloud"}
            else relative
        )
        if not isinstance(filename, str) or len(filename) > 1024:
            raise HTTPException(422, "Invalid media filename.")
        extension = PurePosixPath(filename).suffix.lower().lstrip(".")
        if extension not in {
            "mp4",
            "m4v",
            "mov",
            "mkv",
            "avi",
            "ts",
            "m2ts",
            "webm",
            "mp3",
            "m4a",
            "wav",
        }:
            raise HTTPException(422, "File type is not supported by the media player.")
        now = time.monotonic()
        for key, value in list(playback_tickets.items()):
            if value["expires"] <= now:
                del playback_tickets[key]
        ticket = secrets.token_urlsafe(40)
        playback_tickets[ticket] = {
            "location": location_id,
            "path": relative,
            "extension": extension,
            "expires": now + 4 * 3600,
        }
        if len(playback_tickets) > 128:
            oldest = next(iter(playback_tickets))
            del playback_tickets[oldest]
        return {"path": f"/api/v1/playback/ticket/{ticket}/video.{extension}", "expires_in": 14400}

    @app.api_route(
        API + "/playback/ticket/{ticket}/{filename}",
        methods=["GET", "HEAD"],
        include_in_schema=False,
    )
    async def read_playback_ticket(ticket: str, filename: str, request: Request):
        import time

        data = playback_tickets.get(ticket)
        if (
            not data
            or data["expires"] <= time.monotonic()
            or filename != "video." + data["extension"]
        ):
            raise HTTPException(403, "Playback ticket expired or invalid.")
        location = await asyncio.to_thread(store.playback_location, data["location"])
        if not location:
            raise HTTPException(404, "Playback location no longer exists.")
        response = await stream_location(
            location,
            data["path"],
            request.headers.get("Range"),
            store,
            cloud_auth,
            settings.playback_nfs_mounts,
            method=request.method,
        )
        if request.method == "HEAD":
            # File size is known without starting the streaming iterator.
            return Response(status_code=response.status_code, headers=dict(response.headers))
        return response

    @app.get(
        API + "/playback/browse/{location_id}",
        dependencies=[Depends(authenticated)],
        tags=["Playback"],
    )
    async def playback_browse(location_id: str, path: str = ""):
        location = await asyncio.to_thread(store.playback_location, location_id)
        if not location:
            raise HTTPException(404, "Unknown playback location.")
        return await browse_location(
            location, path, store, cloud_auth, settings.playback_nfs_mounts
        )

    @app.get(
        API + "/playback/search/{location_id}",
        dependencies=[Depends(authenticated)],
        tags=["Playback"],
    )
    async def playback_search(
        location_id: str, q: str, path: str = "", offset: int = 0,
        limit: int = 80,
    ):
        location = await asyncio.to_thread(store.playback_location, location_id)
        if not location:
            raise HTTPException(404, "Unknown playback location.")
        return await search_location(
            location, path, q, offset, limit, store, cloud_auth,
            settings.playback_nfs_mounts,
        )

    @app.post(API + "/playback/files/{location_id}", tags=["Playback"])
    async def playback_file_operation(
        location_id: str, payload: dict,
        principal: Principal = Depends(authenticated),
    ):
        # Local-network requests are implicitly admin for legacy read/config
        # paths. They must NOT authorize filesystem writes, especially in the
        # unauthenticated web UI. Only an explicit admin bearer token qualifies.
        if principal.role != "admin" or principal.via != "bearer":
            raise HTTPException(403, "Explicit administrator bearer token required.")
        location = await asyncio.to_thread(store.playback_location, location_id)
        if not location:
            raise HTTPException(404, "Unknown playback location.")
        if not isinstance(payload, dict):
            raise HTTPException(422, "Invalid file operation payload.")
        return await mutate_location(
            location, payload.get("operation"), payload.get("path"),
            payload.get("destination"), store, cloud_auth,
            settings.playback_nfs_mounts,
        )

    @app.get(
        API + "/playback/browser-video/{location_id}",
        dependencies=[Depends(authenticated)],
        tags=["Playback"],
    )
    async def playback_browser_video(location_id: str, path: str):
        """Progressive FFmpeg fragmented MP4 for browsers that cannot open MKV."""
        location = await asyncio.to_thread(store.playback_location, location_id)
        if not location:
            raise HTTPException(404, "Unknown playback location.")
        return await browser_transcode(
            location, path, store, cloud_auth, settings.playback_nfs_mounts
        )

    async def network_media(location_id: str, path: str):
        location = await asyncio.to_thread(store.playback_location, location_id)
        if not location:
            raise HTTPException(404, "Unknown playback location.")
        if location["kind"] not in {"smb", "nfs", "ftp", "sftp", "onedrive"}:
            raise HTTPException(501, "Track-aware playback is not available for this source.")
        relative = safe_path(path)
        if location["kind"] == "onedrive":
            from urllib.parse import quote

            if not relative or "/" in relative:
                raise HTTPException(422, "Invalid OneDrive item identifier.")
            try:
                credentials = await cloud_auth.credentials(location["id"], "onedrive")
            except CloudOAuthError as exc:
                raise HTTPException(409, str(exc)) from exc
            try:
                async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
                    response = await client.get(
                        "https://graph.microsoft.com/v1.0/me/drive/items/"
                        + quote(relative, safe=""),
                        headers={"Authorization": "Bearer " + credentials["access_token"]},
                    )
                    response.raise_for_status()
                    signed = response.json().get("@microsoft.graph.downloadUrl")
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                raise HTTPException(502, "OneDrive file metadata unavailable.") from exc
            if not isinstance(signed, str) or not signed:
                raise HTTPException(404, "OneDrive did not provide a media download URL.")
            source = await asyncio.wait_for(
                asyncio.to_thread(
                    onedrive_source, signed, f"onedrive:{location['id']}:{relative}"
                ),
                timeout=18,
            )
        else:
            secret = await asyncio.to_thread(_credentials, store, cloud_auth, location["id"])
            try:
                source = await asyncio.wait_for(
                    asyncio.to_thread(
                        network_source, location, relative, secret, settings.playback_nfs_mounts
                    ),
                    timeout=18,
                )
            except TimeoutError as exc:
                raise HTTPException(504, "Timed out opening the remote media.") from exc
        return source, await probe(source)

    @app.get(
        API + "/playback/media/{location_id}/probe",
        dependencies=[Depends(authenticated)],
        tags=["Playback"],
    )
    async def playback_media_probe(location_id: str, path: str):
        """Audio/subtitle tracks, chapters and video details for the web player."""
        return (await network_media(location_id, path))[1]

    @app.get(
        API + "/playback/media/{location_id}/subtitles/{stream_index}.vtt",
        dependencies=[Depends(authenticated)],
        tags=["Playback"],
    )
    async def playback_media_subtitle(location_id: str, stream_index: int, path: str):
        source, info = await network_media(location_id, path)
        file = await subtitle_vtt(source, info, stream_index, settings.data_dir)
        return FileResponse(
            file, media_type="text/vtt", headers={"Cache-Control": "private, max-age=3600"}
        )

    @app.get(
        API + "/playback/media/{location_id}/stream.mp4",
        dependencies=[Depends(authenticated)],
        tags=["Playback"],
    )
    async def playback_media_stream(
        location_id: str,
        path: str,
        start: float = Query(0, ge=0),
        audio: int | None = Query(None, ge=0),
        subtitle: int | None = Query(None, ge=0),
        copy: str = Query("", max_length=40),
        height: int = Query(1080, ge=240, le=2160),
    ):
        """Seekable fragmented MP4 with the selected audio track."""
        source, info = await network_media(location_id, path)
        return await media_stream(
            source,
            info,
            start=start,
            audio=audio,
            subtitle=subtitle,
            video_copy=parse_video_copy(copy),
            max_height=height,
        )

    @app.get(
        API + "/playback/thumbnail/{location_id}",
        dependencies=[Depends(authenticated)],
        tags=["Playback"],
    )
    async def playback_thumbnail(location_id: str, path: str, filename: str = ""):
        """On-demand artwork; filename carries the suffix for opaque cloud IDs."""
        location = await asyncio.to_thread(store.playback_location, location_id)
        if not location:
            raise HTTPException(404, "Unknown playback location.")
        binary = await thumbnail_location(
            location,
            path,
            store,
            cloud_auth,
            settings.playback_nfs_mounts,
            settings.data_dir,
            filename=filename,
        )
        return Response(
            content=binary,
            media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=86400"},
        )

    @app.get(
        API + "/playback/stream/{location_id}",
        dependencies=[Depends(authenticated)],
        tags=["Playback"],
    )
    async def playback_stream(location_id: str, request: Request, path: str = ""):
        location = await asyncio.to_thread(store.playback_location, location_id)
        if not location:
            raise HTTPException(404, "Unknown playback location.")
        return await stream_location(
            location,
            path,
            request.headers.get("Range"),
            store,
            cloud_auth,
            settings.playback_nfs_mounts,
        )

    @app.get(
        API + "/playback/locations",
        response_model=list[PlaybackLocationView],
        dependencies=[Depends(authenticated)],
        tags=["Playback"],
    )
    def playback_locations():
        return store.playback_locations()

    @app.post(
        API + "/playback/locations",
        response_model=PlaybackLocationView,
        status_code=201,
        dependencies=[Depends(writable)],
        tags=["Playback"],
    )
    def create_playback_location(data: PlaybackLocationInput):
        payload = data.model_dump(exclude={"password"})
        encrypted = (
            cloud_auth.encrypt_password(data.password.get_secret_value()) if data.password else None
        )
        return store.save_playback_location(payload, password_cipher=encrypted)

    @app.put(
        API + "/playback/locations/{location_id}",
        response_model=PlaybackLocationView,
        dependencies=[Depends(writable)],
        tags=["Playback"],
    )
    def update_playback_location(location_id: str, data: PlaybackLocationInput):
        try:
            payload = data.model_dump(exclude={"password"})
            encrypted = (
                cloud_auth.encrypt_password(data.password.get_secret_value())
                if data.password
                else None
            )
            return store.save_playback_location(payload, location_id, encrypted)
        except KeyError:
            raise HTTPException(404, "Unknown playback location.") from None

    @app.put(
        API + "/playback/locations/{location_id}/fallback",
        response_model=PlaybackFallbackState,
        dependencies=[Depends(writable)],
        tags=["Playback"],
    )
    def update_playback_fallback(location_id: str, data: PlaybackFallbackUpdate):
        try:
            return store.update_playback_fallback(
                location_id, data.expected_revision, data.config.model_dump()
            )
        except KeyError:
            raise HTTPException(404, "Unknown playback location.") from None
        except RuntimeError:
            raise HTTPException(409, "Playback fallback configuration changed.") from None

    @app.delete(
        API + "/playback/locations/{location_id}",
        status_code=204,
        dependencies=[Depends(writable)],
        tags=["Playback"],
    )
    def delete_playback_location(location_id: str):
        try:
            store.delete_playback_location(location_id)
        except KeyError:
            raise HTTPException(404, "Unknown playback location.") from None

    @app.get(
        API + "/playback/locations/{location_id}/device-credentials",
        dependencies=[Depends(writable)],
        tags=["Playback"],
    )
    def playback_device_credentials(location_id: str, response: Response):
        """Admin-only provisioning for a paired native device's Keychain."""
        location = store.playback_location(location_id)
        if not location:
            raise HTTPException(404, "Unknown playback location.")
        if location["kind"] not in {"smb", "ftp", "sftp", "synology"}:
            raise HTTPException(422, "This protocol has no network password.")
        password = _credentials(store, cloud_auth, location_id)
        response.headers["Cache-Control"] = "no-store"
        return {"id": location_id, "password": password}

    def require_secure_playback_trust(request: Request, principal: Principal) -> None:
        relay = (os.getenv("HMC_TLS_RELAY_ACTIVE") == "1"
                 and request.client is not None and request.client.host == "127.0.0.2")
        if request.url.scheme != "https" and not relay:
            raise HTTPException(403, "Trusted-device synchronization requires HTTPS.")
        if principal.role != "admin" or principal.via != "bearer":
            raise HTTPException(403, "Trusted-device credentials require an administrator bearer token.")

    @app.get(API + "/playback/locations/{location_id}/trusted-device", include_in_schema=False)
    def read_playback_trusted_device(
        location_id: str, request: Request, response: Response,
        principal: Principal = Depends(authenticated),
    ):
        require_secure_playback_trust(request, principal)
        private_credential_response(response)
        try:
            state = store.playback_trusted_device(location_id)
        except KeyError:
            raise HTTPException(404, "Unknown Synology connection.") from None
        try:
            token = cloud_auth.decrypt_secret(state["token_cipher"]) if state["token_cipher"] else None
        except Exception:
            raise HTTPException(503, "Trusted-device credential unavailable.") from None
        return {"token": token, "revision": state["revision"],
                "location_updated_at": state["updated_at"]}

    @app.put(API + "/playback/locations/{location_id}/trusted-device", include_in_schema=False)
    async def write_playback_trusted_device(
        location_id: str, request: Request, response: Response,
        principal: Principal = Depends(authenticated),
    ):
        require_secure_playback_trust(request, principal)
        private_credential_response(response)
        try:
            raw = await request.json()
        except (ValueError, UnicodeError):
            raise HTTPException(422, "Invalid trusted-device request.") from None
        if not isinstance(raw, dict):
            raise HTTPException(422, "Invalid trusted-device request.")
        token = raw.get("token")
        revision = raw.get("expected_revision")
        updated_at = raw.get("expected_updated_at")
        if (not isinstance(token, str) or not token or len(token) > 4096
                or ("expected_revision" not in raw)
                or (revision is not None and (not isinstance(revision, str) or len(revision) > 128))
                or not isinstance(updated_at, str) or len(updated_at) > 128):
            raise HTTPException(422, "Invalid trusted-device request.")
        try:
            result = store.replace_playback_trusted_device(
                location_id, revision, updated_at, cloud_auth.encrypt_password(token)
            )
        except KeyError:
            raise HTTPException(404, "Unknown Synology connection.") from None
        except RuntimeError:
            raise HTTPException(409, "Trusted-device credential changed.") from None
        return {"revision": result}

    @app.get(
        API + "/playback/discovery",
        dependencies=[Depends(authenticated)],
        tags=["Playback"],
    )
    async def playback_discovery():
        return await discover_upnp()

    def validate_tv_pairing_payload(raw: object) -> tuple[str, str, str, str, int, str]:
        if not isinstance(raw, dict) or set(raw) != {
            "id", "kind", "name", "host", "port", "credential"
        }:
            raise HTTPException(422, "Invalid TV pairing request.")
        pairing_id, kind = raw["id"], raw["kind"]
        name, host, port, credential = (
            raw["name"], raw["host"], raw["port"], raw["credential"]
        )
        if (
            not isinstance(pairing_id, str) or not 1 <= len(pairing_id) <= 512
            or any(ord(char) < 32 or char in "/?#" for char in pairing_id)
            or kind not in {"apple", "android"}
            or not isinstance(name, str) or not 1 <= len(name.strip()) <= 256
            or not isinstance(host, str) or not 1 <= len(host) <= 253
            or any(char in host for char in "/@?#")
            or isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535
            or not isinstance(credential, str) or not 1 <= len(credential) <= 16384
        ):
            raise HTTPException(422, "Invalid TV pairing request.")
        try:
            decoded = base64.b64decode(credential, validate=True)
            record = json.loads(decoded)
        except (binascii.Error, ValueError, UnicodeError):
            raise HTTPException(422, "Invalid TV pairing credential.") from None
        apple_record = (
            isinstance(record, dict) and set(record) == {"identity", "credentials"}
            and isinstance(record["identity"], dict)
            and isinstance(record["credentials"], dict)
        )
        android_record = (
            isinstance(record, dict)
            and set(record) == {"privateKey", "certificate", "fingerprint"}
            and all(isinstance(record[key], str) for key in record)
        )
        if android_record:
            try:
                private_key = base64.b64decode(record["privateKey"], validate=True)
                certificate = base64.b64decode(record["certificate"], validate=True)
                fingerprint = base64.b64decode(record["fingerprint"], validate=True)
                android_record = (
                    512 <= len(private_key) <= 8192
                    and 256 <= len(certificate) <= 8192
                    and len(fingerprint) == 32
                )
            except (binascii.Error, ValueError):
                android_record = False
        if (kind == "apple" and not apple_record) or (kind == "android" and not android_record):
            raise HTTPException(422, "Invalid TV pairing credential.")
        return pairing_id, kind, name.strip(), host, port, credential

    @app.get(API + "/playback/tv-pairings", include_in_schema=False)
    def playback_tv_pairings(
        request: Request, response: Response,
        principal: Principal = Depends(authenticated),
    ):
        """Provision encrypted-at-rest TV credentials to paired admin clients."""
        require_secure_playback_trust(request, principal)
        private_credential_response(response)
        result = []
        for row in store.playback_tv_pairings():
            try:
                credential = cloud_auth.decrypt_secret(row["credential_cipher"])
            except Exception:
                raise HTTPException(503, "TV pairing credential unavailable.") from None
            result.append({
                key: row[key] for key in ("id", "kind", "name", "host", "port", "updated_at")
            } | {"credential": credential})
        return result

    @app.get(
        API + "/playback/tv-pairings/status",
        dependencies=[Depends(writable)],
        tags=["Playback"],
    )
    def playback_tv_pairing_status():
        """Non-secret TV inventory usable by the web administration UI."""
        return [{
            key: row[key] for key in ("id", "kind", "name", "host", "port", "updated_at")
        } for row in store.playback_tv_pairings()]

    @app.put(API + "/playback/tv-pairings/{pairing_id}", include_in_schema=False)
    async def upload_playback_tv_pairing(
        pairing_id: str, request: Request, response: Response,
        principal: Principal = Depends(authenticated),
    ):
        require_secure_playback_trust(request, principal)
        private_credential_response(response)
        try:
            values = validate_tv_pairing_payload(await request.json())
        except (ValueError, UnicodeError):
            raise HTTPException(422, "Invalid TV pairing request.") from None
        if values[0] != pairing_id:
            raise HTTPException(422, "TV pairing identifier mismatch.")
        saved = store.save_playback_tv_pairing(
            values[0], values[1], values[2], values[3], values[4],
            cloud_auth.encrypt_password(values[5]),
        )
        return saved

    @app.put(API + "/playback/tv-pairings", include_in_schema=False)
    async def upload_playback_tv_pairing_without_path_identifier(
        request: Request, response: Response,
        principal: Principal = Depends(authenticated),
    ):
        """Store Bonjour identifiers without relying on URL path round-tripping."""
        require_secure_playback_trust(request, principal)
        private_credential_response(response)
        try:
            values = validate_tv_pairing_payload(await request.json())
        except (ValueError, UnicodeError):
            raise HTTPException(422, "Invalid TV pairing request.") from None
        return store.save_playback_tv_pairing(
            values[0], values[1], values[2], values[3], values[4],
            cloud_auth.encrypt_password(values[5]),
        )

    @app.delete(API + "/playback/tv-pairings/{pairing_id}", status_code=204,
                include_in_schema=False)
    def delete_playback_tv_pairing(
        pairing_id: str, request: Request,
        principal: Principal = Depends(authenticated),
    ):
        require_secure_playback_trust(request, principal)
        if not store.delete_playback_tv_pairing(pairing_id):
            raise HTTPException(404, "Unknown TV pairing.")

    @app.delete(API + "/playback/tv-pairings", status_code=204,
                include_in_schema=False)
    async def delete_playback_tv_pairing_without_path_identifier(
        request: Request, principal: Principal = Depends(authenticated),
    ):
        require_secure_playback_trust(request, principal)
        try:
            raw = await request.json()
        except (ValueError, UnicodeError):
            raise HTTPException(422, "Invalid TV pairing request.") from None
        if not isinstance(raw, dict) or set(raw) != {"id"} or not isinstance(raw["id"], str):
            raise HTTPException(422, "Invalid TV pairing request.")
        if not store.delete_playback_tv_pairing(raw["id"]):
            raise HTTPException(404, "Unknown TV pairing.")

    @app.get(
        API + "/playback/cloud/apps",
        dependencies=[Depends(writable)],
        tags=["Playback"],
    )
    def playback_oauth_apps():
        return store.playback_oauth_apps()

    @app.put(
        API + "/playback/cloud/apps/{provider}",
        dependencies=[Depends(writable)],
        tags=["Playback"],
    )
    def save_playback_oauth_app(provider: str, payload: dict):
        from urllib.parse import urlsplit

        if provider not in cloud_auth.supported:
            raise HTTPException(422, "Unsupported cloud provider.")
        client_id = str(payload.get("client_id") or "").strip()
        redirect = str(payload.get("redirect_url") or "").strip()
        secret = str(payload.get("client_secret") or "")
        parsed = urlsplit(redirect)
        if (
            not client_id
            or len(client_id) > 1024
            or len(secret) > 4096
            or (provider != "onedrive" or redirect)
            and (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.path != "/api/v1/playback/cloud/callback"
                or parsed.fragment
                or parsed.query
            )
        ):
            raise HTTPException(
                422,
                "A client ID is required; HTTPS callback is optional only for OneDrive device login.",
            )
        encrypted = cloud_auth.encrypt_password(secret) if secret else None
        store.set_playback_oauth_app(provider, client_id, redirect, encrypted)
        return {
            "provider": provider,
            "configured": cloud_auth.configured(provider),
            "device_configured": provider == "onedrive"
            and cloud_auth.device_configuration_error(provider) is None,
        }

    @app.get(
        API + "/playback/cloud/providers",
        dependencies=[Depends(authenticated)],
        tags=["Playback"],
    )
    def playback_cloud_providers():
        # A public (non-secret) readiness view for the web and native clients.
        # Configured providers can exist even before a playback location does.
        return [
            {
                "provider": provider,
                "configured": cloud_auth.configured(provider),
                "reason": cloud_auth.configuration_error(provider),
                "device_supported": provider == "onedrive",
                "device_configured": provider == "onedrive"
                and cloud_auth.device_configuration_error(provider) is None,
                "device_reason": cloud_auth.device_configuration_error(provider)
                if provider == "onedrive"
                else None,
                "device_client_id": cloud_auth.device_client_id(provider)
                if provider == "onedrive"
                else None,
            }
            for provider in sorted(cloud_auth.supported)
        ]

    @app.get(
        API + "/playback/cloud/status",
        dependencies=[Depends(authenticated)],
        tags=["Playback"],
    )
    async def playback_cloud_status():
        locations = [
            {
                "id": loc["id"],
                "provider": loc["kind"],
                "configured": cloud_auth.configured(loc["kind"]),
                "connected": store.playback_cloud_status(loc["id"]),
            }
            for loc in store.playback_locations()
            if loc["kind"] in cloud_auth.supported or loc["kind"] == "icloud"
        ]

        # Only add non-secret display metadata. Refresh independent accounts
        # concurrently; absence of a provider email never hides a location.
        async def with_account_email(item: dict) -> dict:
            if item["connected"] and item["provider"] in cloud_auth.supported:
                item["account_email"] = await cloud_auth.account_email(item["id"], item["provider"])
            return item

        return await asyncio.gather(*(with_account_email(item) for item in locations))

    @app.get(
        API + "/playback/cloud/{location_id}/device-credentials",
        dependencies=[Depends(writable)],
        tags=["Playback"],
    )
    def playback_cloud_device_credentials(location_id: str, response: Response):
        """Share only public-client OneDrive grants usable without a client secret."""
        location = store.playback_location(location_id)
        if not location or location["kind"] != "onedrive":
            raise HTTPException(404, "Unknown OneDrive location.")
        saved = store.playback_cloud_credentials(location_id)
        if not saved or saved["provider"] != "onedrive":
            raise HTTPException(409, "OneDrive account not connected.")
        try:
            token = json.loads(cloud_auth.decrypt_secret(saved["token_cipher"]))
        except (ValueError, TypeError, KeyError, UnicodeError):
            raise HTTPException(409, "OneDrive token is unavailable.") from None
        client_id = token.get("_hkl_client_id")
        if not client_id or not token.get("refresh_token") or not token.get("access_token"):
            raise HTTPException(
                409, "This OneDrive account uses confidential web authorization. "
                "Connect the account on the iPhone or use public device authorization."
            )
        response.headers["Cache-Control"] = "no-store"
        return {
            "id": location_id,
            "client_id": client_id,
            "access_token": token["access_token"],
            "refresh_token": token["refresh_token"],
            "expires_at": float(token.get("expires_at") or 0),
        }

    @app.put(
        API + "/playback/cloud/{location_id}/device-credentials",
        dependencies=[Depends(writable)],
        tags=["Playback"],
    )
    async def upload_playback_cloud_device_credentials(
        location_id: str, payload: dict, response: Response
    ):
        """Mirror an iOS OneDrive public-client grant without exposing secrets.

        Only the four device-flow fields are accepted: accepting client_secret
        or arbitrary OAuth fields here could mislabel a confidential grant as
        public and make subsequent refresh attempts fail without that secret.
        """
        # Deliberately disallow unknown fields, including client_secret,
        # client_assertion, grant_type and the server-only _hkl_client_id.
        if set(payload) != {"client_id", "access_token", "refresh_token", "expires_at"}:
            raise HTTPException(422, "Invalid OneDrive public-client grant.")

        client_id = payload["client_id"]
        access = payload["access_token"]
        refresh = payload["refresh_token"]
        expires = payload["expires_at"]

        def valid_token(value: object) -> bool:
            # Microsoft tokens are opaque printable ASCII without whitespace.
            return (
                isinstance(value, str)
                and 1 <= len(value) <= 16384
                and all(33 <= ord(char) <= 126 for char in value)
            )

        try:
            if not isinstance(client_id, str) or len(client_id) != 36:
                raise ValueError("invalid client ID")
            if str(UUID(client_id)) != client_id.lower():
                raise ValueError("noncanonical client ID")
            if not valid_token(access) or not valid_token(refresh):
                raise ValueError("invalid OAuth token")
            # In particular, reject bools and strings (float(True) and
            # float("123") would otherwise be silently accepted).
            if isinstance(expires, bool) or not isinstance(expires, (int, float)):
                raise ValueError("invalid expiry type")
            expiry = float(expires)
            if (
                not math.isfinite(expiry)
                or expiry < time.time() - 86400
                or expiry > time.time() + 90 * 86400
            ):
                raise ValueError("invalid expiry")
        except (ValueError, TypeError, OverflowError):
            raise HTTPException(422, "Invalid OneDrive public-client grant.") from None

        # Share the per-location lock with CloudOAuth.credentials(): a PUT
        # arriving during a rotating Microsoft refresh must not overwrite the
        # refreshed grant with the iPhone's earlier copy.
        async with cloud_auth.location_grant_lock(location_id):
            location = store.playback_location(location_id)
            if not location or location["kind"] != "onedrive":
                raise HTTPException(404, "Unknown OneDrive location.")
            saved = store.playback_cloud_credentials(location_id)
            if saved:
                if saved["provider"] != "onedrive":
                    raise HTTPException(409, "Unexpected cloud credential provider.")
                try:
                    current = json.loads(cloud_auth.decrypt_secret(saved["token_cipher"]))
                except (InvalidToken, ValueError, TypeError, UnicodeError):
                    raise HTTPException(409, "Saved OneDrive token is unreadable.") from None
                if not isinstance(current, dict):
                    raise HTTPException(409, "Saved OneDrive token is invalid.")
                # Confidential web grants do not carry _hkl_client_id and
                # must be replaceable by a real device-flow grant, even if
                # the old access token has a longer expiry.
                if current.get("_hkl_client_id"):
                    try:
                        server_expiry = float(current.get("expires_at") or 0)
                    except (TypeError, ValueError, OverflowError):
                        server_expiry = 0
                    if math.isfinite(server_expiry) and server_expiry >= expiry:
                        response.headers["Cache-Control"] = "no-store"
                        return {"id": location_id, "imported": False}

            token = {
                "access_token": access,
                "refresh_token": refresh,
                "expires_at": expiry,
                "_hkl_client_id": client_id,
            }
            encrypted = cloud_auth.encrypt_password(
                json.dumps(token, separators=(",", ":"))
            )
            store.set_playback_cloud_token(location_id, "onedrive", encrypted)
            cloud_auth._account_labels.pop(location_id, None)
        response.headers["Cache-Control"] = "no-store"
        return {"id": location_id, "imported": True}

    @app.post(
        API + "/playback/cloud/{location_id}/device/start",
        dependencies=[Depends(writable)],
        tags=["Playback"],
    )
    async def start_playback_cloud_device(location_id: str):
        location = await asyncio.to_thread(store.playback_location, location_id)
        if not location:
            raise HTTPException(404, "Unknown playback location.")
        try:
            return await cloud_auth.start_device(location_id, location["kind"])
        except CloudOAuthError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post(
        API + "/playback/cloud/{location_id}/device/poll",
        dependencies=[Depends(writable)],
        tags=["Playback"],
    )
    async def poll_playback_cloud_device(location_id: str, payload: dict):
        import re

        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{24,128}", request_id
        ):
            raise HTTPException(422, "Invalid device authorization request.")
        # Never return the Microsoft device_code, bearer or refresh token.
        return await cloud_auth.poll_device(location_id, request_id)

    @app.post(
        API + "/playback/cloud/{location_id}/authorize",
        dependencies=[Depends(writable)],
        tags=["Playback"],
    )
    def authorize_playback_cloud(location_id: str, return_to: str = "web"):
        location = store.playback_location(location_id)
        if not location:
            raise HTTPException(404, "Unknown playback location.")
        try:
            return {
                "authorization_url": cloud_auth.start(
                    location_id, location["kind"], return_to=return_to
                )
            }
        except CloudOAuthError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get(API + "/playback/cloud/callback", include_in_schema=False)
    async def playback_cloud_callback(
        state: str = "", code: str = "", error: str = "", hostname: str = ""
    ):
        from fastapi.responses import HTMLResponse, RedirectResponse

        # The iOS flow is still a server-owned OAuth transaction: the third
        # party only redirects to our HTTPS callback, never to the iPhone.
        # The final app callback carries no authorization code or access token.
        return_to = cloud_auth.pending.get(state, {}).get("return_to", "web")
        try:
            result = await cloud_auth.complete(
                state=state, code=code, error=error, hostname=hostname
            )
            if result == "ios":
                return RedirectResponse(
                    "homekodilibrary://oauth/server?result=connected",
                    status_code=302,
                    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
                )
            return HTMLResponse(
                '<!doctype html><html lang="fr"><meta charset="utf-8">'
                "<title>Compte connecté</title><body><h2>Compte connecté.</h2>"
                "<p>Cette fenêtre peut être fermée.</p>"
                "<script>if(window.opener){window.opener.postMessage("
                '{type:"homekodi-cloud-oauth",success:true},"*");'
                "window.close();}</script></body></html>",
                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
            )
        except CloudOAuthError as exc:
            import html
            import json

            # Keep the error visible: the browser must never silently close a
            # failed login. The parent receives the same safe error message.
            explanation = str(exc) or "Connexion refusée ou expirée."
            if return_to == "ios":
                from urllib.parse import urlencode

                return RedirectResponse(
                    "homekodilibrary://oauth/server?"
                    + urlencode({"result": "error", "message": explanation}),
                    status_code=302,
                    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
                )
            return HTMLResponse(
                '<!doctype html><html lang="fr"><meta charset="utf-8">'
                "<title>Connexion refusée</title><body>"
                "<h2>Connexion cloud non effectuée</h2>"
                "<p>" + html.escape(explanation) + "</p>"
                "<p>Vous pouvez fermer cette fenêtre et corriger le problème.</p>"
                "<script>if(window.opener){window.opener.postMessage("
                + json.dumps(
                    {"type": "homekodi-cloud-oauth", "success": False, "error": explanation}
                )
                + ',"*");}</script></body></html>',
                status_code=400,
                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
            )

    @app.delete(
        API + "/playback/cloud/{location_id}",
        status_code=204,
        dependencies=[Depends(writable)],
        tags=["Playback"],
    )
    def disconnect_playback_cloud(location_id: str):
        if not store.playback_location(location_id):
            raise HTTPException(404, "Unknown playback location.")
        store.delete_playback_cloud_token(location_id)

    @app.get(
        API + "/favorites",
        response_model=list[FavoriteView],
        tags=["Favorites"],
        dependencies=[Depends(authenticated)],
    )
    def favorites():
        return store.favorites()

    @app.post(
        API + "/favorites",
        status_code=204,
        tags=["Favorites"],
        dependencies=[Depends(writable)],
    )
    def change_favorite(data: FavoriteInput):
        store.set_favorite(data.kind, data.id, favorite=data.favorite)

    @app.put(
        API + "/favorites/order",
        status_code=204,
        tags=["Favorites"],
        dependencies=[Depends(writable)],
    )
    def order_favorites(data: FavoriteOrderInput):
        store.order_favorites([(item.kind, item.id) for item in data.items])

    @app.get(
        API + "/people/likes",
        response_model=list[LikedPersonView],
        tags=["Favorites"],
        dependencies=[Depends(authenticated)],
    )
    def liked_people():
        return store.liked_people()

    @app.post(
        API + "/people/likes",
        status_code=204,
        tags=["Favorites"],
        dependencies=[Depends(writable)],
    )
    def change_liked_person(data: LikedPersonInput):
        store.set_liked_person(
            data.key, name=data.name, tmdb_id=data.tmdb_id, imdb_id=data.imdb_id,
            thumbnail=data.thumbnail, liked=data.liked,
        )

    @app.get(
        API + "/lists",
        response_model=list[ListView],
        tags=["Lists"],
        dependencies=[Depends(authenticated)],
    )
    def lists():
        return store.lists()

    @app.post(
        API + "/lists",
        response_model=ListView,
        status_code=201,
        tags=["Lists"],
        dependencies=[Depends(writable)],
    )
    def create_list(data: ListInput, background_tasks: BackgroundTasks):
        result = store.save_list(data.model_dump())
        background_tasks.add_task(thumbnails.warm, result["id"])
        return result

    @app.put(
        API + "/lists/{list_id}",
        response_model=ListView,
        tags=["Lists"],
        dependencies=[Depends(writable)],
    )
    def update_list(list_id: str, data: ListInput, background_tasks: BackgroundTasks):
        result = list_error(lambda: store.save_list(data.model_dump(), list_id))
        background_tasks.add_task(thumbnails.warm, list_id)
        return result

    @app.delete(
        API + "/lists/{list_id}", status_code=204, tags=["Lists"], dependencies=[Depends(writable)]
    )
    def delete_list(list_id: str, background_tasks: BackgroundTasks):
        list_error(lambda: store.delete_list(list_id))
        background_tasks.add_task(thumbnails.delete, list_id)

    @app.get(
        API + "/lists/{list_id}/items",
        response_model=ListPage,
        tags=["Lists"],
        dependencies=[Depends(authenticated)],
    )
    def list_items(
        list_id: str,
        sort: Literal[
            "position", "title", "year", "rating", "user_rating", "date_added", "membership_added"
        ] = "position",
        order: Literal["asc", "desc"] = "asc",
        limit: int = Query(60, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ):
        return list_error(
            lambda: store.list_page(list_id, sort=sort, order=order, limit=limit, offset=offset)
        )

    @app.post(
        API + "/lists/{list_id}/items",
        status_code=204,
        tags=["Lists"],
        dependencies=[Depends(writable)],
    )
    def add_list_item(list_id: str, data: ListItemInput, background_tasks: BackgroundTasks):
        list_error(lambda: store.change_list_item(list_id, data.media_id))
        background_tasks.add_task(thumbnails.warm, list_id)

    @app.post(
        API + "/lists/{list_id}/items/bulk",
        response_model=ListBulkAddResult,
        tags=["Lists"],
        dependencies=[Depends(writable)],
    )
    def add_list_items_bulk(
        list_id: str, data: ListBulkAddInput, background_tasks: BackgroundTasks
    ):
        result = list_error(lambda: store.add_list_items(list_id, data.media_ids))
        if result["added"]:
            background_tasks.add_task(thumbnails.warm, list_id)
        return result

    @app.delete(
        API + "/lists/{list_id}/items/{media_id}",
        status_code=204,
        tags=["Lists"],
        dependencies=[Depends(writable)],
    )
    def remove_list_item(list_id: str, media_id: str, background_tasks: BackgroundTasks):
        list_error(lambda: store.change_list_item(list_id, media_id, remove=True))
        background_tasks.add_task(thumbnails.warm, list_id)

    @app.put(
        API + "/lists/{list_id}/order",
        status_code=204,
        tags=["Lists"],
        dependencies=[Depends(writable)],
    )
    def order_list(list_id: str, data: ListOrderInput, background_tasks: BackgroundTasks):
        list_error(lambda: store.reorder_list(list_id, data.media_ids, data.revision))
        background_tasks.add_task(thumbnails.warm, list_id)

    @app.get(
        API + "/lists/{list_id}/thumbnails/{revision}.png",
        tags=["Lists"],
        dependencies=[Depends(authenticated)],
        responses={200: {"content": {"image/png": {}}}},
    )
    @app.get(
        API + "/lists/{list_id}/thumbnails/{revision}.jpg",
        tags=["Lists"],
        dependencies=[Depends(authenticated)],
        responses={200: {"content": {"image/png": {}}}},
    )
    async def list_thumbnail(list_id: str, revision: int):
        # Revisioned immutable URL prevents obsolete covers in browsers and
        # iOS NSCache. Old URLs are not recomputed after a list changes.
        source = await asyncio.to_thread(store.list_thumbnail_input, list_id)
        if source is None or source["revision"] != revision:
            raise HTTPException(404, "Unknown list thumbnail revision.")
        data = await thumbnails.ensure(list_id, revision)
        if data is None:
            raise HTTPException(404, "List thumbnail changed while loading.")
        return Response(data, media_type="image/png")

    @app.get(
        API + "/media/{media_id}/artwork/{aspect}",
        tags=["Catalogue"],
        dependencies=[Depends(authenticated)],
        responses={200: {"content": {"image/jpeg": {}, "image/png": {}, "image/webp": {}}}},
    )
    async def media_artwork(media_id: str, aspect: Literal["poster", "fanart"],
                            request: Request):
        candidates = await asyncio.to_thread(store.artwork, media_id, aspect)
        try:
            data, content_type = await app.state.artwork.get(candidates)
        except ArtworkError as exc:
            if aspect != "poster":
                raise HTTPException(404, str(exc)) from exc
            repaired = await recover_poster_on_demand(
                media_id, broken_source=bool(candidates)
            )
            if not repaired:
                raise HTTPException(404, str(exc)) from exc
            data, content_type = repaired
        # The validator is derived from the actual image bytes. When its
        # reference is updated without changing the media ID, clients still
        # receive the new content instead of a stale unconditional 200.
        etag = '"' + hashlib.sha256(data).hexdigest() + '"'
        if etag in request.headers.get("if-none-match", "").split(","):
            return Response(status_code=304, headers={"ETag": etag})
        return Response(data, media_type=content_type, headers={"ETag": etag})

    @app.post(
        API + "/connections/mariadb/databases",
        response_model=MariaDBDatabasesResult,
        tags=["Connections"],
        dependencies=[Depends(writable)],
    )
    async def discover_mariadb_databases(data: MariaDBConnectionInput):
        """List only visible Kodi video schemas; never persist entered credentials."""
        config = unsecret(data)["config"]
        if data.source_id:
            existing = await asyncio.to_thread(store.source, data.source_id, private=True)
            if not existing or existing["type"] != "kodi":
                raise HTTPException(404, "Unknown Kodi MariaDB source.")
            if config.get("password") is None:
                config["password"] = existing["config"].get("password", "")
        config["password"] = config.get("password") or ""
        try:
            return await asyncio.to_thread(KodiConnector(config).discover_databases)
        except ConnectorError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.post(
        API + "/connections/mariadb/test",
        response_model=ConnectionResult,
        tags=["Connections"],
        dependencies=[Depends(writable)],
    )
    async def test_mariadb(data: MariaDBConnectionInput):
        config = unsecret(data)["config"]
        if data.source_id:
            existing = await asyncio.to_thread(store.source, data.source_id, private=True)
            if not existing or existing["type"] != "kodi":
                raise HTTPException(404, "Unknown Kodi MariaDB source.")
            if config.get("password") is None:
                config["password"] = existing["config"].get("password", "")
        config["password"] = config.get("password") or ""
        try:
            result = await asyncio.to_thread(KodiConnector(config).probe)
        except ConnectorError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {
            "kind": "mariadb",
            "message": f"Connexion MariaDB réussie : {result['database']}, accès en lecture vérifié.",
            **result,
        }

    @app.post(
        API + "/connections/kodi/test",
        response_model=ConnectionResult,
        tags=["Connections"],
        dependencies=[Depends(writable)],
    )
    async def test_kodi(data: KodiConnectionInput):
        config = unsecret(data)
        if data.player_id:
            existing = await asyncio.to_thread(store.player, data.player_id)
            if not existing:
                raise HTTPException(404, "Unknown Kodi player.")
            if config.get("password") is None:
                config["password"] = existing["config"].get("password", "")
        config["password"] = config.get("password") or ""
        try:
            result = await probe_player(config)
        except ConnectorError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {
            "kind": "kodi",
            "message": "Connexion Kodi réussie : API HTTP et contrôle de lecture vérifiés.",
            **result,
        }

    @app.get(
        API + "/sources",
        response_model=list[SourceView],
        tags=["Sources"],
        dependencies=[Depends(authenticated)],
    )
    def sources():
        return store.sources()

    @app.post(
        API + "/connections/tmdb/test",
        response_model=ConnectionResult,
        tags=["Connections"],
        dependencies=[Depends(writable)],
    )
    async def test_tmdb():
        if not settings.tmdb_api_token.strip():
            raise HTTPException(
                422, "Renseignez TMDB_API_TOKEN dans .env puis recréez le conteneur."
            )
        try:
            await probe_tmdb(settings.tmdb_api_token)
        except ConnectorError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {
            "kind": "tmdb",
            "message": "Connexion TMDB réussie : accès à l'API vérifié. Ouvrez une fiche pour récupérer le casting et les bandes-annonces disponibles.",
        }

    @app.post(
        API + "/sources",
        response_model=SourceView,
        status_code=201,
        tags=["Sources"],
        dependencies=[Depends(writable)],
    )
    def create_source(data: SourceInput):
        # The primary source can be Kodi JSON-RPC only. MariaDB is optional.
        if data.type == "kodi" and bool(data.config.host) != bool(data.config.username):
            raise HTTPException(422, "MariaDB fallback requires both host and username.")
        if (
            data.type == "kodi"
            and data.config.mariadb_write_enabled
            and (not data.config.host or not data.config.username)
        ):
            raise HTTPException(
                422, "MariaDB write fallback requires a host and username."
            )
        # An empty database intentionally selects the newest visible
        # MyVideos schema in both read and write mode. The SQL writer
        # verifies the record identity before any UPDATE.
        return store.save_source(unsecret(data))

    @app.put(
        API + "/sources/{source_id}",
        response_model=SourceView,
        tags=["Sources"],
        dependencies=[Depends(writable)],
    )
    def update_source(source_id: str, data: SourceInput, background_tasks: BackgroundTasks):
        if source_id in sync.active:
            raise HTTPException(409, "Wait for this source's current job before editing it.")
        previous = store.source(source_id, private=True)
        if not previous:
            raise HTTPException(404, "Unknown source.")
        if data.type == "kodi" and bool(data.config.host) != bool(data.config.username):
            raise HTTPException(422, "MariaDB fallback requires both host and username.")
        if (
            data.type == "kodi"
            and data.config.mariadb_write_enabled
            and (not data.config.host or not data.config.username)
        ):
            raise HTTPException(
                422, "MariaDB write fallback requires a host and username."
            )
        # An empty database intentionally selects the newest visible
        # MyVideos schema in both read and write mode. The SQL writer
        # verifies the record identity before any UPDATE.
        try:
            saved = store.save_source(unsecret(data), source_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        # A pending edit produced before SQL fallback was enabled cannot be
        # sent again via an idempotent PATCH. Re-evaluate it against the newly
        # configured *server-side* source credentials without any iOS secrets.
        if data.type == "kodi" and data.config.mariadb_write_enabled:
            old_config = previous.get("config") or {}
            new_config = store.source(source_id, private=True)["config"]
            fields = ("mariadb_write_enabled", "host", "port", "username",
                      "password", "database", "tls", "ca_file")
            if any(old_config.get(key) != new_config.get(key) for key in fields):
                background_tasks.add_task(retry_pending_source_writebacks, source_id)
        return saved

    @app.post(
        API + "/sources/{source_id}/convert-to-internal",
        tags=["Sources"],
        dependencies=[Depends(writable)],
    )
    async def convert_source_to_internal(source_id: str, data: SourceConversionInput):
        if source_id in sync.active:
            raise HTTPException(409, "Wait for this source's current job.")
        try:
            result = await asyncio.to_thread(
                store.convert_source_to_internal, source_id, data.remove_source
            )
        except KeyError as exc:
            raise HTTPException(404, "Unknown source.") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        start_ai_index()
        return result

    @app.delete(
        API + "/sources/{source_id}",
        status_code=204,
        tags=["Sources"],
        dependencies=[Depends(writable)],
    )
    def delete_source(source_id: str):
        if source_id == "internal":
            raise HTTPException(409, "The built-in internal catalogue source cannot be removed.")
        if source_id in sync.active:
            raise HTTPException(409, "Wait for this source's current job before removing it.")
        if not store.source(source_id):
            raise HTTPException(404, "Unknown source.")
        store.delete_source(source_id)
        # Remove deleted catalogue works from the semantic index asynchronously.
        start_ai_index()

    @app.post(
        API + "/sources/sync-stale",
        response_model=list[JobView],
        status_code=202,
        tags=["Sources"],
        dependencies=[Depends(authenticated)],
    )
    async def synchronize_stale_on_open():
        """Refresh MariaDB snapshots on client open if older than 24 hours.

        This endpoint never invokes Kodi's video scan; the server alone
        decides whether any enabled SQL source is stale.
        """
        return await sync.sync_stale_on_open()

    @app.post(
        API + "/sources/{source_id}/sync",
        response_model=JobView,
        status_code=202,
        tags=["Sources"],
        dependencies=[Depends(writable)],
    )
    async def synchronize(source_id: str, mariadb_only: bool = False):
        """Refresh metadata; optionally use MariaDB without touching Kodi."""
        if not await asyncio.to_thread(store.source, source_id):
            raise HTTPException(404, "Unknown source.")
        try:
            return await sync.submit(source_id, mariadb_only=mariadb_only)
        except BusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get(
        API + "/sources/{source_id}/kodi-identities",
        tags=["Sources"],
        dependencies=[Depends(authenticated)],
    )
    def kodi_source_identities(source_id: str):
        """Lightweight Kodi identity index used by paired iOS publication."""
        source = store.source(source_id)
        if not source or source.get("type") != "kodi":
            raise HTTPException(404, "Unknown Kodi source.")
        return {"items": store.kodi_source_identities(source_id)}

    @app.post(
        API + "/sources/scan-all",
        response_model=list[JobView],
        status_code=202,
        tags=["Sources"],
        dependencies=[Depends(writable)],
    )
    async def scan_all_kodi_players():
        """Scan every configured remote Kodi instance, once per SQL source."""
        players = await asyncio.to_thread(store.players)
        sources = await asyncio.to_thread(store.sources)
        available = {s["id"] for s in sources if s["type"] == "kodi" and s["enabled"]}
        grouped: dict[str, list[str]] = {}
        for player in players:
            if player["source_id"] in available:
                grouped.setdefault(player["source_id"], []).append(player["id"])
        if not grouped:
            raise HTTPException(422, "Configure at least one Kodi instance on an enabled source.")
        if any(sid in sync.active for sid in grouped):
            raise HTTPException(409, "A Kodi source is already synchronizing. Retry later.")
        jobs = []
        for source_id, ids in grouped.items():
            private_players = [
                await asyncio.to_thread(store.player, player_id) for player_id in ids
            ]
            try:
                jobs.append(await sync.submit_scans(source_id, private_players))
            except BusyError as exc:
                raise HTTPException(409, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        return jobs

    @app.post(
        API + "/sources/{source_id}/scan",
        response_model=JobView,
        status_code=202,
        tags=["Sources"],
        dependencies=[Depends(writable)],
    )
    async def scan_kodi_source(
        source_id: str, player_id: str | None = None,
        all_players: bool = False, mariadb_only: bool = False,
    ):
        source = await asyncio.to_thread(store.source, source_id)
        if not source:
            raise HTTPException(404, "Unknown source.")
        if source["type"] != "kodi":
            raise HTTPException(422, "Only Kodi sources can be scanned.")
        if player_id and all_players:
            raise HTTPException(422, "Choose one Kodi player or all players, not both.")
        if player_id:
            player = await asyncio.to_thread(store.player, player_id)
            if not player or player["source_id"] != source_id:
                raise HTTPException(422, "Kodi player is not associated with the selected source.")
            players = [player]
        else:
            candidates = await asyncio.to_thread(store.players)
            chosen = [p for p in candidates if p["source_id"] == source_id]
            if not chosen:
                raise HTTPException(422, "Configure a Kodi JSON-RPC player for this source.")
            players = [
                await asyncio.to_thread(store.player, p["id"])
                for p in (chosen if all_players else chosen[:1])
            ]
        try:
            return await sync.submit_scans(source_id, players, mariadb_only=mariadb_only)
        except BusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post(
        API + "/sources/{source_id}/clean",
        response_model=JobView,
        status_code=202,
        tags=["Sources"],
        dependencies=[Depends(writable)],
    )
    async def clean_kodi_source(source_id: str, player_id: str | None = None):
        source = await asyncio.to_thread(store.source, source_id)
        if not source:
            raise HTTPException(404, "Unknown source.")
        if source["type"] != "kodi":
            raise HTTPException(422, "Only Kodi sources can be cleaned.")
        if player_id:
            player = await asyncio.to_thread(store.player, player_id)
            if not player or player["source_id"] != source_id:
                raise HTTPException(422, "Kodi player is not associated with the selected source.")
        else:
            candidates = await asyncio.to_thread(store.players)
            chosen = next((p for p in candidates if p["source_id"] == source_id), None)
            if chosen is None:
                raise HTTPException(422, "Configure a Kodi JSON-RPC player for this source.")
            player = await asyncio.to_thread(store.player, chosen["id"])
        try:
            return await sync.submit_clean(source_id, player)
        except BusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get(
        API + "/sources/{source_id}/writeback",
        tags=["Sources"],
        dependencies=[Depends(authenticated)],
    )
    def source_writeback_history(source_id: str, limit: int = Query(default=50, ge=1, le=200)):
        if not store.source(source_id):
            raise HTTPException(404, "Unknown source.")
        return store.writeback_history(source_id=source_id, limit=limit)

    @app.put(
        API + "/imports/device-collection/{source_id}",
        tags=["Imports"],
        dependencies=[Depends(writable)],
    )
    async def publish_device_collection(source_id: UUID, request: Request):
        # Only normalized, already imported device records are accepted here.
        # Restrict the size before parsing; do not invoke a third-party parser,
        # fetch remote artwork, or write back to the original provider.
        chunks, length = [], 0
        async for chunk in request.stream():
            length += len(chunk)
            if length > max(settings.max_import_bytes * 4, 80 * 1024 * 1024):
                raise HTTPException(413, "Device collection exceeds the synchronization limit.")
            chunks.append(chunk)
        try:
            data = DeviceCollectionSnapshot.model_validate_json(b"".join(chunks))
        except ValueError as exc:
            raise HTTPException(422, "Invalid device collection snapshot.") from exc
        keys = [item.external_key for item in (data.records or [])]
        if len(set(keys)) != len(keys):
            raise HTTPException(422, "Duplicate edition identifiers.")
        sid = str(source_id).lower()
        # Preserve the spelling of existing UUIDs if an older client supplied it.
        raw_id = request.url.path.rsplit("/", 1)[-1]
        if raw_id != sid and await asyncio.to_thread(store.source, raw_id):
            sid = raw_id
        if sid in sync.active:
            raise HTTPException(409, "A source job is already running.")
        records = []
        for item in (data.records or []):
            payload = item.model_dump()
            identifiers = payload["identifiers"]
            if any(
                key not in {"imdb", "tmdb"} or
                (key == "imdb" and not (value.startswith("tt") and value[2:].isdigit())) or
                (key == "tmdb" and not value.isdigit())
                for key, value in identifiers.items()
            ):
                raise HTTPException(422, "Invalid media identifier.")
            records.append(Record(**payload))
        try:
            sync.active.add(sid)
            try:
                result = await asyncio.to_thread(
                    store.apply_device_collection, sid, data.name, data.type, data.enabled,
                    records if data.records is not None else None
                )
                if result.get("rebuilt_works") and sync.on_catalog_changed:
                    try:
                        sync.on_catalog_changed()
                    except Exception:
                        logging.exception("Failed to schedule semantic indexing")
                return result
            finally:
                sync.active.discard(sid)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post(
        API + "/imports/clz",
        response_model=JobView,
        status_code=202,
        tags=["Imports"],
        dependencies=[Depends(writable)],
    )
    @app.post(
        API + "/imports/mymovies",
        response_model=JobView,
        status_code=202,
        tags=["Imports"],
        dependencies=[Depends(writable)],
    )
    @app.post(
        API + "/imports/filmotech",
        response_model=JobView,
        status_code=202,
        tags=["Imports"],
        dependencies=[Depends(writable)],
    )
    @app.post(API + "/imports/icollect", response_model=JobView, status_code=202,
              tags=["Imports"], dependencies=[Depends(writable)])
    @app.post(API + "/imports/bluraycom", response_model=JobView, status_code=202,
              tags=["Imports"], dependencies=[Depends(writable)])
    @app.post(API + "/imports/moviebuddy", response_model=JobView, status_code=202,
              tags=["Imports"], dependencies=[Depends(writable)])
    @app.post(API + "/imports/dvdprofiler", response_model=JobView, status_code=202,
              tags=["Imports"], dependencies=[Depends(writable)])
    @app.post(API + "/imports/letterboxd", response_model=JobView, status_code=202,
              tags=["Imports"], dependencies=[Depends(writable)])
    @app.post(API + "/imports/imdb", response_model=JobView, status_code=202,
              tags=["Imports"], dependencies=[Depends(writable)])
    async def import_collection(
        request: Request,
        file: UploadFile = File(...),
        source_id: str = Form(...),
    ):
        collection_type = request.url.path.rsplit("/", 1)[-1]
        source = await asyncio.to_thread(store.source, source_id)
        if not source:
            raise HTTPException(404, "Unknown source.")
        if source["type"] != collection_type:
            raise HTTPException(422, "The export type must match the selected collection source.")
        filename = file.filename or ""
        chunks, length = [], 0
        while chunk := await file.read(65536):
            length += len(chunk)
            if length > settings.max_import_bytes:
                await file.close()
                raise HTTPException(413, "The collection export exceeds the 20 MiB import limit.")
            chunks.append(chunk)
        await file.close()
        if not length:
            raise HTTPException(422, "Upload a non-empty collection file.")
        try:
            return await sync.submit(source_id, b"".join(chunks), filename=filename)
        except BusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get(
        API + "/jobs",
        response_model=list[JobView],
        tags=["Imports"],
        dependencies=[Depends(authenticated)],
    )
    def recent_jobs():
        """Expose background and manual jobs to native/web progress indicators."""
        return store.jobs()

    @app.get(
        API + "/jobs/{job_id}",
        response_model=JobView,
        tags=["Imports"],
        dependencies=[Depends(authenticated)],
    )
    def job(job_id: str):
        if value := store.job(job_id):
            return value
        raise HTTPException(404, "Unknown import job.")

    @app.get(
        API + "/players",
        response_model=list[PlayerView],
        tags=["Players"],
        dependencies=[Depends(authenticated)],
    )
    def players():
        return store.players()

    def validate_player(data: PlayerInput):
        source = store.source(data.source_id)
        if not source or source["type"] != "kodi":
            raise HTTPException(
                422, "Associate this Kodi instance with an existing Kodi library source."
            )
        if any(c in data.host for c in ("/", "@", "?", "#")):
            raise HTTPException(422, "Enter a Kodi hostname, not a URL.")

    @app.get(
        API + "/players/{player_id}/device-credentials",
        tags=["Players"],
        dependencies=[Depends(authenticated)],
        include_in_schema=False,
    )
    def kodi_device_credentials(
        player_id: str, response: Response, principal: Principal = Depends(authenticated)
    ):
        """Explicit admin-only credential sync for paired native clients.

        The ordinary GET /players API deliberately excludes passwords. This
        separate endpoint must never be cached, included in backups, logged,
        or exposed to read-only devices. Use HTTPS for remote/LAN transport.
        """
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        if principal.role != "admin":
            raise HTTPException(403, "Kodi credentials require administrator access.")
        player = store.player(player_id)
        if not player:
            raise HTTPException(404, "Unknown Kodi player.")
        configuration = player["config"]
        password = str(configuration.get("password") or "")
        return {
            "player_id": player_id,
            "username": str(configuration.get("username") or ""),
            "password": password,
            "revision": secret_revision(password),
        }

    async def replace_device_password(
        table: Literal["players", "sources"], row_id: str, request: Request,
        response: Response, principal: Principal,
    ) -> dict:
        """Push a password edited on a paired device (local-first sync)."""
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        if principal.role != "admin":
            raise HTTPException(403, "Device credentials require administrator access.")
        try:
            raw = await request.json()
            expected = expected_revision(raw)
        except (ValueError, UnicodeError):
            raise HTTPException(422, "Invalid credential request.") from None
        password = raw.get("password") if isinstance(raw, dict) else None
        if expected is None or not isinstance(password, str) or len(password) > 1024:
            raise HTTPException(422, "Invalid credential request.")
        if table == "sources":
            source = store.source(row_id)
            if not source or source["type"] != "kodi":
                raise HTTPException(404, "Unknown Kodi MariaDB source.")
        try:
            revision = store.replace_config_secret(table, row_id, expected, password)
        except KeyError:
            raise HTTPException(404, "Unknown Kodi player.") from None
        except RuntimeError:
            raise HTTPException(409, "The password changed on the server; synchronize again.") from None
        return {"revision": revision}

    @app.put(
        API + "/players/{player_id}/device-credentials",
        tags=["Players"],
        include_in_schema=False,
    )
    async def replace_kodi_device_credentials(
        player_id: str, request: Request, response: Response,
        principal: Principal = Depends(authenticated),
    ):
        return await replace_device_password("players", player_id, request, response, principal)

    @app.get(
        API + "/sources/{source_id}/device-credentials",
        tags=["Sources"],
        dependencies=[Depends(authenticated)],
        include_in_schema=False,
    )
    def kodi_mariadb_device_credentials(
        source_id: str, response: Response, principal: Principal = Depends(authenticated)
    ):
        """Admin-only MariaDB password sync, like the Kodi player credentials.

        Lets a paired iPhone/iPad read MyVideos directly (standalone fallback,
        Kodi playback state) while this server is unreachable. Never cached.
        """
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        if principal.role != "admin":
            raise HTTPException(403, "MariaDB credentials require administrator access.")
        source = store.source(source_id, private=True)
        if not source or source["type"] != "kodi":
            raise HTTPException(404, "Unknown Kodi MariaDB source.")
        configuration = source["config"]
        password = str(configuration.get("password") or "")
        return {
            "source_id": source_id,
            "username": str(configuration.get("username") or ""),
            "password": password,
            "revision": secret_revision(password),
        }

    @app.put(
        API + "/sources/{source_id}/device-credentials",
        tags=["Sources"],
        include_in_schema=False,
    )
    async def replace_kodi_mariadb_device_credentials(
        source_id: str, request: Request, response: Response,
        principal: Principal = Depends(authenticated),
    ):
        return await replace_device_password("sources", source_id, request, response, principal)

    @app.post(
        API + "/players",
        response_model=PlayerView,
        status_code=201,
        tags=["Players"],
        dependencies=[Depends(writable)],
    )
    def create_player(data: PlayerInput):
        validate_player(data)
        return store.save_player(unsecret(data))

    @app.put(
        API + "/players/{player_id}",
        response_model=PlayerView,
        tags=["Players"],
        dependencies=[Depends(writable)],
    )
    def update_player(player_id: str, data: PlayerInput):
        if not store.player(player_id):
            raise HTTPException(404, "Unknown player.")
        validate_player(data)
        return store.save_player(unsecret(data), player_id)

    @app.delete(
        API + "/players/{player_id}",
        status_code=204,
        tags=["Players"],
        dependencies=[Depends(writable)],
    )
    def delete_player(player_id: str):
        if not store.player(player_id):
            raise HTTPException(404, "Unknown player.")
        store.delete_player(player_id)

    @app.post(
        API + "/players/{player_id}/play",
        response_model=PlayResult,
        tags=["Players"],
        dependencies=[Depends(writable)],
    )
    async def play_media(player_id: str, data: PlayInput):
        player = await asyncio.to_thread(store.player, player_id)
        detail = await asyncio.to_thread(store.detail, data.media_id)
        if not player or not detail:
            raise HTTPException(404, "Unknown player or media.")
        try:
            return await play(player, detail, data.edition_id, data.resume)
        except ConnectorError as exc:
            raise HTTPException(502, str(exc)) from exc

    # Music library: artists, albums (physical and digital editions), tracks.
    from .music_api import router as music_router

    app.include_router(music_router)

    # Local-first video/music recent playback state, replicated after reconnect.
    from .playback_history import router as playback_history_router

    app.include_router(playback_history_router)

    # Remote-control API and authenticated Kodi notification relay.
    from .remote import router as remote_router

    app.include_router(remote_router)

    # Kodi credentials remain on this server; native players receive only
    # an expiring HTTP byte-range streaming ticket.
    from .local_stream import router as local_stream_router

    app.include_router(local_stream_router)

    return app
