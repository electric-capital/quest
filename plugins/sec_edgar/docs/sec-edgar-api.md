# SEC EDGAR API

## Overview

Read-only access to US Securities and Exchange Commission EDGAR data -- company submission/filing history, filing documents and exhibits, XBRL financial facts, and optional full-text search -- packaged as the in-tree `plugins/sec_edgar` plugin (plugin id `sec_edgar`; see [Plugins](../../../docs/architecture/plugins.md)).

The plugin contributes no tools and no action requests. Every read is a plain GET the model composes through `authed_get` against three plugin-registered service entries, guided by the `system:sec_edgar` skill: structured submissions and XBRL data on `https://data.sec.gov/...`, the two static ticker→CIK map files and filing archives on `https://www.sec.gov/...`, and optional EDGAR full-text search on `https://efts.sec.gov/...`.

The SEC EDGAR API is free, public, and requires **no authentication** and no per-user connection (`user_connection=None`, so no Data Connections row). The plugin declares a single optional boolean admin setting (`full_text_search_enabled`, OFF by default) via `credential_schema` in Settings > Service Credentials (`data/service_credentials/sec_edgar.json`): turning it on enables `efts.sec.gov` and appends the EFTS guidance to `system:sec_edgar`. Submissions, XBRL data, ticker maps, and filing archives are always enabled regardless of that setting.

## Key Files

| File | Description |
|------|-------------|
| `plugins/sec_edgar/manifest.py` | The manifest: `full_text_search_enabled` admin `CredentialField`, the `data.sec.gov`, `www.sec.gov`, and gated `efts.sec.gov` service entries (plain hostname keys, `allowed_endpoints` regexes, SEC `User-Agent` `default_headers`), the no-auth `load_sec_edgar_credentials()` / `inject_no_auth()` pair, and the ungated `system:sec_edgar` skill |
| `plugins/sec_edgar/instructions.md` | Always-on `system:sec_edgar` skill content: `data.sec.gov` and `www.sec.gov` host overview, CIK formatting rules, ticker→CIK lookup, `/Archives/edgar/data/` document/exhibit access, `output_file` guidance, rate limit, and example tool calls |
| `plugins/sec_edgar/instructions_efts.md` | Optional EFTS full-text search section dynamically appended to `system:sec_edgar` when `full_text_search_enabled` is turned on |
| `plugins/sec_edgar/tests/` | Allow-list, gating, and request tests (`test_sec_edgar_services.py`), manifest shape, admin setting, skill visibility, and the `/me` aggregate (`test_sec_edgar_manifest.py`) |
| `config/plugins.py` | `plugin_is_connectionless()` / `connectionless_plugin_ids()`: the loader-side notion of a plugin with no per-user `user_connection`, consumed by `GET /me` (see below) |

## No Authentication

The SEC EDGAR API needs no credentials, so all three hosts are modelled as no-auth entries sharing the plugin's loader and injector:

- **No-arg `None` loader:** `load_sec_edgar_credentials()` is a synchronous, no-argument function that returns `None` (matching the call shape of the CoinGecko key loader rather than the per-user `async (user)` loaders).
- **No-op injector:** `inject_no_auth()` is used as `inject_auth`. `_make_authed_request()` always invokes `inject_auth` even when the loaded credential is `None`, so the no-op injector makes that call harmless rather than special-casing the code path.
- **`requires_user` deliberately unset:** none of the entries sets `requires_user`. The missing-credentials guard in `_make_authed_request()` only fires when `credentials is None and requires_user`, so leaving `requires_user` unset lets the `None` credential flow past the guard instead of being treated as a missing-credentials error.
- **No `retry_on_401`:** there is no token to refresh, so the 401-retry branch is not enabled.
- **`default_headers` -- SEC `User-Agent` requirement:** SEC's fair-access policy returns HTTP 403 to any request lacking a descriptive `User-Agent` (name + contact). All three entries set `default_headers` with `SEC_USER_AGENT` so the header is injected on every request below caller-supplied headers in precedence -- the same mechanism GitHub and Federal Register use. This is **not** a custom injector; it rides on the existing `default_headers` merge. The model does not (and should not) set the header itself.

See [Authenticated External API Requests](../../../docs/architecture/gemini-api.md#authenticated-external-api-requests-authed_get) for the service registry schema, the credential-loading flow, and the `default_headers` merge precedence that the no-auth path reuses.

## Connected-Services Gate

The plugin exposes a single boolean admin setting (`full_text_search_enabled`, OFF by default) through `credential_schema` (Settings > Service Credentials > SEC EDGAR, stored in `data/service_credentials/sec_edgar.json`). Flipping it takes effect immediately without a server restart:

- **`efts.sec.gov` runtime gate:** the `efts.sec.gov` entry registers `is_enabled=is_full_text_search_enabled` in `chat/gemini_api/authed_get.py`. While off, `_make_authed_request()` rejects requests to `efts.sec.gov` before any network I/O and omits the host from unknown-host error lists.
- **Dynamic skill content:** `_sec_edgar_skill_content()` always returns `plugins/sec_edgar/instructions.md` and appends `plugins/sec_edgar/instructions_efts.md` only when `is_full_text_search_enabled()` is true. The skill itself stays ungated (`requires=None`) so submissions, XBRL, and filing archives are always visible and loadable for every user.
- **First-run Settings nudge (`GET /me`):** because `user_connection` is `None`, `config.plugins.plugin_is_connectionless()` returns true for `sec_edgar`. `chat/routes/user.py` skips `connectionless_plugin_ids()` when computing `has_any_service_connected`, so enabling the admin setting never suppresses a fresh user's "nothing connected yet, open Settings" nudge.

## Service Entries (via `authed_get`)

SEC EDGAR reads use `authed_get` with the full API URL. The three entries in `plugins/sec_edgar/manifest.py` gate access via `allowed_endpoints` regex validation -- requests to non-matching paths are rejected. See that file for the exact pattern lists and `plugins/sec_edgar/instructions.md` (plus `plugins/sec_edgar/instructions_efts.md` when enabled) for the LLM-facing documentation. None of the entries defines `allowed_post_endpoints`, so `authed_post` rejects every POST to all three hosts.

### Hosts and Path Gating

All three entries use a **plain hostname key with no `path_prefix`**. Unlike Federal Register (whose entire JSON surface lives under `/api/v1`), `data.sec.gov` and `www.sec.gov` each serve multiple distinct path roots, so path scoping is done entirely by the `allowed_endpoints` regexes rather than a prefix:

- **`data.sec.gov`** (submission + XBRL data, always enabled): allow-lists entity submissions, submission spillover files, `companyconcept`, `companyfacts`, and `frames` JSON paths, pinning the CIK segment to `CIK` plus exactly 10 zero-padded digits (`CIK0000320193`).
- **`www.sec.gov`** (ticker→CIK maps + filing archives, always enabled): allow-lists the two static ticker→CIK map files under `/files/` plus filing documents, exhibits, and directory manifests under `/Archives/edgar/data/<cik>/...` (with a numeric CIK segment, e.g. `320193`, covering accession directories, primary documents, exhibits, `index.json`, and nested XSLT paths). The rest of `www.sec.gov` (the human-facing site, `/cgi-bin/browse-edgar`, `/ix`, other `/files/` files, and sibling `/Archives/edgar/` index trees) is not proxied.
- **`efts.sec.gov`** (full-text search, disabled by default): restricted to `/LATEST/search-index` and gated at request time by `is_full_text_search_enabled()`.

### Ticker → CIK Resolution and CIK Formatting

Every `data.sec.gov` path requires a 10-digit zero-padded CIK with the `CIK` prefix (`CIK0000320193`), whereas `/Archives/edgar/data/<cik>/...` paths use an unpadded numeric CIK (`320193`) and EFTS `ciks=` takes a 10-digit zero-padded CIK without the `CIK` prefix. The `data.sec.gov` allow-list regexes enforce the 10-digit padding so a non-padded value like `CIK320193` is rejected before any upstream call.

To resolve a stock ticker to a CIK without leaving `authed_get`, the two SEC ticker→CIK map files on `www.sec.gov` are allow-listed. Because those files are large, the skill directs the model to stream them with `output_file` (written under the hidden `.responses/` workspace subdirectory), look up `cik_str`, and format it for the target host.

### Large Responses

Filing documents (HTML/XML/TXT), `companyfacts`, busy-filer `submissions`, the ticker→CIK maps, and EFTS `search-index` responses regularly exceed the ~3 KB `authed_get` size gate and return `response_too_large` if fetched inline. EDGAR endpoints do **not** support a `fields[]`-style trimmer, so `output_file` (which writes the body under `.responses/` and bypasses the size gate) is the primary tool for large payloads; the skill also directs the model to prefer `companyconcept` (one metric) over `companyfacts` (everything) when only one value is needed. See [Large Response Protection](../../../docs/architecture/gemini-api.md#large-response-protection).

## Skill

`system:sec_edgar` (`plugins/sec_edgar/instructions.md`, plus `plugins/sec_edgar/instructions_efts.md` when full-text search is enabled), ungated: registered through the plugin's `system_skills` with `requires=None`, so it is enumerated in the always-on system-skill bullet list for every user and loaded on demand via `load_skills(skill_ids=["system:sec_edgar"])`. See [Skill Library Architecture -- System Skills](../../../docs/architecture/skill-library.md#system-skills). The core `authed_get` tool description and the system prompt name SEC EDGAR only as an example of a plugin-registered host; the endpoint detail lives in the skill.

## Constraints

- **Read-only:** only the GET paths on the `allowed_endpoints` lists are reachable; there is no POST allow-list and there are no SEC EDGAR write operations.
- **Path-gated by regex:** only the allow-listed `data.sec.gov` paths, the two `www.sec.gov` map files plus `/Archives/edgar/data/<cik>/...`, and (when enabled) `efts.sec.gov/LATEST/search-index` are proxied; all other paths on all three hosts are rejected.
- **Full-text search opt-in:** `efts.sec.gov` is disabled by default and requires an admin to enable `full_text_search_enabled` in Settings > Service Credentials > SEC EDGAR.
- **No per-user authentication:** no per-user connection or Data Connections entry; core submissions, XBRL, and filing archive reads are always available.
- **`User-Agent` required:** SEC returns HTTP 403 without a descriptive `User-Agent`; the server injects `SEC_USER_AGENT` via `default_headers` on all three entries.
- **CIK format:** `CIK` + 10-digit zero-padded on `data.sec.gov` (`CIK0000320193`, not `CIK320193`), unpadded numeric under `/Archives/edgar/data/<cik>/...`.
- **Size gate:** responses over the ~3 KB `authed_get` size gate (notably filing documents, `companyfacts`, busy-filer `submissions`, ticker maps, and EFTS results) must be written to the hidden `.responses/` workspace subdirectory with `output_file`; EDGAR has no `fields[]`-style trimmer.
- **Rate limit:** SEC's fair-access policy caps usage at 10 requests/second. This is documented in the skill but **not enforced** in code.
- **Not in public projects:** plugin services are blocked there like every other plugin surface (`authed_get` is not in the public tool tier at all).
- **Removable:** deleting (or not shipping) the plugin directory removes all three hosts, the admin setting card, and the skill; nothing in core references them.

## Design Decisions

**Why a plugin for a public API with one optional admin setting?**
The integration is three registry entries, a skill, and a single boolean `credential_schema` toggle -- all carried by the plugin manifest. Packaging it keeps the core `_SERVICE_REGISTRY` and skill catalog free of integration-specific entries and lets a deployment drop the integration by removing a directory.

**Why gate `efts.sec.gov` via `credential_schema` and `is_enabled` instead of a core feature gate?**
Plugin settings belong in the plugin's own `credential_schema` (rendered generically in Settings > Service Credentials) so core `config/feature_gates.py` never names a plugin. An `is_enabled` predicate on the `authed_get` service entry lets the admin switch take effect at request time without restarting the server or unloading the always-on `data.sec.gov` and `www.sec.gov` entries.

**Why no `connected_services` gate on the skill?**
Submissions, XBRL data, and filing archives require no setup, so `system:sec_edgar` stays ungated (`requires=None`) and dynamically appends `instructions_efts.md` only when `full_text_search_enabled` is on.

**Why does `GET /me` skip plugins with `user_connection is None`?**
`has_any_service_connected` drives the frontend's first-run nudge to open Settings. A plugin with no per-user `user_connection` -- even one with an optional admin settings card -- has nothing for an end user to connect, so `plugin_is_connectionless()` checks `user_connection is None`.

**Why `authed_get` instead of proxy endpoints or tools?**
SEC EDGAR reads are standard public API GET requests. Using `authed_get` avoids dedicated proxy endpoints, reuses the shared `allowed_endpoints` path gating, runtime `is_enabled` gating, and large-response protection (`output_file` streams HTML/XML/JSON bodies straight to disk), and aligns SEC EDGAR with the same pattern used by Google services, Airtable, GitHub, Tailscale, and Federal Register.

**Why a no-auth service instead of skipping credential handling?**
`_make_authed_request()` always loads credentials and invokes `inject_auth`. Rather than branch the shared code path for an unauthenticated host, the service supplies a `None`-returning loader and a no-op injector and leaves `requires_user` unset, so the generic flow runs unchanged and the `None` credential never trips the missing-credentials guard.

**Why plain hostname keys (no `path_prefix`)?**
Unlike Federal Register's single `/api/v1` JSON surface, `data.sec.gov` and `www.sec.gov` each serve multiple distinct path roots (`/submissions/` + `/api/xbrl/...`, `/files/` + `/Archives/edgar/data/...`). Using bare hostname keys across all three SEC entries keeps the manifest uniform and puts all path scoping in `allowed_endpoints`.

**Why narrow `www.sec.gov` to `/files/company_tickers*.json` and `/Archives/edgar/data/<cik>/...`?**
Ticker→CIK resolution needs the two static JSON files under `/files/`, and reading actual filings, exhibits, and `index.json` manifests requires `/Archives/edgar/data/<cik>/...`. Restricting the allow-list to those paths (plus URL normalization's dot-segment rejection in `chat/gemini_api/authed_get.py`) keeps the human website, `/cgi-bin/browse-edgar`, `/ix`, and other `www.sec.gov` trees unreachable.

**Why inject `User-Agent` via `default_headers` instead of a custom injector?**
SEC's `User-Agent` requirement is a static header, not a per-request credential. The existing `default_headers` merge already injects static headers below caller headers in precedence (as GitHub and Federal Register do), so reusing it avoids adding a bespoke injector.
