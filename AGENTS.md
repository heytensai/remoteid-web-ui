# Agent Guidelines for Remote ID Web UI

## Configuration File Policy

**IMPORTANT**: The `config/web_config.yaml` file is in `.gitignore` and should NEVER be modified directly. It contains user-specific settings and sensitive data like API keys.

**NEVER MODIFY `config/web_config.yaml` — NOT EVEN ONCE. NOT FOR ANY REASON.**

This file is the user's personal, gitignored configuration. Even if it contains stale references after a code rename, schema change, or feature removal — DO NOT fix it. Instead, warn the user that their local config needs updating and tell them exactly what to change. The agent must not touch this file under any circumstances.

**Security Note**: API keys are stored in plaintext in the configuration file. This is a known design decision — environment variable or secrets manager integration is not implemented. Ensure the config file is protected:
- Set restrictive permissions: `chmod 600 config/web_config.yaml`
- Ensure backups of the config directory are encrypted or access-controlled
- Do not share config files between different security contexts (dev/staging/production)

### Correct Workflow for Config Changes

1. **Always edit `default.web_config.yaml`** - This is the template file that IS tracked in git
2. **Never edit `config/web_config.yaml`** - This is the user's local config (not tracked)
3. **If `config/web_config.yaml` becomes inconsistent after a rename/removal** — tell the user what to change, do NOT change it yourself

### Config Files Overview

| File | Purpose | Tracked in Git? |
|------|---------|-----------------|
| `default.web_config.yaml` | Template with defaults and documentation | Yes |
| `config/web_config.yaml` | User's actual configuration | No (in .gitignore) |

### When Adding New Config Options

1. Add the option to `config.py` (WebConfig class)
2. Add the option to `default.web_config.yaml` with comments
3. Update the API endpoint in `app.py` if needed
4. Update this AGENTS.md file

### Current Config Options

- `host` - Web server host (default: "0.0.0.0")
- `port` - Web server port (default: 5000)
- `database_url` - PostgreSQL connection URL (e.g. `postgresql://remoteid:pass@db:5432/remoteid`)
- `map` - Map configuration (center_lat, center_lon, default_zoom, tile_provider — one of `osm`, `esri-satellite`, `opentopomap`; unknown values warn and fall back to `osm`; `enabled_tile_providers` optionally restricts which basemaps Settings offers, omitted/empty = all)
- `default_hours` - Default time window for queries
- `max_positions_per_query` - Limit to prevent browser lag
- `use_metric` - Display units: true=metric (meters), false=imperial (feet)
- `api_keys` - API keys for remote data submission (hot-reloadable)
- `drone_aliases` - Map UAS IDs to friendly names, with an optional `trusted` flag (see "Drone Trust Tiers")
- `waypoints` - Custom map markers (name, lat, lon, icon, color, description, enabled, category)
- `session_detection` - Background session detection settings (enabled, interval, gap_threshold, log_level)
- `proximity_distance` - Distance for drone proximity alerts (meters if use_metric true, feet if false; default: 100)
- `maintenance` - Background maintenance settings (enabled, interval, delete_expired_tokens, delete_expired_login_tokens, delete_orphaned_ephemeral_users)
- `collectors` - Collector positions (name, api_key, color, type, lat, lon, timezone); use GET /api/submit/ping?lat=&lon= for position reporting and `&freqs=` to report monitored frequency bands (e.g. `freqs=2.4ghz,5.8ghz,ble`)
- `timezone` (per-collector) - IANA timezone name (e.g. "America/Denver"). If set, naive timestamps from that collector are converted from this timezone to UTC before storing. (default: None — naive assumed UTC)
- `position_stale_minutes` - Minutes without ping before collector marker turns gray (hot-reloadable)
- `server_url` - Public base URL for notification embeds (hot-reloadable)
- `secure_cookies` - When true, session cookies are marked Secure (set this when serving over HTTPS behind a reverse proxy). Default: false
- `health_check_endpoint` - `/health` monitoring settings: `enabled` (default: false) exposes the endpoint; `detail` (default: false) adds DB size, an estimated record count, and source names. Nested mapping only (the old boolean form is rejected with a warning). (hot-reloadable)
- `notifications` - List of notification targets (name, type, events[], webhook_url). Supported types: discord, ntfy, teams, mqtt. MQTT targets also accept `broker_url` (mqtt:// or mqtts://) and `topic_prefix` (messages publish to `{topic_prefix}/{event}` as JSON), plus optional `username`/`password`. Events: geozone_enter, geozone_exit, new_unknown, new_known, new_trusted, drone_proximity. If empty, notifications disabled. (hot-reloadable)
  - Templates in `templates/notifications/<type>/<event>.j2` are user-customizable. They receive raw values (altitude in meters MSL, height in meters, height_type, lat/lon, use_metric). A Jinja global `format_altitude(altitude, height, height_type, use_metric)` (defined in `notifier.py`) renders a compact display string like `200ft AGL (4500ft MSL)`; use it instead of duplicating unit math in templates. All 5 events carry altitude/height data today, so templates can rely on these fields being present (may be `None` for legacy/absent telemetry — guard with `is defined and is not none`).

## Drone Trust Tiers

Every drone falls into exactly one of three tiers:

| Tier | Meaning |
|---|---|
| `unknown` | No entry in `drone_aliases` |
| `known` | Has an alias, `trusted` is false/absent |
| `trusted` | Has an alias with `trusted: true` — trusted to fly into geozones |

### Config Formats

Both per-entry forms are accepted and normalize to the same internal structure:

```yaml
drone_aliases:
  "12345": "Skydio X10"                    # legacy shorthand -> known
  "67890":
    alias: "DJI Mavic 3"                   # extended form -> trusted
    trusted: true
```

`config.WebConfig._parse_drone_aliases()` parses both into
`drone_aliases: Dict[str, DroneAlias]` (a frozen dataclass of `alias` + `trusted`;
`DroneAlias.trust_level` returns the tier). Malformed entries (non-mapping section,
missing/blank `alias`, non-boolean `trusted`) raise `ValueError` — the same failure
path as other invalid config, so a hot reload keeps the last good snapshot. Unknown
sub-keys are logged and ignored. Legacy shorthand is always untrusted.

### Accessors (use these, not `drone_aliases` directly)

- `get_drone_alias(uas_id)` → `DroneAlias | None`
- `get_drone_name(uas_id)` → alias string, falling back to the raw UAS ID
- `is_drone_known(uas_id)` → has any alias
- `is_drone_trusted(uas_id)` → aliased **and** `trusted: true`
- `drone_trust_level(uas_id)` → `"unknown"` / `"known"` / `"trusted"`
- `drone_aliases_dict()` → JSON-safe `{uas_id: {alias, trusted}}` (what `/api/config` ships)

`DroneAlias`, `DRONE_TRUST_*` constants live in `config.py`.

### Trust Tiers Drive Alerting

Trust now splits new-flight alerts three ways. `AlertEngine._check_new_session()`
looks up `NEW_FLIGHT_EVENT_BY_TRUST[config.drone_trust_level(uas_id)]` and fires
**exactly one** of `new_unknown` / `new_known` / `new_trusted` per flight through
the single `on_new_flight(uas_id, session_id, event_type, first_position)` callback
(there is no per-tier callback). `app.py`'s `_on_new_flight` dispatches to
`NOTIFIER_SERVICE.dispatch(event_type, ...)` and adds `trust_level` to the template
context.

Geozone suppression is per tier and independent: `alerts.skip_known_drones` silences
aliased-but-untrusted, `alerts.skip_trusted_drones` silences `trusted: true`, and
unknown drones always geozone-alert. Neither flag affects the new-flight events.

Cooldowns are keyed per tier event (`cooldown.new_unknown`, `cooldown.new_known`,
`cooldown.new_trusted`). The `sent_alerts` claim key includes the event name, so a
drone promoted to `trusted` mid-session can still raise its own `new_trusted` alert.

The old `new_session` and `unrecognized_drone` names are in `config.REMOVED_EVENTS`
and raise `ValueError` on load — a stale config fails loudly instead of silently
dropping alerts. Unknown event names still warn-and-drop as before.

### Frontend

`/api/config` returns the normalized `{alias, trusted}` objects.
`MapController`/`UIController` expose `getDroneAliasEntry()` (tolerates the legacy
string shape for cached payloads), `getDroneName()`, `isDroneTrusted()` and
`droneTrustLevel()`. The Settings → *Drone Visibility* section has three independent
checkboxes — `showUnknownDrones`, `showKnownDrones` (untrusted aliases only), and
`showTrustedDrones` — persisted in `localStorage.remoteid_settings`. All drone-list
filtering goes through `UIController._isDroneVisible(drone)`; do not re-derive
known/unknown inline (that duplication was removed).

## Base Map Tile Providers

`map.tile_provider` selects the Leaflet basemap. Provider definitions live in the
**JS registry** `MapController.tileProviders` (`static/js/map.js`); the **CSP host
allowlist** lives in `config.TILE_PROVIDER_HOSTS` (`config.py`). The two must stay
in sync — `tests/test_config.py::test_tile_provider_hosts_cover_js_registry` parses
the JS registry and fails if any provider is missing a Python host entry, because
such a provider would be normalized away *and* blocked by the CSP (tiles silently
never load).

| Provider | Notes |
|---|---|
| `osm` | Default. OpenStreetMap standard, native max zoom 19 |
| `esri-satellite` | Esri World Imagery. **Non-commercial use only.** ArcGIS URL ordering is `{z}/{y}/{x}`, not slippy `{z}/{x}/{y}`, and there is no `{s}` subdomain |
| `opentopomap` | Topographic, **native max zoom 17** (CC-BY-SA attribution required) |

### Adding a Provider

1. Add the entry to `MapController.tileProviders` — `label`, `url`, `attribution`,
   `maxNativeZoom`, `invertInDarkMode`. Attribution strings are license-required
   (OpenTopoMap is CC-BY-SA; Esri mandates a long source list) — never blank them.
   `label` is the Settings → Base Map display name and must differ from the key
   (`tests/js/map.test.js` enforces both).
2. Add the matching host to `config.TILE_PROVIDER_HOSTS`.
3. Document it in `default.web_config.yaml`, `README.md`, `DESIGN.md`, and the
   config options list above (each independently restates the list).

### Removing a Provider

Delete it from **both** registries (`MapController.tileProviders` and
`config.TILE_PROVIDER_HOSTS`) — `test_tile_provider_hosts_cover_js_registry`
requires the two to stay identical, and a leftover JS entry with no host entry
is normalized away *and* CSP-blocked.

Then record the withdrawal in `config.REMOVED_TILE_PROVIDERS` with the reason.
Removed providers **warn and fall back to `osm`**, they do *not* raise — unlike
`REMOVED_EVENTS`, a bad basemap cannot break alerting, and raising would reject
the whole config load and discard every other pending hot-reloaded change. The
dedicated mapping exists only so the warning explains *why* ("CARTO now requires
an API key") instead of telling an upgrading operator their config is a typo.
`tests/test_config.py` covers both the fallback and the message.

Withdrawn: `carto-light` / `carto-dark` — CARTO now requires an API key for its
basemaps.

### Runtime Switching (`enabled_tile_providers`)

`map.enabled_tile_providers` (omitted/empty = **all** providers) controls which
basemaps appear in Settings → Base Map. Two config values, two distinct jobs:

- `map.tile_provider` — the **startup default** only. Never mutated at runtime.
- `map.enabled_tile_providers` — the **allowed set**, shipped to the browser as
  `map.enabled_tile_providers` in `/api/config`.

State lives in `MapController`: `enabledTileProviders` (allowed set, from the
server) and `activeTileProvider` (currently rendered). `setTileProvider()` is the
single runtime entry point; it clamps through `_clampToEnabled()` so a stale
`localStorage.remoteid_settings.baseMap` or an admin-disabled provider can never
produce a CSP-blocked basemap — it falls back to `tile_provider`, then to the
first enabled provider. `UIController.setBaseMap()` persists the choice and
re-renders the picker from the provider **actually applied**, so the select can
never disagree with the map.

1. **The CSP `img-src` allowlist is the union of every *enabled* provider's
   hosts**, not the active one (`_csp()` in `app.py`). A runtime switch cannot
   re-request headers, so a provider left out of the union is blocked the moment
   the user selects it. `MapConfig.tile_host_patterns()` builds that union
   (deduplicated — CARTO light/dark share a host).
2. **A configured `tile_provider` is force-inserted into `enabled_tile_providers`.**
   Otherwise the startup basemap's host is absent from the CSP and the map loads
   with no tiles at all.
3. **`_addTileLayer()` reads `activeTileProvider`, not `config.tile_provider`**, and
   `setTileProvider()` gates on `this.map` (not `this.tileLayer`) so a layer that
   failed to materialize cannot lock the user out of switching.

### Rules

1. **The map's own `maxZoom` is shared** (`MapController.tileMaxZoom`, 19) so
   switching providers never changes the map's zoom behavior. A provider's own
   limit goes in `maxNativeZoom`, which makes Leaflet *up-scale* its deepest tiles
   past that level. Setting a lower `maxZoom` instead leaves a blank basemap
   beyond the provider's native limit.
2. **`invertInDarkMode: false`** disables the dark-mode tile-pane filter for that
   layer — required for imagery, which looks wrong inverted. `static/css/style.css`
   overrides the filter for `#map.no-tile-invert`, a class
   `MapController._addTileLayer()` toggles on the map container.
3. **Unknown providers warn and fall back to `osm`** (`MapConfig._normalize_tile_provider`),
   they do *not* raise. Unlike `REMOVED_EVENTS`, a bad tile name cannot break
   alerting, and raising would reject the whole config load — discarding every
   other pending change on a hot reload. `REMOVED_TILE_PROVIDERS` entries take
   the same path but log the withdrawal reason instead of "unknown value".
4. **`CONFIG` is `None` until `_init_app()` runs** (gunicorn imports `app.py`
   first), so `_csp()` falls back to the default provider's host. Never assume it
   is set when reading it outside a request that has initialized.

## Database Schema Versioning

The PostgreSQL database uses a lightweight integer-based versioning system tracked in the `_schema_version` table. Current schema version: **12**.

### How It Works

1. `WebDatabase.__init__()` connects via `psycopg2.pool.ThreadedConnectionPool` and calls `_init_db()` which creates all tables via `CREATE TABLE IF NOT EXISTS`
2. `_ensure_schema_version()` then checks or creates the `_schema_version` table:
   - **Fresh database** — `_schema_version` is created at version 8
   - **Up-to-date database** (version == `SCHEMA_VERSION`) — no action
   - **Stale database** (version < `SCHEMA_VERSION`) — `_migrate()` runs each missing step, then version is bumped
3. The `SCHEMA_VERSION` constant at the top of `database.py` defines the current version

### Fork-Safe Connection Pooling

`WebDatabase.__init__()` creates `ThreadedConnectionPool(0, 10, ...)` (importance: `minconn=0` — no connections opened at import time). Gunicorn runs with `preload_app = True`, so the master imports the app and then `fork()`s workers. Before this fix, the eager pool (`minconn=2`) opened sockets in the master that were inherited by every worker, causing intermittent `PGRES_TUPLES_OK and no message` / `no results to fetch` corruption when multiple processes shared the same connection.

The rule: **`reset_pool()` must be called in `post_fork`** (see `gunicorn.conf.py`) so each worker gets a brand-new lazy pool and never reuses the master's inherited one. `reset_pool()` **replaces the pool reference with a fresh `ThreadedConnectionPool(0, 10)`** and must never call `closeall()`/`getconn()` on the inherited pool:

- `closeall()` permanently marks a psycopg2 pool `closed`, so reusing it raises `PoolError("connection pool is closed")` and every DB request hangs.
- Worse, gunicorn forks the master *while background threads may be touching the pool*, so the inherited `threading.Lock` can be in a **held** state — calling `closeall()`/`getconn()` on it deadlocks the worker forever (worker accepts connections but never serves them → container `unhealthy`).

Because the fresh pool is `minconn=0`, it opens no sockets at reset; the worker's first query connects cleanly. Resolve `app.DATABASE` at *call time* (guard `if app.DATABASE is not None`) — gunicorn imports this config module before `_init_app` runs, so it is `None` at import. Keep any DB pool lazy (`minconn=0`) and reset it (by replacement) after any `fork()`.

### Adding a Future Migration

1. Bump `SCHEMA_VERSION` in `database.py` (e.g., to `9`)
2. Add an `if from_version == N:` block in `_migrate()` (static method on `WebDatabase`) with the required `ALTER TABLE` or other DDL
3. Update this file to document the new version and what changed
4. Add tests in `tests/test_database.py`

**Do NOT** add ad-hoc ALTER TABLE or PRAGMA-based column checks anywhere else — all schema changes go through `_migrate()`.

### Example Migration Stub

```python
@staticmethod
def _migrate(conn, from_version, to_version):
    if from_version == 1:
        cur = conn.cursor()
        cur.execute("ALTER TABLE remoteid ADD COLUMN new_column TEXT")
        from_version = 2
    if from_version == 2:
        ...
    if from_version == 4:
        cur = conn.cursor()
        cur.execute("DROP TABLE IF EXISTS push_subscriptions")
        from_version = 5
```

The `_schema_version` table records each migration step so any gap between the current version and the target is closed in order.

### Migration History

- **v7** (current for `latest_positions` era): adds `idx_sync_log_source`.
- **v8**: adds the `sent_alerts` table and the partial unique index
  `idx_geozone_events_active_unique ON geozone_events(uas_id, geozone_name) WHERE exited_at IS NULL`.
  These back **cross-process alert dedup** — required because gunicorn forks a
  private copy of `AlertEngine` into each worker, so in-memory cooldowns/known-session
  maps are per-process and the same `(uas_id, session_id)` event could fire twice.
  - `sent_alerts` makes session/new-drone alerts idempotent via an atomic
    `INSERT ... ON CONFLICT DO NOTHING` claim on a unique `(alert_type, dedup_key)` constraint
    (`WebDatabase.claim_alert`). Rows are intentionally kept forever — they are
    tiny and the dedup must survive restarts.
  - The partial unique index guarantees at most one active geozone event per
    `(uas_id, geozone_name)`, so `enter_geozone` (INSERT OR IGNORE) returns
    `(event_id, created)` and only the process that actually creates the event
    fires the alert; `exit_geozone` returns the UPDATE rowcount with an
    `exited_at IS NULL` guard so only the first exiter fires.
  - Migration v8 also closes any duplicate active geozone events left behind by
    the pre-fix per-process race before creating the unique index (same cleanup
    runs idempotently in `_init_db()`).
- **v9**: changes the dedup key on the `remoteid` table from `(uas_id, timestamp)`
  to `(uas_id, source, timestamp)`. The old unique index `idx_uas_time_unique`
  wrongly dropped a packet when two collectors (e.g. a 2.4 GHz and a 5.8 GHz
  interface) observed the same drone packet at the same timestamp. Including
  `source` lets each collector keep its own row, which is required for
  per-collector "which collector saw this packet" attribution. Migration v9
  drops the old unique index and recreates it with the expanded key; the live
  `INSERT ... ON CONFLICT (uas_id, source, timestamp)` clauses were updated to
  match.
- **v10**: adds the partial index `idx_remoteid_null_sess_ts` on
  `remoteid(timestamp) WHERE computed_session_id IS NULL`. This turns the
  session scheduler's every-boot `MIN(timestamp) WHERE computed_session_id IS
  NULL` lookup (session_scheduler.py) from a full table scan into an O(1)
  index read — a cold-cache scan of a large `remoteid` table looked like a
  hung web container at "Initializing database". Idempotent; a fresh database
  gets it from the base `_init_db()` block, an existing v9 database gets it
  from the migration.
- **v11**: `sync_log` becomes **one row per source** instead of an append-only
  history. `_update_sync_log()`/`log_submission()` now UPSERT on `source`, so
  `last_sync` records only *when* the source last sync'd (the last-data time
  stays in `remoteid`). `records_imported` is the most recent submission's
  count and is **preserved** when a heartbeat check-in (count 0) arrives.
  Migration v11 collapses any existing duplicate rows (keeping the latest
  `last_sync` per source) and replaces the old `idx_sync_log_source
  (source, last_sync)` composite index with the unique
  `idx_sync_log_source_unique ON sync_log(source)`. The maintenance cleanup
  option (`cleanup_sync_log` / `sync_log_retention_days`) and
  `cleanup_old_sync_log()` were removed — with one row per source the table is
  bounded by the number of sources. Fresh databases get the unique index from
  the base `_init_db()` block directly, which also collapses any leftover
  duplicates before creating it (same idempotent cleanup runs in `_migrate()`;
  the geozone active-events unique index follows the same pattern).
- **v12**: **frequency band attribution**. `remoteid` gains
  `frequency TEXT NOT NULL DEFAULT 'unknown'` and `sync_log` gains
  `frequencies TEXT[] NOT NULL DEFAULT '{}'`. Backend concepts —
  - **Bands** (`config.py`): `FREQUENCY_CANONICAL = ('ble', '2.4ghz', '5.8ghz',
    'unknown')`, `FREQUENCY_ALIASES` (e.g. `2.4`/`2400`/`2400mhz` → `2.4ghz`,
    `bluetooth`/`bt` → `ble`), `normalize_frequency()` returns the canonical
    label, `UNKNOWN_FREQUENCY` for absent/empty input, or `None` for an
    unrecognized *present* value (callers reject the record: per-record error
    `"Invalid frequency: <value>"`). Legacy submissions without a `frequency`
    store `'unknown'`.
  - **Dedup key** becomes `(uas_id, source, frequency, timestamp)`, so one
    collector hearing the same broadcast on 2.4 GHz and 5.8 GHz at the same
    instant keeps **both** rows (the v9 `(uas_id, source, timestamp)` key would
    have dropped the second band). The unique index `idx_uas_time_unique` is
    recreated with the expanded key; the live
    `INSERT ... ON CONFLICT (uas_id, source, frequency, timestamp)` clauses are
    aligned. Migration v12 drops the old index, creates the new one, and
    backfills the two columns (guarded, idempotent).

    **Ordering gotcha (regression, see #186):** `_init_db()` runs its base
    `CREATE INDEX` block *before* `_ensure_schema_version()`, so the base-block
    creation of `idx_uas_time_unique` is guarded by
    `_column_exists(cur, "remoteid", "frequency")`. On a stale (≤v11) database
    the column is absent at that point and the index must be deferred to the
    v12 migration; a fresh database has the column from `CREATE TABLE` and the
    index is created in the base block. Keep the guard — an unconditional
    reference to `frequency` in the base block crashes init with
    `UndefinedColumn` on any pre-v12 database.
  - **Ping reporting** (`GET /api/submit/ping?freqs=`) records the monitored
    bands on `sync_log.frequencies`. `frequencies=None` preserves the stored
    set (plain heartbeat); a provided list — even `[]` — replaces it. Both
    `log_submission()` and `_update_sync_log()` accept the optional param; the
    INSERT path passes `[]` when `None` to satisfy `NOT NULL` while the
    ON CONFLICT `CASE WHEN %s IS NULL` check uses the raw `None`.
  - **Live queries**: the drone/live queries (`_get_drones_query`,
    `get_live_drones`, `get_live_drones_incremental`,
    `get_drones_incremental`) LEFT JOIN LATERAL against `remoteid` to attach a
    per-session `frequencies` array:
    `array_agg(DISTINCT frequency ORDER BY frequency) FILTER (WHERE frequency
    IS DISTINCT FROM 'unknown')` bounded by the session/`rew>` timestamp
    cutoff. Track queries (`get_track`, `get_track_session_positions`,
    `get_track_sessions`) expose the per-row `frequency`.
  - **Track dedup**: `_collapse_multi_source_positions` now collapses runs that
    span ≥2 distinct `(source, frequency)` pairs — so a single collector
    hearing one packet on 2.4 GHz + 5.8 GHz + BLE yields one point — and the
    kept point gains a `frequencies` array (non-`unknown` bands, first-appearance
    order) alongside `sources`. Single-collector hover cadence on one band is
    still untouched.
  - **UI**: `Units.formatFrequency()` maps a band to `"2.4 GHz"` / `"5.8 GHz"` /
    `"BLE"` / `"Unknown"`. Bands appear in track popups (`Bands:` row), the
    detail pane, session-row badges in the sidebar, and the Remote Sources
    footer via `_frequencyLabelsForPositions` (map.js + ui.js, `frequencies`
    array with a `frequency` field fallback). `POST /api/submit` and
    `GET /api/submit/ping` rate limits were raised 30→60/minute (still keyed by
    API key).


### Multi-Collector Track Dedup (Read-Path Only)

Storage keeps one row per `(uas_id, source, frequency, timestamp)` (v12) so each collector's observation — on each band — is attributed. To avoid Nx-redundant track points when several sources see the same broadcast (or one source hears it on multiple bands at once), the **track query methods** (`get_track`, `get_track_session_positions`, `get_track_sessions`) collapse near-simultaneous, near-identical positions via `_collapse_multi_source_positions` (see constants `TRACK_DEDUP_TIME_WINDOW_S` / `TRACK_DEDUP_COORD_EPS` in `database.py`). A group is collapsed only when it spans at least two distinct `(source, frequency)` pairs, so single-collector hover/loiter cadence on one band is never touched. The kept point carries `source` (backward compatible) plus a `sources` array listing every distinct collector and a `frequencies` array of the non-`unknown` bands. Frontend helpers `_collectorNamesForPositions` / `_frequencyLabelsForPositions` (map.js + ui.js) read `sources`/`frequencies` with `source`/`frequency` back-compat fallbacks.

### Frontend Polling (Two Independent Timers)

The frontend runs **two independent pollers** (see `ui.js`):

1. **Drone poller** (`_startPolling`) — adaptive: 10s normally, switching to 2s (`pollFastMs`) only when **new drone UAS IDs** appear (`lastActivityTime`, `_adjustPollTimer`). It hits `POST /api/refresh`.
2. **Collector/source poller** (`_startCollectorPolling`) — a **fixed 10s** cadence (`collectorPollIntervalMs`) that fetches the single `GET /api/sources` endpoint (remote sources bar + collector markers) via `_refreshCollectorStatus`. Collector online/offline status is computed **server-side** (`online`/`kind`/`color`/`position` fields, see #184; `online` from the fresher of `last_sync`/`last_data`, see #171) — the frontend never re-derives it. It is independent of and never influences the drone poller's fast/slow switch (#183).

**Consequence:** `POST /api/refresh` intentionally does **not** include `sources`/`collectors` — collector status is never bundled into the drone poll cycle. If you add collector-status data, fetch it in `_refreshCollectorStatus`, not in `/api/refresh`.

## Code Style Guidelines

- JavaScript: Use single quotes for strings
- CSS: Use 4-space indentation
- Python: Follow PEP 8

**Docker Build Requirements**
- When adding or removing Python files (`.py`), remember to update the Dockerfile COPY command at Dockerfile:16 (currently `COPY requirements.txt .` — only updates the requirements file, not the source code)
- The Docker build does not automatically sync changes to the Python source files; rebuild the container after adding/removing `.py` files: `docker build -t remoteid-web-ui .`

## Unit Display

When displaying distances/altitudes/speeds, always use the `Units` module:

```javascript
// static/js/units.js
Units.formatAltitude(meters)     // Returns "100m" or "328ft"
Units.formatDistance(meters)      // Returns "500 m" or "1,640 ft"
Units.formatSpeed(metersPerSec)   // Returns "50.0 km/h" or "31.1 mph"
```

The underlying data always stays in meters - only display values are converted.

### Python unit conversions

Always use the `FEET_PER_METER` constant from `config.py` — never hardcode conversion factors:

```python
from config import FEET_PER_METER

feet = meters * FEET_PER_METER   # correct
feet = meters * 3.28084          # WRONG — use the constant
```

## XSS Protection

User-controlled data (UAS IDs, session IDs, operator IDs) must ALWAYS be HTML-escaped before inserting into the DOM. Both `MapController` and `UIController` have an `escapeHtml()` method that uses the `textContent` → `innerHTML` round-trip for reliable escaping.

### When to escape

| Scenario | Method |
|----------|--------|
| Template literals building HTML | `esc(userValue)` where `const esc = (v) => this.escapeHtml(v)` |
| Direct `innerHTML` assignment | Convert to DOM methods (`textContent`, `createElement`, `appendChild`) |
| Leaflet popup content | Escape values in the returned template string via `esc()` |

### Rules

1. **Never** interpolate user-controlled data directly into HTML strings or `innerHTML` — always use `escapeHtml()` or DOM manipulation.
2. **Data attributes are safe** when set via `esc()` — the browser auto-decodes them on read via `.dataset.*`.
3. `color` values from `getDroneColor()` are safe (constrained HSL output).
4. Config-supplied `color` fields (waypoints, collectors) are safe because `config._normalize_color()` constrains them to hex/simple named colors at load, and `MapController._sanitizeColor()` / `UIController._sanitizeColor()` re-check at render (defense-in-depth).
5. Formatted values from `Units.*` are safe (numbers with unit labels).
6. If adding a new object/controller, add an `escapeHtml` method following the same pattern.

## CSRF Protection

All POST endpoints in `app.py` are protected by `flask_wtf.csrf.CSRFProtect` (except `/api/submit` which uses Bearer token auth). A CSRF token is generated on the server and sent to the frontend via the `/api/config` response's `csrf_token` field.

### How it works

1. `app.secret_key` is set at startup (from `FLASK_SECRET_KEY` env var or auto-generated)
2. `CSRFProtect` middleware validates all POST/PUT/DELETE/PATCH requests
3. The frontend (`api.js`) reads the token from the config response and stores it as `API.csrfToken`
4. All POST requests from the frontend include the token as the `X-CSRFToken` header
5. The `/api/submit` endpoint is `@csrf.exempt` since it authenticates via API key Bearer token

### Rate Limiting of Submit Endpoints

`/api/submit` and `/api/submit/ping` are rate-limited at `60/minute` **keyed by API key** (Bearer identity, hashed) rather than by IP — see `_api_key_rate_key()` in `app.py`. This lets multiple collectors behind a single public IP (NAT) each have their own bucket instead of exhaustively sharing the per-IP limit (see #185). Requests without a Bearer token fall back to the remote address key.

### When Adding New POST Endpoints

1. Add the route to `app.py` — CSRF protection is automatic
2. If the endpoint is consumed by external services (not the frontend), add `@csrf.exempt` and use an alternative auth mechanism (API key, etc.)
3. Frontend POST calls automatically include the CSRF token via `API._post()`

### Config Options

- `FLASK_SECRET_KEY` — env var for a persistent secret key. **Required in production** (set `FLASK_ENV=production` to enforce). In dev, a random key is auto-generated with a warning.

## Authentication & Authorization

### How Auth Works

The app uses a lightweight token-based auth system:

1. **Session tokens** are stored in `localStorage['auth_token']` and sent as the `X-Auth-Token` header on every API request.
2. **Ephemeral accounts** are auto-created for first-time visitors via `POST /api/auth/anon`.
3. **Pre-created accounts** get a one-time login link via the `flask auth create-user` CLI command.
4. Tokens are stored as SHA-256 hashes in the `auth_tokens` table. Login tokens are single-use.
5. The `before_request` handler reads `X-Auth-Token` and sets `g.current_user` and `g.permissions`.

### Role-Based Access Control

Roles are defined in `default.web_config.yaml`:

```yaml
roles:
  operator:
    permissions:
      - view_map
      - view_drones
      - view_tracks
      - view_operators
      - add_waypoint
      - delete_waypoint
      ...
```

Use `["*"]` for full access. The frontend gates UI visibility via `UIController.hasPermission()`. Backend routes use the `@require_permission()` decorator.

### CLI Commands

```bash
# Create a user with a login link
flask auth create-user --config config/web_config.yaml "Alice" "alice@example.com" operator

# List all users
flask auth list-users --config config/web_config.yaml

# Revoke all session tokens for a user
flask auth revoke-tokens --config config/web_config.yaml 1
```

The CLI initializes the app internally (`_init_app`), so it requires the `--config` flag (or `WEB_CONFIG` env var).

### Auth Endpoints

| Endpoint | Method | Rate Limit | Purpose |
|----------|--------|------------|---------|
| `/api/auth/anon` | POST | 10/min | Create ephemeral account |
| `/api/auth/login` | POST | 5/min | Exchange login token for session |
| `/api/auth/me` | GET | 30/min | Get current user + permissions |
| `/api/auth/logout` | POST | 10/min | Revoke session token |

### When Adding New Permission-Gated Features

1. Add the permission string to the role definitions in `default.web_config.yaml`
2. Add `@require_permission('perm_name')` decorator to backend routes
3. Use `UIController.hasPermission('perm_name')` in frontend to show/hide UI elements
4. Update this AGENTS.md

### Permission Inventory

| Permission | What it gates |
|---|---|
| `view_map` | Map display |
| `view_drones` | Drone markers + sidebar list |
| `view_tracks` | Flight track polylines |
| `view_operators` | Operator markers |
| `view_waypoints` | Waypoint/geozone display |
| `view_sources` | Remote sources bar |
| `view_stats` | Analytics dropdown |
| `view_alert_history` | Alert log modal |
| `view_settings` | Settings panel |
| `use_replay` | Playback controls |
| `export_data` | CSV/GPX/KML export |
| `add_waypoint` | Create waypoints |
| `edit_waypoint` | Modify waypoints |
| `delete_waypoint` | Remove waypoints |
| `add_alias` | Create drone aliases |
| `edit_alias` | Modify aliases |
| `delete_alias` | Remove aliases |
| `receive_notifications` | Enable notifications |
| `manage_collectors` | Collector management |

### Token Storage

- Tokens stored in `localStorage` as `auth_token`
- Sent as `X-Auth-Token` header (NOT `Authorization: Bearer` — that's reserved for API keys)
- SHA-256 hashed before database storage
- Session tokens expire after 90 days
- Login tokens expire after 7 days (one-time use)

### Logging

- Successful login: `INFO` with user name and IP
- Failed login (invalid/expired token): `WARNING` with IP
- Ephemeral creation: `INFO` with name and IP
- Token validation: `DEBUG` only (not visible in production)

## Vendored Frontend Dependencies

Leaflet, Flatpickr, and Font Awesome are **vendored locally** into `static/vendor/` — no CDN URLs at runtime. The CSP restricts script/style/font sources to `'self'` and the map tile hosts only.

### How It Works

- Dependencies are **exact-pinned devDependencies** in `package.json` (locked by `package-lock.json`) — never edit `static/vendor/` by hand.
- `make vendor` runs `scripts/vendor-deps.mjs`, which copies the pinned dist files from `node_modules/` into `static/vendor/` (CSS, JS, Font Awesome webfonts, and each library's LICENSE).
- `make vendor-check` SHA-256-compares `static/vendor/` against `node_modules/` and fails if anything is out of sync. It runs as part of `make test-all` and `make build` — **not** `make test`, since the check only matters after a dependency change.

### Updating a Dependency

```bash
npm install --save-dev --save-exact leaflet@1.9.4
make build          # regenerates static/vendor/ + min/ bundles
git diff --stat static/vendor/   # review exactly what changed
```

1. Bump only the intended package (`--save-exact` pins the version).
2. Rebuild so `static/vendor/` is regenerated from `node_modules/`.
3. Review the `static/vendor/` diff and commit it with the version bump.
4. Re-run `make test-all` (or `make vendor-check`) — `make test` alone skips the
   vendor sync check, so it will not catch a stale `static/vendor/`.

### Rules

1. **Never edit `static/vendor/` by hand** — always regenerate via `make vendor`.
2. **Never add a new CDN URL** to `templates/index.html` — new frontend deps must be vendored the same way (add as an exact-pinned devDependency + a `FILE_MAP` entry in `scripts/vendor-deps.mjs`).
3. **CSP** (`_csp()` in `app.py`) must stay local-first: `script-src 'self'`, `style-src 'self' 'unsafe-inline'`, `font-src 'self'`. Only `img-src` (map tiles) may reference external hosts, and it is built per-request to allow **only** the configured basemap's tile host (see "Base Map Tile Providers").
4. **`static/sw.js`** precaches every vendored asset; when a new asset is added, add it to `PRECACHE` and bump the `CACHE` version so clients re-cache.

## Testing Strategy

Tests live in `tests/` with Python (`pytest`) and JavaScript (`Jest` + `jsdom`) suites.

### When Adding/Changing Code

- **Python backend** — add or update tests in `tests/`. Key areas: config loading (`test_config.py`), database operations (`test_database.py`), API endpoints (`test_app.py`), HTML template rendering via BeautifulSoup (`test_html.py`), and notification template compilation (`test_templates.py`).
- **Notification templates** — `tests/test_templates.py` compiles every `templates/notifications/<type>/<event>.j2` against the real `_jinja_env` from `notifier.py` and guards the directory layout (valid type dirs, valid event filenames, every type covers every `VALID_EVENTS` entry). This exists because `_load_templates()` only *warns* on malformed/skipped templates at runtime, so syntax errors and layout typos are silent failures in production (see #196). Every template must be covered — do not narrow the glob. As a backstop, `dispatch()` logs a warning (once per missing `type/event` key) when a target's template never loaded, so a delivery-time skip is never invisible (see `TestMissingTemplateWarning` in `tests/test_notifier.py`).
- **JavaScript frontend** — add or update tests in `tests/js/`. External dependencies (Leaflet, fetch, flatpickr) are mocked. Only pure functions are tested for `MapController` and `UIController` (map rendering requires a real browser).
- **HTML template** — structural tests in `test_html.py` verify required DOM elements, local vendored asset links, CSP headers, and asset loading.

### Testing Conventions

1. **DB-independent fixtures** — `sample_config_yaml` fixture does NOT connect to PostgreSQL. Tests using `app`, `client`, `db`, `pg_conn`, or `_truncate_db` fixtures are automatically marked as `@pytest.mark.db` and require PostgreSQL. Non-DB fixtures run without PostgreSQL.
2. **API tests** use Flask's test client with `TESTING=True` and `WTF_CSRF_ENABLED=False` (except when explicitly testing CSRF).
3. **JS tests** load source files via `eval` (with `const` stripped) into the `jsdom` global scope. Mock `global.fetch`, `global.L`, and `global.flatpickr` as needed.
4. **HTML escaping** — test that `escapeHtml()` handles `<`, `>`, `&`, `"` via the `textContent` → `innerHTML` round-trip. jsdom escapes `"` as `\"` not `&quot;`, so tests check for `not.toContain('<')` rather than exact equality.
5. **Coverage** — run `make test-py-cov` for Python, `npx jest --coverage` for JS.

## Linting

### Python (Pylint)

- Config: `.pylintrc` at project root (disables docstring, too-many-*, invalid-name, global-statement, etc.)
- Run: `make lint-py` or `env/bin/pylint *.py`
- Inline disables (`# pylint: disable=...`) are acceptable for specific methods

### JavaScript (ESLint)

- Config: `eslint.config.js` (flat config, ESLint v9+)
- Run: `make lint-js` or `npx eslint static/js/`
- Key rules: single quotes, semicolons, `prefer-const`
- Globals: `L`, `flatpickr` (readonly), `Units`, `API`, `MapController`, `UIController` (defined in source files)
- The `no-redeclare` rule is disabled — the project uses global singletons across script-tag-loaded files

### When Adding/Changing Code

Run `make lint` and fix all errors before committing.

### Health Check Endpoint

**`GET /health`**

Monitoring endpoint for health checks and alerting systems.

**Requirements:**
- `web_interface.health_check_endpoint.enabled` must be `true` in config
  (default: `false`)
- `web_interface.health_check_endpoint.detail` (default: `false`) adds DB size,
  an estimated record count, and the source list
- Rate limited to 10/minute
- No authentication required. Keep `detail` off unless exposing database
  statistics and source names publicly is acceptable

**Response (`enabled: true`, `detail: false`):**
```json
{
  "status": "healthy",
  "uptime_seconds": 86400,
  "database": {
    "connection_ok": true
  }
}
```

**Response (`detail: true` additionally):**
```json
{
  "status": "healthy",
  "uptime_seconds": 86400,
  "database": {
    "connection_ok": true,
    "size": "1.2 GB",
    "record_count": 150000
  },
  "sources": [
    {
      "name": "Pi-Field-1",
      "type": "collector",
      "last_sync": "2026-11-01T15:30:00Z",
      "last_data": "2026-11-01T15:30:00Z",
      "total_records": 45000,
      "online": true,
      "frequencies": ["2.4ghz", "5.8ghz"]
    }
  ]
}
```

`record_count` is an estimate from `pg_stat_user_tables.n_live_tup`, not an
exact `COUNT(*)`. Source shaping is shared with `/api/sources`.

**Error responses:**
- `403 Forbidden` when `health_check_endpoint.enabled` is false
- `503 Service Unavailable` with `"status": "degraded"` when the database
  connection fails or a requested detail query fails (this is what lets
  orchestrators mark the container unhealthy)

**Config option:**
```yaml
web_interface:
  health_check_endpoint:
    enabled: false
    detail: false
```

**See issue #151** for implementation details.

### Running

```bash
make test        # Python (no DB) + JS tests (fast local gate)
make test-all    # Complete Python suite + JS + vendor check (requires PostgreSQL)
make test-py     # DB-independent Python tests only
make test-py-db    # PostgreSQL-backed Python tests only
make test-py-all   # Complete Python suite including DB tests (requires PostgreSQL)
make test-js     # JS only
make lint        # All linters
make lint-py     # Pylint only
make lint-js     # ESLint only
```

See `TESTING.md` for details.
