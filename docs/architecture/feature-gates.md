# Feature Gates

## Overview

Feature gates are **server-global, admin-controlled on/off switches for optional features**. Every gated feature is off by default; an admin turns it on for the whole instance from the desktop-only **Settings > Features** section. Gated features: `user_subagents` (cross-user subagents, [user-subagents.md](user-subagents.md)), `voice_input` (dictated prompts transcribed server-side on Vertex, [voice-input.md](voice-input.md)), `browser` (the headless browser for public projects and public AutoProjects, [public-browser.md](public-browser.md)), `video_rendering` (HTML pages rendered into videos, [video-rendering.md](video-rendering.md)), `dreaming` (offline reviews of users' saved memories, [dreaming.md](dreaming.md)), and `autoprojects` (long-lived AutoProjects answered by fresh-context runs, [autoprojects.md](autoprojects.md)).

Features in `PER_USER_ACCESS_FEATURES` (`config/feature_gates.py`) additionally support **per-user access**: an enabled gate can be open to all users or restricted to an `allowed_users` email list (case-insensitive). For a user outside the list the gate behaves exactly as if it were closed, at every enforcement point. `user_subagents` deliberately stays all-or-nothing — a run involves two users (caller and target) and a per-user list would be ambiguous about which side it restricts.

A gate can **require another gate** (`FEATURE_REQUIRES` in `config/feature_gates.py`): it is then open for a user only while the gate it requires is open for that same user too. `is_feature_enabled_for_user()` applies the requirement, and so do `enabled_features()` (GET /me) and every `*_enabled_for()` wrapper built on it. The raw switch stays each gate's own: `read_feature_gates()`, `is_feature_enabled()` and the admin panel show it, so an admin can turn a dependent gate on while its prerequisite is off (it has no effect until the prerequisite opens), and the dependent gate's `FEATURE_LABELS` description names its prerequisite.

For features that ride on a per-conversation flag ([conversation-flags.md](conversation-flags.md)), the gate is a second switch ON TOP of the flag, not a replacement: the flag still opts an individual conversation in, but only while the admin gate is open. The feature key deliberately matches the flag name so the send path can drop globally-disabled flags generically.

## Key Files

| File | Description |
|------|-------------|
| `config/feature_gates.py` | The registry + store. `KNOWN_FEATURES` (tuple of gateable feature keys), `PER_USER_ACCESS_FEATURES` (features whose gate accepts an allowed-user list), `FEATURE_LABELS` (admin-UI label + description per feature), `read_feature_gates()` (normalized `{feature: {"enabled": bool, "allowed_users": list \| None}}`; missing/malformed file = all off; a present-but-malformed `allowed_users` fails closed to nobody), `FEATURE_REQUIRES` (gates that require another), `is_feature_enabled()` (the gate's own switch: ignores the list and `FEATURE_REQUIRES`), `is_feature_enabled_for_user()` / `enabled_features(user_email)` (per-user reads with requirements applied; `allowed_users: None` = all users, emails compared case-insensitively), the per-feature `*_enabled_for()` wrappers, `set_feature_enabled()` (preserves the stored list across off/on toggles) + `set_feature_allowed_users()` (atomic writes, `write_service_credentials`-style temp-file + `os.replace`), `filter_gated_flags()` (drops conversation flags whose matching gate is closed). Import-light (stdlib only) like `config/service_credentials.py` |
| `config/paths.py` | `FEATURE_GATES_FILE` (`data/feature_gates.json`; per feature either a legacy bool = enabled for everyone, or `{"enabled": bool, "allowed_users": [emails]}`) |
| `chat/routes/admin.py` | `GET /admin/feature-gates` (all features + state incl. `allowed_users`, `supports_user_access`, and `available` + `unavailable_reason` from `_feature_availability()` — False when the server lacks something the feature needs, `voice_input` without a configured Gemini Vertex model, or `browser` and `video_rendering` per `browser_availability()`) and `PUT /admin/feature-gates/{feature}` (`{"enabled": bool, "allowed_users"?: [emails] \| null}` — omitted list = keep stored, null = all users, list only accepted for `PER_USER_ACCESS_FEATURES` else 400; 404 `unknown_feature`; `enabled: true` on an unavailable feature = 400 `feature_unavailable`, turning off always allowed), both on `admin_router` (`require_admin` + `forbid_impersonation`). `GET /admin/users` grows `include_self=true` so the access picker can list the requesting admin (the impersonation picker keeps the default self-filtered roster) |
| `chat/routes/user.py` | `GET /me` returns `enabled_features` (the feature keys currently on **for this user**, requirements applied) so the FE can hide feature-gated composer flags and gated UI sections |
| `chat/realtime/socket.py` | `_handle_send_message` runs `filter_gated_flags()` over the merged first-message flag set (popover + `%%flags` line) before persistence, so a closed gate silently drops the flag — matching the forgiving unknown-flag behavior |
| `chat/gemini_api/conversation.py` (resolution) + `chat/gemini_api/turn_tools.py` (reject) | `user_subagents_enabled` = conversation flag AND open gate; a closed gate rejects `run_user_subagent` proposals same-turn with a distinct "disabled server-wide" error (covers conversations whose flag was persisted before an admin turned the feature off) |
| `chat/action_request_types/run_user_subagent.py` | `_require_feature_enabled()` re-checked in `validate_against_upstream` and `execute`, so a card approved after an admin closes the gate still fails |
| `frontend/src/components/settings/FeatureGatesSection.tsx` | Admin-only "Features" section: one card per feature with an Enabled/Disabled badge (restricted gates read "Enabled for N users") and an immediate-save toggle (reuses the `svc-cred-*` chrome; the toggle is disabled with the `unavailable_reason` shown while a gate is off and `available` is false). Gates with `supports_user_access` show a "Who has access" editor while enabled: All users / Only specific users radios plus a checkbox roster from `GET /admin/users?include_self=true` (allowed emails with no matching user row stay listed for revocation; an empty selection shows a nobody-has-access warning), every change saved immediately. Plain on/off toggles omit `allowed_users` so the stored list survives, and the FE remembers the last list so switching to All users and back restores it. After a save it calls `refreshEnabledFeatures()` so the admin's own composer updates without a reload |
| `frontend/src/contexts/AuthContext.tsx` | `enabledFeatures` (from `GET /me` at session check) + `refreshEnabledFeatures()` |
| `frontend/src/constants/flags.ts` | `FlagDefinition.feature` links a composer flag to its gate; `getVisibleFlags(enabledFeatures)` filters the popover list |
| `frontend/src/components/Composer.tsx` | Renders only `getVisibleFlags(...)` in the Flags popover and hides the Flags button entirely when nothing is visible |

## Adding a Gated Feature

1. Define a `FEATURE_*` constant in `config/feature_gates.py`, add it to `KNOWN_FEATURES` and `FEATURE_LABELS`. The admin endpoints and Settings UI pick it up automatically. Add it to `PER_USER_ACCESS_FEATURES` if access can be limited to some users, and to `FEATURE_REQUIRES` if it only works while another gate is open for the user (its description then says so).
2. Check the gate wherever the feature activates server-side (off must be fully inert). Enforcement points acting for a user call `is_feature_enabled_for_user(FEATURE_*, email)` or a `*_enabled_for()` wrapper with the acting user, which applies the allowed-user list and `FEATURE_REQUIRES`; the raw `is_feature_enabled()` fits only an all-or-nothing gate with no requirement, such as `user_subagents`.
3. If the feature rides on a conversation flag, name the feature key the same as the flag — `filter_gated_flags()` and the FE `feature` link then work without changes beyond `constants/flags.ts` gaining `feature: '<key>'` on the flag entry.
4. If the feature depends on server configuration the admin might not have (a credential, a provider, a container image), add a branch to `_feature_availability()` in `chat/routes/admin.py` returning `(False, reason)` while it is missing. The PUT then refuses to enable the gate and the Settings toggle explains why; `config/feature_gates.py` itself stays stdlib-only and knows nothing about availability.

## Enforcement Layers (dreaming)

`dreaming` gates a background daemon and one admin action ([dreaming.md](dreaming.md)); it supports per-user access:

1. **Daemon** — `chat/dreaming.py` `_poll_once()` returns at once while `is_feature_enabled(FEATURE_DREAMING)` is false and skips every user for whom `dreaming_enabled_for(email)` is false, so a closed or narrowed gate costs no model calls.
2. **Run-now** — `POST /app/api/admin/dreaming/run` (`chat/routes/dreaming.py`) answers 403 `feature_disabled` unless the gate is open for the requesting admin. The settings routes themselves (`GET` / `PUT /app/api/admin/dreaming`) stay open so the model can be chosen before the gate is.
3. **UI** — Settings > Dreaming shows the gate state and disables the run-now button while the gate is closed for the admin; the gate itself is flipped under Settings > Features.

Suggestions a dream already registered stay reviewable after the gate closes, like every other memory suggestion.

## Enforcement Layers (voice input)

`voice_input` gates one endpoint and one button ([voice-input.md](voice-input.md)); it supports per-user access:

1. **Enablement** — `PUT /admin/feature-gates/voice_input` with `enabled: true` runs `chat/transcription.py` `transcription_availability()` and refuses with 400 `feature_unavailable` unless a Gemini Vertex project id is configured and at least one Gemini model is enabled. The stored list and an already-on gate are unaffected; turning off never needs Vertex.
2. **Request** — `POST /app/api/transcribe` (`chat/routes/transcribe.py`) checks `is_feature_enabled_for_user(FEATURE_VOICE_INPUT, email)` and returns 403 `voice_input_disabled` otherwise; it also re-checks availability per request (503 `transcription_unavailable`) so a gate left on after Vertex was unconfigured degrades cleanly.
3. **UI** — `Composer.tsx` shows the mic button only when `voice_input` is in the per-user `enabled_features` (and the browser can capture audio in this context).

## Enforcement Layers (cross-user subagents)

A closed `user_subagents` gate is enforced at four points, so no path relies on the FE hiding the checkbox:

1. **Send** — `filter_gated_flags()` drops the flag from both first-message activation paths before persistence.
2. **Proposal** — the `create_action_request` dispatch arm rejects `run_user_subagent` same-turn with a "disabled server-wide" error even when the conversation row already carries the flag (persisted while the gate was open).
3. **Same-turn validation** — `validate_against_upstream` raises before any card is shown.
4. **Approve** — `execute()` re-checks, covering cards that sat open across a gate change (TOCTOU, mirroring the existing target/skill re-check).

Already-running subagent runs are not killed by closing the gate; only new flag persistence, proposals, and approvals are blocked.

## Enforcement Layers (AutoProjects)

`autoprojects` gates [AutoProjects](autoprojects.md) and supports per-user access. Every layer calls `autoprojects_enabled_for(email)` with the acting user (the run's owner on a resume), and `autoprojects_disabled_message()` in `chat/autoprojects/constants.py` is the one gate-closed text. While closed for a user:

1. **HTTP routes**: every `/app/api/autoprojects...` route and the AutoProject file routes answer 403 `autoprojects_disabled` first, the two run copy routes right after their own conversation checks (`require_owned_autoproject()` in `chat/autoprojects/service.py` checks the gate before ownership).
2. **Send path**: `start_run()` refuses a run's first message with `send_message_rejected` reason `autoprojects_disabled`, before anything is appended.
3. **Prompt and tools**: `get_user_connected_services()` sets the pseudo-key `autoprojects`, so the two read tools and `system:autoprojects` drop out like a disconnected service; an explicit `load_skills` returns the gate-closed text, and the read tools answer `autoprojects_disabled`. A public AutoProject's run sets the key true in its own map, which offers the two read tools; `get_public_connected_services()`, which gates the public system skills, pins it to false.
4. **Resume**: a wait handle resolved for a run after the gate closed stops the run instead of resuming it (`drive_autoproject_run()`); Stop itself is never gated.
5. **Frontend**: `AUTOPROJECTS_FEATURE` (`frontend/src/api/autoprojectsApi.ts`) missing from `enabled_features` hides the sidebar section, renders `AutoProjectsGateClosed` on an `/autoprojects*` URL and keeps a run's `/chats/<id>` URL as a read-only transcript.
6. **Docs and tables**: an AutoProject's docs and tables are Hidden from the user everywhere, shares included, by the access rule itself ([AutoProjects -- Docs and Tables](autoprojects.md#docs-and-tables)).

Nothing is deleted: the rows, the run conversations and the workspace survive, and reopening the gate restores everything.

## Enforcement Layers (video rendering)

`video_rendering` gates the `video_render*` tools and `system:video` ([video-rendering.md](video-rendering.md#tools-and-gating)) and supports per-user access. While closed for a user:

1. **Enablement**: turning it on needs podman and the browser sidecar image, checked like the `browser` gate.
2. **Prompt**: the connected-services pseudo-key `video_rendering` is false in the private and the public map, so no prompt names the tools or the skill, and `load_skills` returns the gate-closed text (`video_rendering_disabled_message()` in `chat/video_renders.py`).
3. **Handlers**: all three tools answer `video_rendering_disabled`.

Renders already running are not stopped.

## Scope Notes

- Gate state is read fresh from disk on each check (tiny file, no cache); toggles take effect for the next turn/proposal without a restart.
- Non-admin sessions learn the gate state only via `enabled_features` on `GET /me`, refreshed on session check — other users' composers pick up a toggle on their next load.
- The `system:user_subagents` system skill stays listed regardless of the gate (the `SystemSkill.requires` mechanism only understands connected services); loading it while the gate is closed just leads to the same-turn rejection above. The per-user gates of features with their own tools and skills work around the same limitation with connected-services pseudo-keys (`PSEUDO_SERVICE_KEYS` in `api/instructions.py`, see above), so those skills and tools do disappear with the gate.

## Enforcement Layers (browser)

`browser` gates the `browser_*` tools of public projects and public AutoProjects ([public-browser.md](public-browser.md)) and supports per-user access. The gate can only be turned on while podman and the sidecar image are present (`browser_availability()` in `chat/browser_sessions.py` behind `_feature_availability()`; turning it off always works). While closed for a user, every handler returns `browser_disabled` before any container work, the public `load_skills` arm reports the same message as the `system:browser` load error, and `run_conversation_turn` passes `browser_enabled_for(email)` to the public prompt so the System Skills block and the `load_skills` tool are left out. The tools stay in the public dispatch allowlist regardless (the handler is the gate), and no private conversation ever sees them: the connected-services pseudo-key `browser` is always False there. Closing the gate does not stop sessions already running; they end on idle, `browser_close`, archive or shutdown.
