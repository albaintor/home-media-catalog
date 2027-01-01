"""Version the mobile data model independently of the REST route and server release.

Contract 1 describes the DTOs shipped by Home Media Catalog 1.0. Additive API
changes do not require a new contract. A breaking change must increment the
contract, keep /api/v1/status and /api/v1/discovery readable by older clients,
and increase MIN_MOBILE_CONTRACT only when compatibility has actually ended.

For a migration window, support several contracts (min <= max); otherwise
force the app to show an update-required screen before reading the catalogue.
"""

# Public schema/DTO revision, independent of the backwards-compatibility
# contract negotiated by iOS. Increment on every data-model change; the
# server's version identifier includes the model revision automatically.
# Model 17: dated personal watched marks (personal.watched_at) superseded by
# newer Kodi playback, Kodi resume points taking precedence over play counts,
# and admin-only MariaDB device credentials for paired clients.
# Model 18: persisted manual collection member positions and revisioned ordering.
# Model 19: two-way, revisioned device secret sync (TMDB replace/remove,
# Streaming Availability key, Kodi and MariaDB passwords pushed from iOS).
# Model 20: revisioned protocol-independent playback fallback configuration.
# Model 21: encrypted revisioned Synology trusted-device synchronization.
# Model 22: encrypted Apple TV and Android TV protocol pairing synchronization.
# Model 23: iOS personal-state journal replay is replication-only; the server
# must not duplicate the device-owned Kodi/MariaDB writeback.
# Model 24: manual date added / date modified in PATCH /media/{id}/metadata.
# Model 25: physical edition audio layouts are accepted and persisted in
# edition_details.audio_layouts alongside the per-track channel values.
# Model 26: liked people (GET/POST /people/likes), synchronized with iOS.
DATA_MODEL_VERSION = 26

# Contract 2 requires the bounded rich-detail batch endpoint used by iOS.
# Keep contract 1 available for older installed app versions.
MIN_MOBILE_CONTRACT = 1
# Contract 3 adds offline TMDB metadata publication and provider-key-scoped
# Retry-After coordination. Previous clients remain supported.
# Contract 4 adds advanced metadata and per-edition HDR overrides, custom
# posters, manual catalogue editing and external collection conversion.
# Contract 5 supports deleting custom poster overrides.
# Contract 6 adds per-edition video/audio format overrides
# (PATCH /media/{id}/editions/{edition_id}/formats).
# Contract 7 introduces per-installation streaming discovery and revisioned state
# sync. Contract 6 clients remain supported; only clients requesting the new
# streaming functionality require contract 7.
# Contract 8 adds title-specific provider opening and persisted TMDB backdrops
# for streaming additions. Contract 7 clients remain supported.
# Contract 9 adds stream-source memberships to media DTOs and persistent
# reference-only TV episodes with watch status. Older clients remain supported.
# Contract 10 identifies the post-2.7 Streaming/mobile model and requires the
# incremental artwork synchronization and personal rating/watch parity changes
# introduced after the published 2.7 client. Keep contracts 1–9 available so
# existing released clients remain compatible with this updated NAS.
# Contract 11 adds season-aware episode snapshots, aired-episode inventories,
# reverse synchronization of canonical personal edits, and legacy retrofitting.
# Older clients remain supported while they use the pre-11 watch-status behavior.
# Contract 12 distinguishes canonical Streaming-edition provenance from the
# optional list of active streaming providers, allowing iPhone-authored notes,
# watched state and collection/list membership without a heart/provider.
# Contract 11 and older clients remain supported.
MAX_MOBILE_CONTRACT = 12


def mobile_compatibility() -> dict[str, int]:
    if MIN_MOBILE_CONTRACT < 1 or MAX_MOBILE_CONTRACT < MIN_MOBILE_CONTRACT:
        raise ValueError("Invalid server/mobile API contract range")
    return {"min_contract": MIN_MOBILE_CONTRACT, "max_contract": MAX_MOBILE_CONTRACT}
