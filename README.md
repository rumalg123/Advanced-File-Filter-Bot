# Advanced File Filter Bot

An asynchronous Telegram file indexing, search, and delivery bot built on [wzgram](https://wzgram.rj1.dev/), MongoDB, Redis, and aiohttp.

The bot can index media from Telegram channels, search it with typo-tolerant matching, deliver single files or batches, enforce subscriptions and quotas, run group auto-filters, and provide personalized recommendations. It also includes optional, independently gated features such as saved-search alerts, favorites, advanced search, reports, request tracking, and a content dashboard.

> **Live deployment guarantee:** every newly added feature in `FEATURE_ROADMAP.md` defaults to `false`. Deploying the code does not enable those flows by itself. Enable one flag at a time, restart, and smoke-test it before enabling the next.

## Contents

- [What the bot does](#what-the-bot-does)
- [Architecture](#architecture)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Docker deployment](#docker-deployment)
- [Production deployment](#production-deployment)
- [Configuration model](#configuration-model)
- [Environment variable reference](#environment-variable-reference)
- [Feature rollout flags](#feature-rollout-flags)
- [Commands](#commands)
- [Search behavior](#search-behavior)
- [Data and cache ownership](#data-and-cache-ownership)
- [Operations](#operations)
- [Testing](#testing)
- [Safe live rollout](#safe-live-rollout)
- [Troubleshooting](#troubleshooting)
- [Repository map](#repository-map)

## What the bot does

### Search and delivery

- Searches indexed Telegram media by file name and, when enabled, caption.
- Uses normalized, fuzzy, and typo-tolerant matching with paginated results.
- Supports private-chat, group, callback-pagination, and inline-query search.
- Understands common season, episode, and resolution patterns in file names.
- Suggests similar historical queries when a private search returns no files.
- Sends individual files or all files on a page with atomic quota reservation.
- Formats captions consistently and schedules configured auto-deletion.

### Indexing and file storage

- Auto-indexes configured source channels.
- Supports manual range indexing and configurable message skipping.
- Uses bounded main and overflow queues to apply backpressure.
- Performs batch duplicate checks before writes.
- Extracts media type, size, MIME type, resolution, season, and episode metadata.
- Creates shareable single-file, protected, batch, and premium-only deep links.

### Access control

- Supports free and premium access policies.
- Uses atomic daily quota counters so concurrent file callbacks cannot overspend a limit.
- Supports force subscription to a channel and multiple groups.
- Supports additional authorized users, bans, request limits, warnings, and auto-ban behavior.
- Restricts sensitive operations to configured administrators; `/bsetting` and `/shell` are primary-admin-only.

Configured bot admins and the explicit owner retain their ban, subscription and
quota exemptions. Ordinary-user ban checks read MongoDB directly, so an old
Redis profile cannot override a ban or prevent recovery after unban. A failed
authorization read returns a retry response. Bans still apply when premium is
disabled or the ordinary user has premium access. Unbanning resets request-abuse
counters while preserving premium grants and consumed download quota.

Content alerts and broadcasts skip banned ordinary users. Bulk deliveries check
status before each remaining file and refund definitely unsent reserved quota.
Files already delivered, already issued inline results and Telegram requests
already in flight cannot be retroactively revoked. Fresh normal-user inline
queries use zero result-cache time so they can check current status.

### Filters and group connections

- Lets group admins create text/media auto-filters.
- Supports private management of a connected group.
- Matches exact filter keywords first and can provide fuzzy suggestions during management.
- Can disable the entire filter/connection subsystem with `DISABLE_FILTER=true`.

### Recommendations and search history

- Tracks user and global search history in Redis sorted sets.
- Learns bidirectional query co-occurrence from consecutive searches.
- Learns file co-occurrence from result pages and successful clicks.
- Produces similar queries, history-based file suggestions, and trending suggestions.
- Falls back to RapidFuzz similarity when co-occurrence data is sparse.
- Invalidates a user's cached recommendations when new signals or feedback arrive.

### Scaling and operations

- Runs with a single MongoDB or distributes media across multiple MongoDB databases.
- Searches healthy media databases concurrently, then merges, sorts, and paginates results.
- Uses per-database circuit breakers and optional automatic write-database switching.
- Uses Redis for cache, sessions, atomic rate limiting, search history, and recommendation state.
- Exposes health and performance endpoints through aiohttp.
- Includes cache, database, broadcast, performance, log, update, and maintenance tooling.
- Tracks handlers and background tasks for graceful shutdown.

### Optional additive features

The following capabilities are implemented but disabled by default:

- Saved searches with deduplicated new-file alerts.
- Favorites and named collections with create, open, rename, clear, delete, and
  per-file membership controls.
- Structured advanced-search filters.
- User-manageable recommendation “more like this” and “less like this” feedback.
- File reports and an admin resolution queue.
- Search autocomplete from user/global history.
- Conservative grouping of likely quality/encode variants.
- Persistent content-request tracking.
- Recently delivered file history.
- Human-readable recommendation explanations.
- Admin content-health and zero-result dashboard.

Multilingual/semantic search is intentionally not included. The optional `lang:` advanced filter only matches a language token already present in indexed file names or captions.

## Architecture

The runtime follows a handler → service → repository structure:

```text
Telegram update
    -> wzgram client and handlers
    -> domain services
    -> cache-aware repositories
    -> MongoDB / Redis
```

- `bot.py` validates configuration, creates connection pools, synchronizes database-backed settings, wires dependencies, starts the Telegram client, registers handlers, and starts the HTTP server.
- `handlers/` owns Telegram commands, messages, callbacks, inline queries, and indexing events.
- `core/services/` owns business workflows such as access checks, indexing, recommendations, file-store links, broadcasts, and maintenance.
- `repositories/` owns persistence and cache invalidation.
- `core/database/` owns MongoDB pools, indexes, multi-database routing, retry behavior, and circuit breakers.
- `core/cache/` owns Redis serialization, TTLs, monitoring, key generation, and invalidation.
- `core/session/` owns expiring interaction sessions.

See the code-derived [architecture diagrams](docs/architecture/diagrams.md) for system context, startup, search, delivery, indexing, recommendations, cache, settings, multi-database, data-model, and deployment views.

PH-006 search diagnostics: [read-only MongoDB EXPLAIN profiler and latency baseline guide](docs/SEARCH_PERFORMANCE_BASELINE.md). The existing `/metrics` response adds `metrics.media_search` with per-process cache hit/miss counts and approximate p50/p95/p99 latency buckets. This does not change search semantics or create new production indexes.

PH-008 release safety: the [CI/CD release gates and required branch checks guide](docs/CI_CD_RELEASE_GATES.md) documents the full Python/MongoDB/Redis suite, Docker build preflight, SHA-pinned GitHub Actions, and staging-only deployment approval. The PR checklist is at [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md).

PH-010 Redis security: [optional file-backed Redis ACL authentication and staging cutover guide](docs/REDIS_ACCESS_SECURITY.md). This uses an opt-in [Compose overlay](docker-compose.redis-auth.yml) and independent secret files for cache/state Redis; the existing unauthenticated Redis default is unchanged.

PH-011 search-cache consistency: [atomic Redis generations, bounded search retry and staging verification guide](docs/SEARCH_CACHE_GENERATION.md). Missing/malformed Redis counters never default to `v1`, and concurrent invalidations trigger bounded search retries.

PH-012 staging and recovery: [isolated staging deployment and Atlas/Redis backup-restore rehearsal](docs/STAGING_AND_RECOVERY.md), [evidence template](docs/RECOVERY_EVIDENCE_TEMPLATE.md), and a [separate staging Compose project](docker-compose.staging.yml) that requires dedicated Telegram, MongoDB and Redis resources. The host preflight is offline; no production environment was accessed.

PH-013 health checks: [cheap liveness, bounded dependency readiness and on-demand diagnostic behavior](docs/HEALTH_PROBES.md). Docker liveness stays at `/health` and cannot trigger restarts from MongoDB/Redis outages; `/ready` reports dependency status separately.

### Wzgram compatibility note

The project dependency is pinned to a specific `wzgram` Git commit in `pyproject.toml` and `requirements.txt`. Wzgram exposes a Pyrogram-compatible import namespace, so source imports such as `from pyrogram import Client` are expected; they do not mean the project still installs the unmaintained upstream Pyrogram distribution.

## Requirements

- Python 3.13 or newer.
- `wzgram` is installed from PyPI using the latest published release.
- A Telegram API ID and API hash from `my.telegram.org`.
- A bot token from BotFather.
- MongoDB, either local or hosted.
- Redis, either local or hosted.
- A Telegram user ID for `ADMINS`.
- Bot admin access in every source, log, file-store, authentication, or support channel it must read or write.

Linux additionally uses `tgcrypto` and `uvloop` when installed by the project dependencies. Windows uses the standard asyncio event loop.

## Quick start

### 1. Clone the repository

```bash
git clone https://github.com/rumalg123/Advanced-File-Filter-Bot.git
cd Advanced-File-Filter-Bot
```

### 2. Create a virtual environment

Windows PowerShell:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
Copy-Item .env.example .env
```

Linux or macOS:

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env
```

### 3. Configure the minimum environment

Edit `.env` and set at least:

```dotenv
API_ID=123456
API_HASH=your_telegram_api_hash
BOT_TOKEN=123456:your_bot_token

DATABASE_URI=mongodb://localhost:27017
DATABASE_NAME=PIRO
REDIS_URI=redis://localhost:6379/0

ADMINS=123456789
LOG_CHANNEL=0
```

`ADMINS` is comma-separated. Telegram chat/channel IDs usually begin with `-100`; user IDs do not.

### 4. Start the bot

```bash
python bot.py
```

On startup the application will:

1. Validate Telegram, MongoDB, and Redis settings.
2. Connect to MongoDB and Redis.
3. Seed any missing Mongo-backed bot settings from the environment/defaults.
4. Load the authoritative settings from MongoDB.
5. Create required indexes.
6. Start the wzgram client and register handlers.
7. Start background maintenance and the aiohttp server.

Check `logs/bot.txt` or the console for the bot username and startup status.

## Docker deployment

The included Compose stack runs the bot and Redis. MongoDB remains external, so `DATABASE_URI` must point to a reachable server or MongoDB Atlas cluster.

### Start

```bash
cp .env.example .env
# Edit .env before continuing
docker compose up --build -d
docker compose logs -f file-filter-bot
```

Windows PowerShell uses `Copy-Item .env.example .env` instead of `cp`.

Compose overrides the bot's `REDIS_URI` with `redis://redis:6379/0`, waits for Redis to become healthy, persists Redis data, and publishes bot port `8000` on host port `8000`.

### Check health

```bash
curl http://localhost:8000/health  # cheap process liveness
curl http://localhost:8000/ready   # bounded MongoDB and Redis readiness
curl http://localhost:8000/health/details  # explicit detailed legacy report
curl http://localhost:8000/metrics
```

### Update a Docker deployment

For an immutable and reproducible deployment, leave `AUTO_UPDATE=false` and rebuild the image:

```bash
git pull
docker compose build --pull file-filter-bot
docker compose up -d file-filter-bot
docker compose logs -f --tail=200 file-filter-bot
```

Do not run `docker compose down -v` during a normal update; `-v` removes named Redis/log/data volumes. Do not flush Redis as part of routine deployment.

### Docker details

- `redis-data` persists Redis AOF/RDB data.
- `bot-logs` persists application logs.
- `bot-backups` and `bot-data` are mounted for operational data.
- Redis is not published to the host by Compose.
- The bot health check calls `/health`.
- If `PORT` is changed from `8000`, update the Compose port mapping and health check consistently.

## Production deployment

For an existing MongoDB deployment, planned Redis reset, or adding a second
database later, follow the [production cutover runbook](docs/PRODUCTION_CUTOVER.md).
It distinguishes disposable Redis volumes from application backups/data and
documents capacity headroom, ownership activation and rollback.

`/restart` updates the bot from the database-backed `UPSTREAM_REPO` and
`UPSTREAM_BRANCH` settings, then restarts it. The updater backs up application
files, clones and validates the requested branch, and installs requirements if
they changed. It preserves `.env`, sessions, logs and data. Failed updates cancel
the restart. In Docker, graceful shutdown lets the `unless-stopped` restart
policy start the same container with the updated source. No image Git checkout
or Docker socket is required. Normal startup still uses installed dependencies.

These source changes survive container restarts. Recreating the container uses
the built image, so also update the host checkout and rebuild when making a
release permanent or changing Docker/system dependencies.

The `Dockerfile` can be used on a VPS or a container PaaS.

### Required services

Provision:

1. One bot container/process per Telegram bot token.
2. One MongoDB deployment, plus optional additional media databases.
3. One Redis deployment with persistence appropriate to your recovery goals.
4. An exposed HTTP port matching `PORT` for health checks.

Avoid running multiple polling replicas with the same bot token. They can compete for Telegram updates and duplicate background work.

### Generic PaaS checklist

- Deploy from the included `Dockerfile`.
- Set the required environment variables in the platform secret manager.
- Attach MongoDB and Redis services or use external connection URIs.
- Expose `PORT`, default `8000`.
- Configure the health path as `/health`.
- Keep `AUTO_UPDATE=false`; deploy new images through the platform instead.
- Persist `logs/` only if the platform does not already retain stdout logs.
- Ensure the bot can make outbound connections to Telegram, MongoDB, and Redis.
- Run only one application replica for the token.

### Native Linux service

The included startup wrapper can create a virtual environment, install dependencies, optionally update, and start the bot:

```bash
chmod +x start.sh
./start.sh --setup
./start.sh
```

Useful wrapper modes:

```bash
./start.sh --check
./start.sh --update
./start.sh --help
```

For a systemd service, set `WorkingDirectory` to the repository, load secrets with `EnvironmentFile`, and run either the virtual-environment Python executable with `bot.py` or `start.sh`. Let systemd restart the process instead of starting multiple copies.

## Configuration model

Configuration has two phases:

1. **Bootstrap environment:** Pydantic reads `.env` and process variables. Telegram credentials, `DATABASE_URI`, and `REDIS_URI` must be valid here because the app needs them to connect.
2. **Mongo-backed runtime settings:** after connecting, `BotSettingsService` inserts only missing keys into `bot_settings`, then loads all managed values and synchronizes them into runtime configuration.

This has an important consequence: after a managed setting exists in MongoDB, changing only its environment variable does **not** overwrite it. For an existing installation, use `/bsetting`, save the value, and restart the bot.

Treat these as deployment/bootstrap settings and manage them in the environment:

- `API_ID`, `API_HASH`, `BOT_TOKEN`, `SESSION`
- `DATABASE_URI`, `DATABASE_NAME`, `DATABASE_URIS`, `DATABASE_NAMES`
- `REDIS_URI`
- `PROCESSING_*`, except the two Mongo-backed durable-processing switches below
- `CONCURRENCY_*`
- Update-wrapper settings such as `AUTO_UPDATE`

Treat feature flags, limits, messages, channel IDs, and most presentation settings as Mongo-backed after their first seed. `/bsetting` explicitly reminds the admin to restart because handlers, command menus, repositories, worker counts, and optional indexes are constructed during startup.

`PROCESSING_DURABLE_INDEXING` and `PROCESSING_DURABLE_SAVED_SEARCH_ALERTS` are also
Mongo-backed switches available through `/bsetting`; their environment values
seed missing settings only. Connection credentials stay protected from bot edits
and resets. Secondary bot admins cannot operate the primary admin's settings
controls. Complete prompted text edits in the bot's private chat; `/cancel`
discards an unfinished edit. Closing an older menu preserves an edit opened from
a different menu. Saved captions and templates display as literal text without
changing the stored formatting.

### Environment precedence

Pydantic settings are case-insensitive. Process environment values normally override `.env` values. Mongo-backed values are then loaded later for managed runtime keys.

Never commit `.env`. The repository `.gitignore` is intended to keep secrets out of version control.

## Environment variable reference

### Required bootstrap settings

| Variable | Required | Default | Purpose |
|---|---:|---:|---|
| `API_ID` | Yes | none | Telegram application ID. Must be an integer. |
| `API_HASH` | Yes | none | Telegram application hash. |
| `BOT_TOKEN` | Yes | none | Bot token issued by BotFather. |
| `DATABASE_URI` | Yes | none | Primary MongoDB connection URI. Also stores all control/user collections. |
| `REDIS_URI` | Yes | none | Redis connection URI for cache, sessions, rate limits, histories, and recommendations. |
| `ADMINS` | Operationally yes | empty | Comma-separated Telegram user IDs allowed to use admin commands. The first ID is the primary admin. |

### Telegram and server

| Variable | Default | Purpose |
|---|---:|---|
| `SESSION` | `Media_search` | Local wzgram session name. Use a stable value per deployment. |
| `PORT` | `8000` | aiohttp port serving liveness (`/`, `/health`, `/live`), readiness (`/ready`), details (`/health/details`) and existing metrics endpoints. |
| `WORKERS` | `50` | Wzgram update worker count configured when the client is constructed. |
| `ENVIRONMENT` | `production` | Marks `dev`/`development`; other values are treated as production. |
| `IN_DOCKER` | unset | Explicit Docker detection hint; Docker is also detected through `/.dockerenv`. |
| `KUBERNETES_SERVICE_HOST` | platform supplied | Presence marks the runtime as Kubernetes. Normally injected by Kubernetes rather than set manually. |
| `TZ` | `UTC` in Compose | Container/system timezone. Most persisted application timestamps use UTC. |

### MongoDB and multi-database routing

| Variable | Default | Purpose |
|---|---:|---|
| `DATABASE_NAME` | `PIRO` | Primary database name. |
| `DATABASE_COLLECTION_NAME` | `FILES` | Legacy configuration adapter value. Core repositories use explicit collection names such as `media_files`; normally leave this unchanged. |
| `DATABASE_URIS` | empty | Comma-separated **additional** MongoDB URIs for distributed media storage. The primary `DATABASE_URI` is always first. |
| `DATABASE_NAMES` | empty | Comma-separated names for the additional URIs. Missing names fall back to `DATABASE_NAME`. |
| `DATABASE_SIZE_LIMIT_GB` | `0.5` | Approximate database-size threshold used by automatic media write switching. |
| `DATABASE_AUTO_SWITCH` | `true` | Select another healthy writable media database when the current database reaches its limit. |
| `DATABASE_MAX_FAILURES` | `5` | Failures before a database circuit breaker opens. |
| `DATABASE_RECOVERY_TIMEOUT` | `300` | Seconds an open circuit waits before a half-open probe. |
| `DATABASE_HALF_OPEN_CALLS` | `3` | Maximum calls allowed while testing a half-open database. |

`COLLECTION_NAME` appears in older templates, but the current prefixed Pydantic setting is `DATABASE_COLLECTION_NAME`.

Only media operations use the optional multi-database manager. Users, settings, channels, connections, filters, links, and additive feature collections remain on the primary database.

### Settings menu labels and help

`/bsetting` lists all 67 active settings alphabetically by the displayed label, across
nine pages. Each detail view shows the configuration key, purpose, current/default
values and type. Units and effects are explained in the description. Existing
keys, saved values and callback identifiers are unchanged; reopen `/bsetting`
after updating to refresh an already-open menu's labels and positions.

| Setting key | Display label | Purpose |
|---|---|---|
| `INDEX_REQ_CHANNEL` | Index Requests Channel | Admin approval inbox for requests to index a source. |
| `REQ_CHANNEL` | Content Requests Channel | Admin review inbox for missing-content requests. |
| `CHANNELS` | Indexing Channels | Active automatic-indexing registry, shared with channel commands. |
| `FILE_STORE_CHANNEL` | File Channels | Additional batch-only sources; does not enable indexing. |
| `PUBLIC_FILE_STORE` | Public Link Creation | Controls who can create links; valid existing links remain retrievable. |
| `MAX_BTN_SIZE` | Search Results per Page | File-result count, rather than the total number of keyboard buttons. |
| `SUPPORT_GROUP_ID` | Request Group ID | Group accepting #request messages. |
| `SUPPORT_GROUP_URL` | Support Button URL | Destination of the visible support button. |
| `SUPPORT_GROUP_NAME` | Support Button Label | Text on that support button. |
| `AUTH_USERS` | Force-Sub Exempt Users | Membership-check exemptions; does not grant admin status. |
| `WORKERS` | Telegram Update Workers | Concurrent Telegram update handling. |
| `PREMIUM_DURATION_DAYS` | Default Premium Days | Default duration for future grants; existing expiries do not change. |

Unused `SUPPORT_CHAT_ID`, `SUPPORT_GROUP`, `SUPPORT_GROUP_USERNAME` and
`MAIN_CHANNEL` controls have been removed from the menu and active catalog.
Existing MongoDB rows are retained and ignored; old buttons cannot open edits or
reset those values. New installations do not seed these unused fields. Use
Support Button URL/Label, Request Group ID and Force-Sub Channels for active
support/request/subscription behavior. Reopen `/bsetting` after deployment to
refresh old menus. No migration, settings reset or Redis clearing is required.

### Channels, groups, and authorization

| Variable | Default | Purpose |
|---|---:|---|
| `LOG_CHANNEL` | `0` | Startup, maintenance, request, and operational log destination. `0` disables Telegram logging. |
| `INDEX_REQ_CHANNEL` | `0` | Index Requests Channel: admin approval inbox for source-indexing requests. Failed sends can fall back to LOG_CHANNEL. |
| `FILE_STORE_CHANNEL` | empty | Space-separated additional batch-source IDs; File Channels in `/bsetting`. Does not enable indexing. |
| `DELETE_CHANNEL` | unset | Media posted/forwarded here queues deletion of matching catalog records; original Telegram source messages are retained. |
| `REQ_CHANNEL` | `0` | Content Requests Channel: admin review inbox for missing titles. `0` uses LOG_CHANNEL. |
| `SUPPORT_GROUP_ID` | unset | Group where messages beginning with `#request ` are handled. |
| `AUTH_CHANNEL` | unset | Comma-separated force-subscription channel IDs or `@usernames`; a legacy single value still works. |
| `AUTH_GROUPS` | empty | Comma-separated force-subscription group IDs or `@usernames`. |
| `FORCE_SUB_INVITE_EXPIRE_MINUTES` | `15` | Lifetime of newly generated join links, in minutes; range 1–525600. |
| `FORCE_SUB_INVITE_MEMBER_LIMIT` | `1` | Telegram member limit for each new join link; range 1–99999. |
| `AUTH_USERS` | empty | Comma-separated users exempt from force-subscription membership checks; admins are appended automatically. Does not grant bot-admin status. |
| `CHANNELS` | `0` | Comma-separated numeric IDs for initial auto-indexing setup. `0` is discarded. Runtime commands and Indexing Channels share the persisted registry. |
| `PICS` | empty | Comma-separated image URLs used randomly by the start command. |

For force subscription, the bot must be an administrator with **Invite Users**
permission in every required channel/group. Use full Telegram IDs, including
the `-100` prefix for channels and supergroups. In `/bsetting`, **Force-Sub
Channels** and **Force-Sub Groups** accept comma-separated values. Before saving
a nonempty edit, the bot resolves every target, checks its type and permissions,
and stores canonical IDs. A failed check returns an actionable error without
changing the saved setting or requesting a restart.

**Invite Expiry (min)** and **Invite Member Limit** are also editable through
`/bsetting`. Restart to apply saved changes. Existing MongoDB settings override
environment initialization; new keys are seeded automatically, and no manual
MongoDB migration is needed. Startup checks report inaccessible targets and
missing invite permissions for settings supplied through the environment.

Force subscription applies to an ordinary user's initial `/start`, private search and pagination, inline search,
protected user menus and file delivery. Group search previews and their pages
remain public; file buttons lead to the private delivery gate. Configured bot
admins, the primary owner and `AUTH_USERS` retain their subscription exemptions.
The ordinary-user ban policy still applies to authorized non-admin users.

Every required membership must be verifiable. An inaccessible chat or failed
membership lookup denies ordinary-user access until verification works again.
A restricted user who is still a member satisfies the membership requirement;
Telegram exposes this separately through the
[`is_member` field](https://core.telegram.org/bots/api#chatmemberrestricted).

Join prompts include only missing memberships. Each button uses a newly created,
expiring, member-limited invite, including for public chats. **Try Again** checks
membership and refreshes links while the user still needs to join. Changed
settings apply to newly generated links after restart; previously issued links
retain their original expiry. Telegram's member limit caps simultaneous members
who joined through that link; it does not bind a link to one user or count all
lifetime joins. See the [Telegram invite-link definition](https://core.telegram.org/bots/api#chatinvitelink).

Try Again controls belong to the requesting user. Failed membership checks and
other users' clicks preserve the saved action; after joining, the owner can
resume the original file, bulk delivery, menu or private page. Expired sessions
require the original command/link again. Long retry actions use short keys in
operational Redis. If that action cannot be stored, a general membership check
remains available and the user repeats the original action after joining.

### Established feature and access settings

| Variable | Default | Purpose |
|---|---:|---|
| `USE_CAPTION_FILTER` | `true` | Include captions in media search matching. |
| `DISABLE_PREMIUM` | `true` | Disable premium enforcement and present unlimited access. Set `false` to use premium/free limits. |
| `REQUEST_ONLY_FOR_PREMIUM` | `false` | Allow `#request` only for premium users. |
| `DISABLE_FILTER` | `false` | Disable filter and group-connection handlers/services. |
| `PUBLIC_FILE_STORE` | `false` | Allow non-admin users to create file-store links. |
| `KEEP_ORIGINAL_CAPTION` | `true` | Prefer an indexed file's original caption during delivery. |
| `USE_ORIGINAL_CAPTION_FOR_BATCH` | `true` | Prefer original captions for batch delivery. |
| `PREMIUM_DURATION_DAYS` | `30` | Default days granted by `/addpremium`; `/addpremium user_id Nd` overrides it for one grant. |
| `NON_PREMIUM_DAILY_LIMIT` | `10` | Daily successful-file quota for free users. |
| `PREMIUM_PRICE` | `$1` | Display value used by `/plans`. |
| `MESSAGE_DELETE_SECONDS` | `300` | Delay before temporary result/file messages, core user command responses (`/start`, `/help`, `/about`, `/stats`, `/plans`, and related user menus), reports, favorites, saved-search, suggestion, and recommendation messages are auto-deleted. Incoming user commands, admin diagnostics, and deep-link subscription gates are not deleted. `0` disables cleanup. |
| `MAX_BTN_SIZE` | `12` | Maximum search-result buttons per page. |
| `REQUEST_PER_DAY` | `3` | Daily `#request` allowance before warnings. |
| `REQUEST_WARNING_LIMIT` | `5` | Request-abuse warnings before automatic ban. |

### Additive feature flags

All flags below are available to the primary admin through `/bsetting` and
take effect after restart. Environment values initialize missing MongoDB
settings; existing saved values take precedence, including after Redis clearing.
Defaults are `false`, with the activation-aware registry recommendation below.

| Variable | Capability |
|---|---|
| `FEATURE_SAVED_SEARCH_ALERTS` | `/save_search`, `/saved_searches`, and deduplicated alerts after new media is indexed. |
| `FEATURE_FAVORITES` | Full named-collection CRUD, per-file membership, collection pickers, and favorites actions. |
| `FEATURE_ADVANCED_SEARCH` | Structured `key:value` search filters and `/search_help`. |
| `FEATURE_RECOMMENDATION_FEEDBACK` | More/less/reset controls, persisted feedback, and `/recommendation_preferences`. |
| `FEATURE_FILE_REPORTS` | Deduplicated user report buttons, detailed `LOG_CHANNEL` events, `/file_reports`, resolution notifications, and `/resolve_report` for admins. |
| `FEATURE_SEARCH_AUTOCOMPLETE` | `/suggest` using user and global search history. |
| `FEATURE_DUPLICATE_GROUPING` | Group likely encode/quality variants without discarding files. |
| `FEATURE_REQUEST_TRACKING` | Deduplicate/persist unresolved `#request` items and expose `/myrequests`. |
| `FEATURE_RECENT_FILES` | Store successful deliveries and expose `/recent`, per-file removal, and `/clear_recent`. |
| `FEATURE_RECOMMENDATION_EXPLANATIONS` | Show a reason beside recommended files. |
| `FEATURE_CONTENT_DASHBOARD` | Persist currently unresolved zero-result analytics, reconcile newly matching titles, and expose `/content_dashboard` to admins. |
| `FEATURE_INDEXED_MEDIA_SEARCH` | Indexed word candidates followed by the legacy matcher; complete token backfill and verify optional indexes before rollout. |
| `FEATURE_CANONICAL_MEDIA_METADATA` | Persist optional width, height and quality on new media; older-image rollback needs compatibility review. |
| `FEATURE_QUOTA_DELIVERY_LEDGER` | Durable quota reservations and one-time settlements; uncertain deliveries need operator reconciliation. |
| `PROCESSING_DURABLE_INDEXING` | MongoDB-backed channel indexing jobs with retries, restart recovery and a best-effort log-channel summary for each newly indexed, acknowledged job. |
| `PROCESSING_DURABLE_SAVED_SEARCH_ALERTS` | MongoDB-backed alert jobs and bounded workers; also requires Saved Search Alerts enabled. |
| `DATABASE_GLOBAL_OWNER_REGISTRY` | Coordinated permanent file ownership across multiple database sources; requires explicit ownership activation. |

The **Multi-DB File Ownership** setting is locked when fewer than two distinct valid
MongoDB URI/database pairs are configured. URI syntax and database names are
validated without connecting or resolving SRV DNS for the menu. Repeated source
identities, including credential/option variants of the same source, do not
unlock it. Connection and complete activation checks still run at startup.
Connection URIs/names remain environment configuration.

With multiple valid sources, the recommended default is `false` until matching
ownership activation is ready, then `true`. Existing saved choices are retained.
You can stage `true` in `/bsetting` before maintenance, but stop all writers and
complete activation before restarting. Once a source is bound, setting it to
`false` is rejected; retiring ownership requires a separate migration. See
[ownership rollout](docs/MULTIDB_GLOBAL_IDENTITY.md).

Moving the four other operational flags into the menu does not complete their
outstanding production acceptance drills. Their defaults remain off; use the
individual metadata, quota and durable-queue rollout runbooks before enabling.

### Messages and presentation

| Variable | Default | Purpose |
|---|---:|---|
| `CUSTOM_FILE_CAPTION` | empty | Custom caption for normal delivery. Common placeholders include `{filename}` and `{size}`. |
| `BATCH_FILE_CAPTION` | empty | Custom caption for batch delivery. |
| `AUTO_DELETE_MESSAGE` | built-in text | Notice shown for auto-deleted content. Supports `{content_type}` and `{minutes}`. |
| `START_MESSAGE` | built-in text | Start-command template. The settings UI documents supported user/bot placeholders. |
| `SUPPORT_GROUP_URL` | empty | URL attached to support/no-result actions. |
| `SUPPORT_GROUP_NAME` | `Support Group` | Display name for the support link. |
| `PAYMENT_LINK` | project default | URL used by the premium purchase button. Set this to your own payment/support URL. |

Telegram messages use HTML-style formatting through the configured caption formatter. Test custom templates with a non-production admin account before rollout.

### Concurrency controls

| Variable | Default | Protected work |
|---|---:|---|
| `CONCURRENCY_TELEGRAM_SEND` | `10` | Concurrent Telegram send calls. |
| `CONCURRENCY_TELEGRAM_FETCH` | `15` | Concurrent Telegram fetch calls. |
| `CONCURRENCY_DATABASE_WRITE` | `20` | Repository writes and bulk mutations. |
| `CONCURRENCY_DATABASE_READ` | `30` | Repository reads and queries. |
| `CONCURRENCY_FILE_PROCESSING` | `5` | File metadata processing. |
| `CONCURRENCY_BROADCAST` | `3` | Broadcast work. |
| `CONCURRENCY_INDEXING` | `8` | Concurrent indexing operations. |

Raise these only after observing Telegram flood waits, MongoDB latency, Redis latency, CPU, and memory. More concurrency is not automatically more throughput.

### Channel-processing limits

All processing variables use the `PROCESSING_` prefix:

| Variable | Default | Purpose |
|---|---:|---|
| `PROCESSING_BATCH_SIZE_HIGH_LOAD` | `50` | Worker batch size above the high queue threshold. |
| `PROCESSING_BATCH_SIZE_MEDIUM_LOAD` | `30` | Worker batch size above the medium threshold. |
| `PROCESSING_BATCH_SIZE_LOW_LOAD` | `20` | Worker batch size at low load. |
| `PROCESSING_QUEUE_HIGH_THRESHOLD` | `500` | Queue count considered high load. |
| `PROCESSING_QUEUE_MEDIUM_THRESHOLD` | `200` | Queue count considered medium load. |
| `PROCESSING_MAX_BATCH_MESSAGES` | `10000` | Maximum messages represented by one batch link. |
| `PROCESSING_MESSAGE_QUEUE_SIZE` | `1000` | Main auto-indexing queue capacity. |
| `PROCESSING_OVERFLOW_QUEUE_SIZE` | `500` | Overflow queue capacity. |
| `PROCESSING_DURABLE_INDEXING` | `false` | Opt-in MongoDB-backed recoverable channel auto-index queue (new collection only). See [reliability runbook](docs/INDEXING_RELIABILITY.md). |
| `PROCESSING_DURABLE_INDEXING_LEASE_SECONDS` | `180` | Duration after which a crashed worker's claimed job is eligible for replay. |
| `PROCESSING_INTER_MESSAGE_DELAY` | `0.5` | Delay between processed messages in seconds. |
| `PROCESSING_BATCH_WAIT_TIME_HIGH` | `2` | High-load batch wait in seconds. |
| `PROCESSING_BATCH_WAIT_TIME_MEDIUM` | `3` | Medium-load batch wait in seconds. |
| `PROCESSING_BATCH_WAIT_TIME_LOW` | `5` | Low-load batch wait in seconds. |

### Startup/update wrapper

These variables are consumed by `start.sh`/`update.py`, not the normal search runtime:

| Variable | Default | Purpose |
|---|---:|---|
| `UPDATE_REPO` | project repository | Git repository used by the update wrapper. |
| `UPDATE_BRANCH` | `main` | Branch used by the update wrapper. |
| `AUTO_UPDATE` | `false` | Run the update workflow whenever `start.sh` starts. |
| `UPDATE_ON_START` | `false` | Also triggers the startup update workflow. |
| `BACKUP_ON_UPDATE` | `true` | Ask `update.py` to create its code backup before updating. |
| `CONTINUE_ON_UPDATE_FAIL` | `false` | In Docker, continue with current code when an attempted update fails. |

Use image rebuilds instead of in-container auto-update for production Docker/PaaS deployments. Code backups are not MongoDB backups.

### Settings that look supported but are not runtime controls

- `CACHE_TTL` and `MAX_CONNECTIONS` currently appear in Compose defaults, but the application does not read them. `CACHE_TIME` in `/bsetting` controls search-result cache TTL; other TTLs live in `core/cache/config.py`.
- `COLLECTION_NAME` is an older template name. The current typed variable is `DATABASE_COLLECTION_NAME`, and core collections use explicit repository names.
- `UPSTREAM_REPO` and `UPSTREAM_BRANCH` are Mongo setting keys. Their environment aliases are `UPDATE_REPO` and `UPDATE_BRANCH`.

## Feature rollout flags

For a new database, a `FEATURE_*` environment value seeds the corresponding Mongo setting. For an existing live database, change the flag through `/bsetting` and restart.

Recommended rollout order:

| Order | Flag | Minimal smoke test |
|---:|---|---|
| 1 | `FEATURE_RECENT_FILES` | Deliver files, run `/recent`, remove one entry, then `/clear_recent`. |
| 2 | `FEATURE_FAVORITES` | Create, open, rename, clear, and delete a collection; verify lists and membership markers update in place. |
| 3 | `FEATURE_SEARCH_AUTOCOMPLETE` | Build search history, then run `/suggest partial`. |
| 4 | `FEATURE_ADVANCED_SEARCH` | Run `/search_help`, then test type/year/size filters. |
| 5 | `FEATURE_DUPLICATE_GROUPING` | Search a title with multiple quality variants and verify every file remains accessible. |
| 6 | `FEATURE_RECOMMENDATION_EXPLANATIONS` | Build search/click history and inspect `/recommendations`. |
| 7 | `FEATURE_RECOMMENDATION_FEEDBACK` | Use more/less/reset buttons, verify the selected marker, inspect `/recommendation_preferences`, and refresh recommendations. |
| 8 | `FEATURE_REQUEST_TRACKING` | Submit a missing `#request`, verify `/myrequests`, and test duplicate prevention. |
| 9 | `FEATURE_FILE_REPORTS` | Open reasons on a delivered file, submit a report, verify its marker, review `/file_reports`, then resolve it. |
| 10 | `FEATURE_SAVED_SEARCH_ALERTS` | Save a query, index a new matching file, confirm exactly one alert. |
| 11 | `FEATURE_CONTENT_DASHBOARD` | Cause a zero-result search and review `/content_dashboard`. |

If a smoke test fails, set only that flag back to `false`, restart, and keep the rest of the established bot flow unchanged.

## Commands

The bot publishes different Telegram command menus for private chats, groups, admins, and the primary admin. A command can still work even if Telegram has not refreshed the visible menu yet.

### Core user commands

| Command | Purpose |
|---|---|
| `/start` | Register/open the bot and handle deep links. |
| `/help` | Show user help and additional admin help when applicable. |
| `/about` | Show bot information. |
| `/stats` | Show users, media, file-type, and storage statistics. |
| `/plans` | Show free/premium limits and payment link. |
| `/request_stats` | Show request limits, warnings, and totals. |
| `/my_keywords` | Show the user's most searched keywords. |
| `/popular_keywords` | Show global popular searches. |
| `/recommendations` | Show similar queries, personalized files, and trending files. |

Send ordinary text with at least two characters to search. In inline mode, type the bot username and query in another chat.

With `FEATURE_ADVANCED_SEARCH` enabled, add filters to the title, for example:

```text
movie type:video year:2026 lang:English quality:1080p
show season:1 episode:4 minsize:700MB maxsize:2GB
movie language:"Brazilian Portuguese" maxsize:"1.5 GB"
```

Types are `video`, `audio`, `document`, `photo`, `animation` and `application`.
Years range from 1900 to 2100; season/episode values range from 0 to 999.
Quality accepts labels such as `720p` or dimensions such as `1920x1080`;
dimensions do not imply a quality label. Size units use powers of 1024 and
support decimals; computed bytes must fit a signed 64-bit MongoDB integer.
Recognized filters require a value and complete, whitespace-delimited quotes.
Unknown keys remain title text. With the feature disabled, filter-like text
keeps the existing literal-search behavior.

Private validation errors show details; inline errors point to `/search_help`.
Advanced inline queries keep their full filter text. Group results retain the
existing public-preview policy, and pagination keeps the query constraints and
requesting user's ownership.

### Optional user commands

| Feature | Commands |
|---|---|
| Saved searches | `/save_search movie title`, `/saved_searches` (Run, pause/resume, delete) |
| Favorites and collections | `/favorite`, `/unfavorite`, `/favorites [collection]`, `/collections`, `/collection_create name`, `/collection_rename "old" "new"`, `/collection_clear name`, `/collection_delete name` |
| Recent files | `/recent` (remove one), `/clear_recent` |
| Recommendation feedback | `/recommendation_preferences` |
| Autocomplete | `/suggest partial title` |
| Advanced search | `/search_help` |
| Request tracking | `/myrequests` |

`/suggest partial title` uses successful user/global search history, excludes
the exact query and collapses spacing/case duplicates. Suggestions are checked
against current indexed media using the active advanced-filter and caption
settings. Deleted-file queries are omitted; valid fuzzy alternatives can still
appear. Quotes in the command body are preserved. Compact buttons store an
owned query reference rather than embedding a long query in callback data.
The default eight-result request validates up to 24 candidates with at most
five concurrent existence checks; it may return fewer valid suggestions.
Lookup or callback-storage outages show a retry message. Disabling the flag
removes the command after restart; existing query buttons use normal search
rules. A caption-setting change applies after restart even with Redis retained.

For `/favorite`, reply to a delivered file, or use `/favorite file_unique_id [collection name]`.
Delivered files expose Favorite, Remove, and Add to Collection buttons. Favorite
and recommendation actions mark their selected state on the delivered message.
The collection picker shows `➕`/`✅` membership, supports add/remove toggles
without closing, and uses a compact owner-scoped token so a callback cannot
access another user's collection. `/collections` provides Open, Clear, and
Delete buttons; destructive buttons use the same message for confirmation and
re-read current collections after confirm or cancel. `/favorites` and named
collection views provide per-file removal when the callback fits Telegram's
64-byte limit. `/unfavorite file_unique_id [collection name]` remains the
fallback for long collection names. Collections accept at most 100 distinct
files.

Saved-search management includes a Run button that enters the normal owned
search/pagination flow. Pause, resume, and delete re-render the same menu from
MongoDB. `/recent` can remove one history entry without clearing the list.
`/recommendation_preferences` displays stored More/less signals and allows each
one to be reset; resets invalidate cached personalized results. File-report
reason buttons open on the delivered-file keyboard and become a visible report
status after submission, avoiding detached menus in the user's chat.

Recommendation feedback belongs to the clicking user and selected file.
**More like this** gives that file priority as a source of related suggestions.
**Not interested** hides the file and stops using it as a profile source;
**Reset** removes the explicit preference and lets ordinary click history apply
again. Repeated clicks update one saved preference. Favorite and feedback
markers preserve each other's selection.

Feedback stays in MongoDB when Redis is cleared or its feature is disabled.
Search/click relationships in Redis must build up again after a clear before
related suggestions return. Changes to feedback/explanation flags apply after
restart; cached rankings are checked against the active flags and requested
limit. Old cache entries recompute automatically. Recommended file buttons keep
their rank, appear once per menu and skip unavailable files. Similar-query text
is displayed literally, including HTML-like characters.

Interactive feature messages follow a state-consistency rule: persist the
owner-scoped mutation, re-read list state where needed, and edit the originating
message. Telegram edit failures are non-fatal—the stored mutation and callback
result remain authoritative. Existing cleanup timers continue to apply to an
edited message and are not duplicated. See the
[real-time UX source of truth](docs/features/realtime_ux.md) for the full state
matrix and compatibility rules.

### Group filters and connections

Available only when `DISABLE_FILTER=false`:

| Command | Purpose |
|---|---|
| `/connect [group_id]` | Connect the current group or connect to a group from private chat. |
| `/disconnect` | Disconnect the current group. |
| `/connections` | Manage connected groups in private chat. |
| `/add keyword` or `/filter keyword` | Add an automatic filter, using command text/reply media as content. |
| `/filters` or `/viewfilters` | List filters in the active/current group. |
| `/del keyword` | Delete one or more filters. Aliases: `/delf`, `/deletef`. |
| `/delall` | Delete all filters after confirmation. Aliases: `/delallf`, `/deleteallf`. |

Group admins can connect, add, list and delete individual filters. The bot must
also be an administrator. Configured bot admins retain their bypass. Private
filter retrieval and activation recheck current group admin rights; demotion
blocks access through old connections and alert buttons. Ordinary group members
can trigger their current group's filters.

Use `/add greeting Hello there, welcome to the group!` for a text response, or
`/add "two word keyword" Complete response text` for a phrase. Reply to media
with `/add keyword` to store that media. URL and alert syntax is supported:
`[Open](buttonurl:https://example.com)` and `[Details](buttonalert:Your message)`.
Send the syntax as literal text; API clients should disable Markdown conversion.
Near-duplicate keywords are intentionally blocked; delete the existing filter
before replacing it.

`/connections` manages one active group per user. Switching/deleting connections
uses guarded MongoDB writes, and cleanup retains connections when Telegram is
unavailable. Disconnecting while keeping filters does not delete group data.
Deleting all filters, including through disconnect controls, requires the group
owner or a configured bot admin. `/delall` confirmations expire after five
minutes and are consumed once. Old unbound confirmations require a new command.

Keyboard storage remains compatible with historical URL/alert SDK repr records;
new records use JSON. No MongoDB migration or Redis flush is required.

### Indexing Channels and File Channels

`/add_channel`, `/remove_channel`, `/toggle_channel` and **Indexing Channels** in
`/bsetting` operate on the same `indexed_channels` registry. The settings screen
shows the current active IDs, including channels added through commands.
Explicit edits replace the active set; commands and settings refresh indexing
handlers. Removal retains a disabled record and indexing history so a restart
cannot silently re-add the channel from stale bootstrap configuration.

On first settings initialization, `.env CHANNELS` seeds indexing. Existing stored
`CHANNELS` values are imported as bootstrap IDs if missing; existing enabled or
disabled registry state wins. Later environment edits do not override persisted
settings. Use the commands or Indexing Channels to change the active set.

**File Channels** (`FILE_STORE_CHANNEL`) lists additional sources for file-store
batch links and old-link compatibility, without subscribing them to indexing.
A source may appear in both lists; it then indexes normally. To restore old batch
URLs for a batch-only source, edit File Channels, enter its full negative channel
ID (space-separated for multiple IDs), save and restart. Existing URLs need no
regeneration after the source is registered and the updated code is deployed.
The bot must retain Telegram access to read the original messages.

Both active indexing sources and File Channels authorize normal users' unsigned
legacy ranges. Removing an indexing source leaves its old links available only
if it also remains in File Channels. Existing opaque grants retain the source
approved when created; source-list edits do not revoke those grants.

### File-store commands

When `PUBLIC_FILE_STORE=false`, these are admin-only. When it is `true`, they are registered publicly.

| Command | Purpose |
|---|---|
| `/link` | Reply to supported media to create a normal single-file link. |
| `/plink` | Reply to supported media to create a protected single-file link. |
| `/batch first_link last_link` | Create a normal batch deep link for a Telegram message range. |
| `/pbatch first_link last_link` | Create a protected batch link. |
| `/batch_premium first_link last_link` | Create a premium-only batch. Alias: `/bprem`. |
| `/pbatch_premium first_link last_link` | Create a protected premium-only batch. Alias: `/pbprem`. |

Both batch endpoints must resolve to the same source channel and be readable by
the bot. Ordinary and premium ranges use the existing
`PROCESSING_MAX_BATCH_MESSAGES` inclusive bound; single-message ranges are valid.
Qualified commands such as `/pbatch@your_bot` retain content protection.
Public batch creators must currently belong to the source; configured bot admins
retain their bypass. Owning a generated link allows recipients to retrieve its
authorized range under the existing ban, subscription, premium and quota gates.

New ordinary links use `DSTORE-BL-<opaque ID>` and persist their source, range,
protection and creator in the existing primary `batch_links` collection. Premium
`PBLINK` links remain premium-only and cannot be opened through the ordinary
route. Grants without an expiry remain until deleted; explicitly expired grants
are rejected immediately, independently of MongoDB's eventual TTL cleanup.
No database migration or Redis clearing is needed. Older bot versions cannot
open the new ordinary grant format; retain the updated code for these URLs.

Old unsigned range links remain available to normal users only for configured
`CHANNELS`, `FILE_STORE_CHANNEL`, or currently enabled admin-managed indexing
channels. Links to other sources must be regenerated by an authorized creator.
Configured admins retain the legacy source bypass. This restriction prevents a
forged old URL from exposing unrelated bot-readable channels.

Legacy JSON metadata batches accept only JSON documents with validated rows and
the configured item bound. Authorization precedes download; cached snapshots
expire from load time, and temporary downloads are cleaned after success, failure
or cancellation. Incomplete source counting returns a retry without charging
quota; delivery cannot exceed its reserved media budget.

### Admin commands

| Area | Commands |
|---|---|
| Users/access | `/users`, `/bannedusers`, `/premiumusers`, `/ban user_id [reason]`, `/unban user_id`, `/addpremium user_id [Nd]`, `/removepremium user_id` |
| Broadcast | `/broadcast` by replying to a message, `/stop_broadcast`, `/reset_broadcast_limit` |
| Channels/indexing | `/add_channel`, `/remove_channel`, `/list_channels`, `/toggle_channel`, `/setskip number` |
| Files | `/delete` by replying to media, `/deleteall keyword` |
| Runtime | `/log`, `/performance`, `/restart` |
| Cache | `/cache_stats`, `/cache_analyze`, `/cache_cleanup` |
| Multi-database | `/dbstats`, `/dbinfo`, `/dbswitch` |
| Optional reports | `/file_reports [open|resolved|all]`, `/resolve_report report_id` |
| Optional dashboard | `/content_dashboard` |

`/addpremium user_id` uses `PREMIUM_DURATION_DAYS`. Add a positive day token
to override only that grant, for example `/addpremium 123456789 100d`. The `d`
suffix is required (case-insensitive), and per-grant overrides are limited to
`36500d`; the configured default is not changed. Changing the default through
`/bsetting` still requires the prompted restart and affects future default
grants only. Existing users keep their stored expiry. `/plans` labels the
configured value as the default and shows an active user's stored UTC expiry
and rounded-up remaining days. See the
[premium consistency rules](docs/features/premium_duration_consistency.md).

Active grants are not overwritten by repeated `/addpremium` calls; an expired
raw premium flag can receive a new grant without waiting for cleanup. Grants
and removals use current MongoDB state, and concurrent grants have one winner.
Notification failure does not undo a saved change; the configured log channel
records whether notification succeeded.

Automatic expiry rechecks the stored expiry before clearing premium, so an
older cleanup candidate cannot revoke a fresh grant. It preserves consumed
download quota. Explicit `/removepremium` retains the existing behavior of
resetting the free download count to zero. Free quotas use UTC calendar days;
atomic reservations prevent concurrent downloads from exceeding the limit,
and known unsent files refund unused slots. Configured admin/owner bypasses
remain intact. No manual MongoDB migration is needed for these fixes.

#### Premium channels

In `/bsetting`, enter comma-separated private broadcast channel IDs in
**Premium Channel IDs**, set **Premium Channel Access** to **True**, and restart
the bot. Give the bot **Invite Users** and **Ban Users** permission in each
channel. Keep these channels separate from force-subscription channels and
restrict any other invite links managed by channel admins.

`/addpremium` sends a private invite for each channel the user has yet to join.
An invite has a one-member limit and expires within 24 hours or at premium
expiry, whichever comes first. The bot revokes it when it receives the join
update. The private message explains the one-member limit and shows the UTC
expiry. If the user blocked the bot or an invite failed, resolve the issue and
repeat `/addpremium` to send fresh links using the current grant.

The hourly job removes expired subscribers, including users who already belonged
to the channels before deployment. `/removepremium` also starts channel cleanup.
These removals lift the temporary ban immediately so the user can rejoin through
a later invite.

Manual and automatic bot bans revoke premium immediately. With channel access
enabled, the bot revokes open invites and places a channel ban on affected
members. `/unban` lifts channel bans placed by this workflow and restores free
bot access. A new premium grant is required for a new invitation. The hourly job
retries unfinished Telegram operations. Channel owners and admins must be
handled by a channel owner. Setting **Premium Channel Access** to **False** and
restarting pauses pending channel work and invite delivery. Bans issued while
the feature is off revoke premium and apply at the bot level.
Existing invite links expire on their assigned schedule. MongoDB adds the
new settings and membership work fields automatically.

Admins can use `/bannedusers` and `/premiumusers` in a private chat with the bot.
The reports include user IDs and names, with the reason and date for bans or
the activation and expiry dates for active premium grants. Longer reports are
sent as UTF-8 `.txt` files.

Primary-admin-only commands:

- `/bsetting` opens the Mongo-backed settings editor.
- `/verify` audits handler registration, lifecycle hooks, managed tasks, and
  shutdown alignment. Warnings receive partial credit and issues receive none,
  so a report containing either cannot incorrectly remain at 100/100.
- `/cancel` cancels an active settings operation.
- `/shell command` executes a server shell command. Treat the primary admin account as infrastructure-level access.

File reports are deduplicated by file and reason. If another user reports an
already-open issue, they are subscribed to the existing report and are notified
when an administrator resolves it. `/file_reports` displays the filename, file
ID, reason, and reporter count. New reports, additional reporters, and resolution
outcomes are sent to `LOG_CHANNEL` when it is configured. Resolution performs a
Telegram access check before messaging each reporter and safely records blocked,
deleted, or otherwise unreachable users.

### Request workflow

When `SUPPORT_GROUP_ID` is configured, users submit:

```text
#request title or keywords
```

The bot searches first. If no result exists, it applies request/premium rules and forwards the request for admin handling. With request tracking enabled, pending duplicates are rejected and users can inspect `/myrequests`.

## Search behavior

### Normal search

The media repository normalizes the query, extracts common season/episode/resolution patterns, performs indexed/fuzzy matching, sorts results, and caches each page. Search pages are tied to a global cache version so media writes invalidate future reads without scanning and deleting every old Redis key.

### Advanced search

With `FEATURE_ADVANCED_SEARCH=true`, add filters after a title:

```text
matrix type:video year:1999 quality:1080p
show season:1 episode:4 maxsize:2GB
document title type:document minsize:100KB maxsize:20MB
movie lang:english
```

Supported filters:

| Filter | Accepted value |
|---|---|
| `type:` | `video`, `audio`, `document`, `photo`, `animation`, or `application` |
| `year:` | `1900` through `2100` |
| `lang:` / `language:` | A language word already present in file name/caption |
| `quality:` | `720p`, `1080p`, or dimensions such as `1920x1080` |
| `season:` | `0` through `999` |
| `episode:` | `0` through `999` |
| `minsize:` | Bytes or `KB`, `MB`, `GB`, `TB` |
| `maxsize:` | Bytes or `KB`, `MB`, `GB`, `TB` |

Quoted filter values are accepted. `minsize` cannot exceed `maxsize`.

### Similar keywords

“Did you mean?” and `/suggest` are not hard-coded keyword lists. They compare the current text against the user's history and global history with RapidFuzz. Recommendation similarity additionally uses query co-occurrence learned from real search sequences.

New installations need successful search activity before meaningful personalized or co-occurrence suggestions appear.

## Data and cache ownership

### MongoDB is authoritative

Core collections:

- `users`
- `media_files`
- `indexed_channels`
- `connections`
- `filters_<group_id>` and `global_filters`
- `batch_links`
- `bot_settings`

Feature collections are created/indexed only when at least one additive feature is enabled:

- `user_collections`
- `recent_files`
- `saved_searches`
- `saved_search_notifications`
- `recommendation_feedback`
- `file_reports`
- `content_requests`
- `search_analytics`

Back up MongoDB before upgrades that change data or indexes. The included updater's source backup is not a database backup.

### Redis responsibilities

Redis contains:

- Entity/list caches for users, media, channels, connections, filters, settings, and links.
- Versioned media search pages.
- Search pagination, settings-edit, deep-link, subscription, and other temporary sessions.
- Atomic rate-limit counters and cooldowns.
- User/global search history.
- Query/file co-occurrence, query-to-file mappings, user interactions, and cached recommendations.
- Broadcast state and temporary locks.

Search sessions and other temporary keys receive explicit TTLs. Normal maintenance lets Redis expire them; it does not delete all live Telegram sessions. A media mutation increments the search cache version, making old search pages unreachable until their TTL removes them.

Do not flush Redis during a routine deploy. A flush removes active buttons/sessions and recommendation/search-history signals even though MongoDB media remains intact.

### Default cache durations

Important defaults from `core/cache/config.py`:

| Data | TTL |
|---|---:|
| User/media/filter entity | 5 minutes |
| Search result page | 5 minutes (`CACHE_TIME` can override after restart) |
| Search callback session | 1 hour |
| User search history | 30 days |
| Global search history | 1 year |
| Query/file co-occurrence | 30 days |
| Query-to-file mapping | 7 days |
| User recommendation output | 10 minutes |
| Batch-link cache | up to 24 hours and never beyond link expiry |

## Operations

### HTTP endpoints

| Endpoint | Purpose | Status behavior |
|---|---|---|
| `GET /`, `GET /health`, `GET /live` | Cheap HTTP liveness (no database/statistics work). | `200` while the HTTP server responds. |
| `GET /ready` | Bounded, cached MongoDB/Redis pings; also protected Redis if configured. | `200` when dependencies respond, otherwise `503`. |
| `GET /health/details` | Explicit on-demand legacy user/file/storage diagnostics. | `200` healthy/degraded, otherwise `503`. |
| `GET /health?details=1` | Compatibility alias for detailed legacy report. | Same as `/health/details`. |
| `GET /metrics` | Process/system performance metrics. | `200`, or `500` on collection error. |
| `GET /performance` | Alias of metrics. | Same as `/metrics`. |

These endpoints currently allow broad CORS and have no authentication (PH-004 was operator-deferred). Keep them on a trusted network. Existing dashboards relying on the old `/health` JSON `stats` / `meta` fields should use `/health/details` or `/health?details=1`. `/health` is a liveness check, not proof that MongoDB or Redis is available.

### Logging

- Application logs go to stdout and `logs/bot.txt`.
- `bot.txt` rotates at 5 MB and keeps five backups.
- `start.sh` also tees each run to a timestamped log and maintains `logs/current.log` when supported.
- `/log` sends the current bot log to an admin.

Never log or paste `BOT_TOKEN`, `API_HASH`, database passwords, Redis passwords, or full environment dumps.

### Maintenance

The bot schedules:

- Daily user/media/cache/link maintenance.
- Hourly premium-expiry cleanup after a short startup delay.
- Redis TTL-based cleanup for sessions and cache data.
- Graceful cancellation of tracked handler/background tasks during shutdown.

### Metadata migration

If older `media_files` documents need season, episode, or resolution metadata, preview the migration first:

```bash
python migrate_media_metadata.py --dry-run --limit 100
python migrate_media_metadata.py --dry-run
```

After reviewing the dry-run output and backing up MongoDB:

```bash
python migrate_media_metadata.py --batch-size 1000
```

### Backup and recovery

- Back up MongoDB with your provider's snapshot/backup tools; it is authoritative.
- Preserve Redis if search history, recommendations, live sessions, and rate state matter to recovery.
- Preserve `.env` through a secret manager, not inside public backups.
- Test restores against a staging bot token and separate database names.
- A source-code rollback does not automatically roll back MongoDB documents or indexes.

## Testing

Install development dependencies:

```bash
pip install -e ".[dev]"
```

Run the current test suite:

```bash
python -m pytest -q
```

The retired-settings cleanup passed **1,606 tests** with zero failures or skips
on Python 3.13.7 / wzgram 3.1.7. Automated SDK-backed rendering covers all 65
active controls; stale legacy rows and old view/edit/reset buttons are checked.
No new live Telegram pass was run for this small removal; the prior round-18
live evidence remains historical. Current automated plus source-matched retained
coverage is **73.06% lines / 61.06% branches**, across all 122 tracked application/operator
Python files. Whole-bot 100% and production gates remain open. See the
[QA record](docs/qa/coverage-expansion/STATUS.md).

Useful additional checks:

```bash
python -m compileall -q bot.py config core handlers repositories
python -m ruff check . --select F821
python -m pip check
git diff --check
```

Tests use fakes/mocks for focused behavior and do not replace a staging smoke test against real Telegram, MongoDB, and Redis services.

## Safe live rollout

Use this sequence when the same working tree is going directly to a live system:

1. Back up MongoDB and the current deployment environment.
2. Confirm every new `FEATURE_*` flag is `false` in the authoritative `bot_settings` collection.
3. Run the test and compile checks.
4. Deploy code to a single canary bot process or a staging bot token first when possible.
5. Restart the process; do not run the old and new polling processes simultaneously.
6. Check `/health`, `/metrics`, startup logs, MongoDB connectivity, and Redis connectivity.
7. Smoke-test established flows: search, pagination, one file, Send All, subscription check, group filter, and indexing.
8. Enable one additive feature through `/bsetting`.
9. Restart and run that feature's smoke test.
10. Watch logs, database growth, Redis memory, Telegram flood waits, and callback errors before continuing.

Rollback for an additive feature is normally: set its flag to `false`, restart, and leave its additive collections in place. Disabling a flag unregisters its commands/callback behavior; it does not delete user data.

## Security notes

- Keep `.env` and session files private.
- Use separate least-privilege MongoDB credentials for production.
- Use TLS-enabled MongoDB/Redis endpoints when traffic crosses a trusted network boundary.
- Do not publish Redis port `6379`; Compose intentionally keeps it internal.
- Restrict health/metrics endpoints with network policy or a reverse proxy.
- Keep `ADMINS` minimal. The first admin can edit settings and execute `/shell`.
- Make the bot admin only in channels where it needs admin capabilities.
- Keep auto-update disabled in immutable container deployments.
- Rotate the bot token immediately if it is exposed.

## Troubleshooting

### Startup reports missing API or database values

Confirm `API_ID`, `API_HASH`, `BOT_TOKEN`, `DATABASE_URI`, and `REDIS_URI` exist in the current process or `.env`. `API_ID` must be numeric. Run commands from the repository root so Pydantic can find `.env`.

### An environment change has no effect

The setting probably already exists in MongoDB. Open `/bsetting` as the primary admin, update it there, and restart. Connection URIs remain deployment settings and must be valid before `/bsetting` can be read.

### Optional commands do not appear

Verify the corresponding `FEATURE_*` value in `/bsetting`, restart the bot, and allow Telegram time to refresh the command menu. The handler and menu are both constructed at startup.

### Redis connection fails

- Local runtime: confirm Redis is listening and `REDIS_URI` includes the correct host, port, database, username/password, and TLS scheme if required.
- Compose: use the provided service override `redis://redis:6379/0`; `localhost` inside the bot container refers to the bot container, not Redis.
- Hosted Redis: check firewall/IP allowlists and TLS requirements.

The bot intentionally fails startup if its initial Redis `PING` fails, avoiding a partially initialized cache manager.

### MongoDB connection or index creation fails

Check URI escaping, database permissions, network allowlists, TLS options, and free-tier index limits. Optional feature index failures are logged without taking down established flows, but core connectivity is required.

### Auto-indexing does not run

Confirm the bot can read the source channel, the channel is present/enabled in `/list_channels`, and the channel ID uses the full `-100...` form. Check queue/indexing logs and `/performance`.

### Force subscription always denies users

The bot must be able to inspect membership in every `AUTH_CHANNEL` and
`AUTH_GROUPS` entry, and must be an administrator with Invite Users permission
to generate join buttons. Verify all configured IDs/usernames. Use Try Again to
refresh expired links; use `/bsetting` to correct saved targets, then restart.

### Search buttons expire

Search callback sessions last one hour by default. A process/Redis restart or cache cleanup can end them earlier. Generate a new search page instead of extending unknown stale callback state.

### Recommendations are empty or weak

Recommendations need successful searches, displayed result mappings, and file clicks. Build representative activity, then refresh `/recommendations`. User recommendation output is cached for ten minutes but is invalidated by new tracked signals and feedback.

### Docker health check fails after changing the port

`PORT`, the Docker health URL, and the host/container port mapping must agree. Leaving all three at `8000` is the simplest configuration.

## Repository map

| Path | Responsibility |
|---|---|
| `bot.py` | Entry point, configuration adapter, dependency wiring, lifecycle, command scopes, HTTP server. |
| `config/settings.py` | Typed environment configuration. |
| `handlers/` | Telegram message, command, callback, inline, request, filter, and indexing adapters. |
| `core/services/` | Domain workflows and orchestration. |
| `repositories/` | MongoDB entities, queries, caching, and invalidation. |
| `core/database/` | Pools, indexes, retries, multi-database routing, circuit breakers. |
| `core/cache/` | Redis manager, keys, TTLs, serialization, monitoring, invalidation. |
| `core/concurrency/` | Domain semaphore limits. |
| `core/session/` | Redis-backed interaction sessions. |
| `tests/` | Focused regression tests. |
| `docs/architecture/diagrams.md` | Current architecture diagrams. |
| `FEATURE_ROADMAP.md` | Additive feature scope, flags, and rollout record. |
| `CACHE_AUDIT.md` | Cache audit findings and fixes. |
| `BUG_AUDIT.md` | General bug audit findings and fixes. |
| `migrate_media_metadata.py` | Dry-run-capable media metadata migration. |
| `update.py` | Source update, backup, and rollback helper. |
| `start.sh` | Linux/container setup, health check, optional update, and startup wrapper. |
| `Dockerfile` / `docker-compose.yml` | Container image and local production-style stack. |

## Engineering source documents

- [Architecture diagrams](docs/architecture/diagrams.md)
- [Feature roadmap](FEATURE_ROADMAP.md)
- [Cache audit](CACHE_AUDIT.md)
- [Bug audit](BUG_AUDIT.md)

When behavior and documentation disagree, update the relevant source document and code together. Do not silently enable live features to make documentation examples work.

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE).
