# Development Workflows

## Overview

Development workflow for the Quest project: branching and PRs, pytest, frontend checks, browser end-to-end testing, and dependency audits.

## Branching & Pull Requests

All work lands on `main` through pull requests -- never commit directly to `main`:

1. Branch from up-to-date `origin/main` (e.g. `feat/<topic>` or `fix/<topic>`).
2. Develop and verify in local mode (`python3 run.py`; see [Run Modes](../architecture/run-modes.md)) and run the test suite before committing.
3. Push the branch and open a PR against `main` (`gh pr create`).
4. CI (`.github/workflows/ci.yml`) runs on every PR and push to `main`: backend pytest, frontend checks, and Playwright browser tests run in separate jobs. A PR that touches a dependency manifest or lockfile also gets the dependency audit (see "Dependency Audits" below). Fix a red check before asking for review.
5. A human reviews and merges. Agents open PRs; they do not merge them.

## Key Files

- `tests/test_syntax.py` -- Pytest syntax check: walks the project tree and compiles every `.py` file in memory with `compile()`, grouped by top-level directory
- `tests/` -- Core functional test modules, one per feature area (e.g. `test_edit_workspace_file.py` for the edit tool); browse the directory for the current set
- `plugins/<name>/tests/` -- Each plugin's own test suite (see "Plugin tests" below)
- `tests/migration_support.py` -- The `deployment` fixture behind the `tests/test_*_migration.py` end-to-end Alembic tests: a prod-mode deployment in a temp data dir (env, `config.paths`, encryption key cache, ORM store bindings) that `alembic.command` runs against in the test process with `PRAGMA synchronous=OFF` and a per-worker snapshot cache for explicit past revisions (`"head"` and `cached=False` run uncached); the module docstring has the mechanics
- `tests/authed_get_support.py` -- `mock_httpx_client()`, the recording stand-in for `httpx.AsyncClient` shared by the core and plugin suites that drive `_make_authed_request`
- `tests/route_table_support.py` -- Session-scoped `quest_app_probe` and `quest_route_table` fixtures: read the real `quest.app` once per test run in a subprocess (route table, `/chat*` redirects, `/health` security headers, impersonation guards) because importing `quest` loads every plugin into the process-global registries; cached on disk under a file lock so `pytest -n` workers share a single boot
- `conftest.py` (repo root) -- Session-scoped test encryption key fixture (using fast test Argon2id parameters; production defaults are pinned in `tests/test_encryption.py`) and pytest hook that collects out-of-tree plugin test suites from `QUEST_PLUGIN_PATH` roots
- `pyproject.toml` -- Dev dependency group includes `pytest`, `pytest-xdist` and `pytest-timeout`; `[tool.pytest.ini_options]` sets the per-test timeout

## Syntax Checking

```bash
uv run pytest tests/
```

`tests/test_syntax.py` walks the project tree starting from the repository root, compiles every `.py` file in memory with Python's built-in `compile(..., "exec", dont_inherit=True)` (no `.pyc` files written to disk), and skips the excluded directories defined in its `EXCLUDED_DIRS`. Files are grouped by top-level directory, and all syntax or encoding errors within a group are collected and reported together.

Don't run standalone `py_compile` commands; those are not whitelisted commands and will interrupt the user. Run `tests/test_syntax.py` via pytest instead.

## Pytest Test Suite

Run all tests:

```bash
uv run pytest
```

The test suite requires `uv sync` to install dev dependencies. Tests never call an LLM API; tests that need a database get a throwaway SQLite file from the shared fixture below.

Pytest's `testpaths` (pyproject.toml) covers both `tests/` and `plugins/`, so a bare `uv run pytest` runs the core suite plus every in-tree plugin's tests. Passing explicit paths runs exactly those (`uv run pytest tests/` no longer covers plugin tests).

### Running in parallel

`uv run pytest -n auto` runs the suite across one worker process per CPU core with [pytest-xdist](https://pytest-xdist.readthedocs.io/) (dev dependency group); CI uses it. A bare `uv run pytest` stays serial (`-n` is not in `addopts`), so `--durations`, `-x` and debugger sessions behave as usual. xdist requires every worker to collect the same test ids, so a `parametrize` whose values are computed at import time (bytes carrying a timestamp, `uuid4()`, random data) needs explicit `ids=[...]`; `tests/test_image_sanitizer.py` shows the pattern.

### Stuck tests

A test that is still running after 120 seconds is failed by [pytest-timeout](https://github.com/pytest-dev/pytest-timeout) (dev dependency group; `timeout` in pyproject.toml): the failure names the test and prints the stack of every thread, and the rest of the run carries on, under xdist too. The limit is far above the slowest test, so it only fires on a test that is blocked. A test that needs longer sets its own limit with `@pytest.mark.timeout(<seconds>)`; `-o timeout=0` switches the limit off for a debugger session. The backend CI job additionally has `timeout-minutes: 20` as a backstop for a stall outside any single test.

A test that types into a pty must wait until the code under test has switched the terminal mode before it writes: a mode switch with `TCSAFLUSH` discards input that arrived earlier, and the read then blocks forever. `_wait_until_reading()` in `tests/test_encryption.py` shows the pattern.

### Database-backed tests

Store and route tests that need real rows use the `isolated_db` fixture (defined in `tests/db_support.py`, exposed through `tests/conftest.py`). It gives each test a fresh SQLite file under `tmp_path` cloned via `shutil.copyfile()` from a per-worker session template built once from the already-imported `db.models.Base` (no module reloads and no per-test `create_all()`), installs the same per-connection PRAGMAs as `db/engine.py` (`foreign_keys=ON`, WAL, `busy_timeout=5000`) except `synchronous=OFF` (throwaway test databases skip per-commit fsync), and monkeypatches `db.engine` (`ASYNC_DATABASE_URL`, `async_engine`, `AsyncSessionLocal`) and every store module in `SESSION_LOCAL_MODULES` to point at the temp database. `config.paths.DATABASE_PATH` is patched too. A test file builds its own fixture on top to pick the stores it returns:

```python
@pytest.fixture()
def _isolated_db(isolated_db):
    import db.action_request_store as store_mod

    return store_mod, isolated_db.models
```

The yielded `IsolatedDb` object carries `path`, `engine` (lazy sync engine, for raw SQL inspection), `async_engine`, `AsyncSessionLocal`, `models`, `seed` (when built from a seeded template), and a `patch(*modules)` helper for a module outside the default list that binds its own `AsyncSessionLocal`. Fixtures that need fixed seed rows or extra DDL (such as FTS5 tables/triggers) on every test use `isolated_db_context()` with `template_name` and `seed_fn` (backed by `clone_seeded_template_db()`): `seed_fn(sync_engine)` runs once per worker process and each test clones the pre-seeded SQLite file with a deep copy of the returned metadata on `.seed`. Teardown restores lazily-imported `AsyncSessionLocal` bindings and disposes both engines so `aiosqlite` worker threads never leak. Inside a test, `from db.engine import AsyncSessionLocal` resolves to the test factory. `SESSION_LOCAL_MODULES` is the explicit list of modules that import `AsyncSessionLocal` from `db.engine`; a new store module is added there. Plugin suites import the fixture or `isolated_db_context` from `tests.db_support`. Tests that patch `chat.storage` directories (`CHATS_DIR`, ...) set them on `chat.storage` itself, which binds them at import time.

### Plugin tests

Plugin-specific tests live in the plugin's own directory, not in `tests/`:

- `plugins/<name>/tests/` holds the suite, with an `__init__.py` (both the plugin directory and its `tests/` directory are packages, so test module names stay unique across plugins) and a `conftest.py` that builds the plugin's registration fixture from the shared factory:

  ```python
  from pathlib import Path

  from tests.plugin_support import plugin_fixture

  my_plugin = plugin_fixture(Path(__file__).resolve().parent.parent)
  ```

  The fixture imports `plugin.py` the way the loader does, registers the manifest into the live registries for the test, and unregisters it on teardown via `config.plugins.unregister_plugin()` (the maintained inverse of `register_plugin()`).
- Core cross-cutting tests that need a real plugin registered (connector rows, dispatch tables, the action-request schema) stay in `tests/` and use the same-named fixtures from `tests/conftest.py`.
- **Out-of-tree plugins**: when `QUEST_PLUGIN_PATH` names extra plugin roots (see [Plugins](../architecture/plugins.md)), a bare `uv run pytest` from the repo root also collects `<root>/<name>/tests/` for every plugin directory there that has one (repo-root `conftest.py`; explicit path arguments disable the auto-append). Out-of-tree suites follow the exact same layout and conftest recipe -- `pythonpath` in pyproject.toml keeps the repo root importable so they can import quest modules and `tests.plugin_support`.

## Frontend Checks

Run from `frontend/`:

```bash
cd frontend
npm run typecheck   # tsc -b: type errors in src/, e2e/, and Vite/Vitest config
npm run lint        # eslint .: TypeScript + React hook rules
npm test            # vitest run: unit tests under jsdom
npm run build       # tsc -b && vite build: what run.py ships
```

The `frontend` CI job runs `typecheck`, `lint`, and `npx vite build` concurrently (avoiding a duplicate `tsc -b`), followed by `test`.

### Typecheck

`frontend/tsconfig.json` is a solution file (`files: []` plus project references), so a plain `tsc` checks nothing and exits 0. `npm run typecheck` runs `tsc -b`, which builds both referenced projects: `tsconfig.app.json` covers `src/` (including the test files) and `tsconfig.node.json` covers `vite.config.ts`, `vitest.config.ts` and `themeOverridePlugin.ts`. Both have `noEmit`; the only output is the incremental `.tsbuildinfo` under `node_modules/.tmp/`. `npm run build` runs the same `tsc -b` before Vite.

### Lint

`npm run lint` runs ESLint over every `.ts`/`.tsx` file with `frontend/eslint.config.js`: `@eslint/js` recommended, `typescript-eslint` recommended and `eslint-plugin-react-hooks` recommended. Errors fail CI; `react-hooks/exhaustive-deps` is a warning and is reported but does not fail the job.

`eslint-plugin-react-hooks` 6+ also ships rules derived from the React Compiler (`set-state-in-effect`, `refs`, `immutability`, `preserve-manual-memoization`). This build does not use the compiler and the codebase relies on idioms those rules forbid (latest-value refs assigned during render, modals resetting local state when opened, hand-rolled memoization), so they are switched off in `eslint.config.js` with a comment explaining why. Turning them on is a behaviour-affecting refactor to do on its own. Do not add further blanket exceptions; a one-off `// eslint-disable-next-line <rule> -- <reason>` at the site is the way to document a deliberate violation.

### Tests

Frontend unit tests run with [Vitest](https://vitest.dev/) under jsdom (`frontend/vitest.config.ts`, kept separate from `vite.config.ts` so the build-only plugins stay out of the test pipeline), with React Testing Library for hooks and providers. Test files live beside the code they cover as `*.test.ts` / `*.test.tsx` under `frontend/src/` and are type-checked by the app tsconfig. Mock the API client (`src/api/client`) and the realtime singletons (`src/services/*`) with `vi.mock`; the existing hook tests (`src/hooks/*.test.tsx`) and the context boundary test (`src/contexts/AppProviders.test.tsx`) show the pattern. `npm test` runs once and exits (`vitest run`); use `npx vitest` for watch mode. A code-split component ([Frontend -- Build and Serving](../architecture/frontend.md#build-and-serving)) renders a tick after its host, so tests await it with `findBy*`; a `vi.mock` of its module still applies to the dynamic import.

The realtime path has its own suites, each driving the exact envelopes the server publishes (see [Realtime](../architecture/realtime.md)):

- `src/services/WebSocketManager.test.ts` -- send receipts: the `client_send_id` stamp on `send_message`, the 15 s `send_message_accepted` window, the `not_connected` / `unconfirmed` failed states with Retry / Discard, late receipts, `send_message_rejected` rollback and the `run_active` reconcile on `subscribed` acks.
- `src/services/PersistentWebSocket.test.ts` -- reconnect / catchup at the socket level with a scripted fake `WebSocket` and fake timers: the per-conversation `last_seq` recorded from `message_appended` / `subscribed`, persisted to sessionStorage and re-sent on every `subscribe` after a drop, exponential backoff, the liveness watchdog and the discarded-socket guard.
- `src/hooks/useConversation.test.tsx` -- what the hook does with the server's verdict: `catchup` rows inserted by seq with optimistic-bubble reconciliation, `resync` (ack mode or the server-pushed event) refetching the conversation, `message_appended` tail fetches deduped by seq.

## Browser End-to-End Tests

`frontend/e2e/` contains Playwright tests against the real FastAPI app and built frontend, separate from Vitest's jsdom suite. Configuration and browser projects live in `frontend/playwright.config.ts`; browser code is type-checked through `frontend/tsconfig.e2e.json`. Use Node 24, `uv sync --locked`, and `npm ci` in `frontend/`; install Chromium with `npx playwright install chromium` there (`--with-deps` on Linux).

From `frontend/`, `npm run test:e2e` builds the app and runs the suite. Playwright arguments pass through, for example `npm run test:e2e -- --project=chromium` or `--headed`. `npm run test:e2e:report` opens the HTML report. The `e2e` CI job caches `~/.cache/ms-playwright` keyed on the `@playwright/test` version (installing OS libraries with `playwright install-deps chromium` on cache hit), builds with `npx vite build` (the `frontend` job covers `tsc -b`), runs `npx playwright test`, and uploads reports and failure traces/screenshots as the `playwright-results` artifact.

The launcher (`frontend/e2e/server.py`) snapshots tracked source and non-ignored additions into a temporary runtime with its own database, files, configuration, and home directory. It excludes developer credentials and sanitizes the process environment, then runs real migrations and `scripts/seed_local.py --minimal` (seeding canned accounts and sample conversations while skipping bulk local-demo fixtures). It bypasses `run.py` to avoid shared dev-config imports and container builds; shutdown removes the runtime. Ignored source files are not staged. `QUEST_E2E_PORT` selects a dedicated loopback port (with its adjacent sandbox port); Playwright refuses to reuse an existing server.

Mutation fixtures use unique accounts; seeded content supports transcript/search tests. The launcher's fixed per-user gates let enabled and denied Docs/Tables tests run concurrently without changing global settings. Tests exercise persistence through reloads and real API requests rather than intercepting them. They do not validate Google OAuth, live model generation, external connectors, or sandbox execution; those require a separate credentialed integration environment.

## Dependency Audits

`.github/workflows/audit.yml` checks both locked dependency sets against the public advisory databases: [pip-audit](https://pypi.org/project/pip-audit/) over the export of `uv.lock` (all groups) and `npm audit` over `frontend/package-lock.json` (dev dependencies included, failing at moderate or above). It runs on PRs and pushes to `main` that change `pyproject.toml`, `uv.lock`, `frontend/package.json` or `frontend/package-lock.json`, and every Monday regardless, so an advisory published against unchanged pins still turns `main` red. Locally:

```bash
uv export --frozen --all-groups --no-emit-project --no-hashes -o /tmp/req.txt && uvx pip-audit -r /tmp/req.txt --no-deps
cd frontend && npm audit --audit-level=moderate
```

Pins do not move on their own. `uv lock` keeps every existing pin, and the `exclude-newer` quarantine in `pyproject.toml` only holds back releases younger than a week, so a transitive package stays where it was first locked until someone bumps it. To clear a finding:

- Python: `uv lock --upgrade-package <name>` for each flagged package, then `uv sync --locked --all-groups` and the test suite. Prefer that over `uv lock --upgrade`, which moves everything at once. If the fix is younger than the quarantine, add the package to `exclude-newer-package` in `pyproject.toml` with the date it needs, and delete the entry once the fix is a week old.
- Node: `npm audit fix` in `frontend/` when it resolves without a major bump; otherwise bump the dependency in `package.json`.
- Unreachable or already mitigated: add the advisory's GHSA id to the `--ignore-vuln` list in the workflow, with a comment saying why and pointing at the mitigation. An ignore needs a reason a reviewer can check; "no fix yet" alone is not one, since the audit is what tracks that.

## Releases

Releases are marked by annotated git tags named `v<MAJOR>.<MINOR>.<PATCH>` (pre-releases: `v1.4.0-rc1`). The tag is the single source of truth: nothing in the tree is bumped, and the running server derives its version from the nearest reachable tag at startup.

The `v*` tag namespace is reserved for releases and protected on GitHub by the "release tags" ruleset (`.github/rulesets/release-tags.json`, importable via the repo's Rules settings; applied to the public repo): creating, moving, deleting and force-pushing any `v*` tag is restricted to the maintainers on the ruleset's bypass list. Consequences:

- Never name a non-release tag `v...`; the resolver only honours `v<semver>` but the ruleset blocks every `v*` push.
- A pushed release tag is immutable. A bad release gets a new patch release (`v1.4.1`), never a re-pointed `v1.4.0`.
- Only a maintainer on the bypass list can push the tag. Anyone else runs the script with `--no-push` (or lets the push fail -- the tag stays local and the script explains why) and hands the tag to a maintainer.

- Every release has highlights: a short markdown bullet list of the user-visible changes, one line per feature area, written from the merged PRs since the previous release tag (`git log <previous-tag>..origin/main --oneline`). Preview the highlights with a maintainer before tagging, since a pushed tag cannot be changed.
- Cut a release with `scripts/tag_release.py` from a clean, up-to-date `main` checkout, passing the highlights with `-F <file>` (or `-m <text>`); the script refuses to tag without them:

  ```
  uv run python scripts/tag_release.py 1.4.0 -F highlights.md            # explicit version
  uv run python scripts/tag_release.py --next minor -F highlights.md     # bump the latest tag
  uv run python scripts/tag_release.py 1.4.0 -F highlights.md --no-push  # tag locally, push later
  ```

  The script refuses to tag a dirty tree, a branch other than `main`, a HEAD that differs from `origin/main`, or a version that is not greater than the latest existing release tag (`--force` overrides all four). It creates the annotated tag, with `Quest v<version>` as the subject and the highlights as the body, and pushes it to `origin`.
- Pushing the tag triggers `.github/workflows/release.yml`, which publishes a GitHub Release whose notes are the tag's highlights under a "Highlights" heading, followed by GitHub's generated list of the merged PRs since the previous release tag (pre-release tags are marked as such).
- `config/version.py` resolves the release at process startup: `git describe --tags --match 'v[0-9]*'` for the nearest tag, the commit distance to it, the tag's date, and the HEAD hash. The result is exposed on the unauthenticated `GET /app/api/version` (`version`, `tag`, `released`, `commits_since_tag`, `git_hash`), printed by `run.py` in the startup banner (`Release: v1.4.0 (1a2b3c4)`), and shown in Settings > About. A checkout at the tag reports `1.4.0`; one that has moved past it reports `1.4.0+3.g1a2b3c4` and the About section adds a "N commits past release" note; an untagged checkout (or one without `.git`) reports `version: null` and About falls back to "unreleased (<short hash>)".
- Deployments must have the tags available: `git fetch` brings in tags reachable from the fetched commits, but a clone made with `--no-tags` or `--depth` will show as unreleased until `git fetch --tags` runs.

## Constraints

- Syntax checking validates compilation only, not runtime correctness (missing modules, undefined names pass)
- Only `.py` files are checked by the syntax test; frontend TypeScript/React files are covered by the separate frontend checks above

## Design Decisions

**Why built-in `compile()` instead of a linter?**
Fast, zero-dependency syntax gate catching parse errors before production. Linting is a separate concern. Standard library only means it runs anywhere Python is installed.

**Why exclude `data/` and `devplans/`?**
`data/` contains runtime artifacts and may contain Python files written by Gemini into conversation workspaces. `devplans/` contains planning documents. Neither is project source code.

