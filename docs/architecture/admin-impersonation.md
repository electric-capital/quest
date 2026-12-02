# Admin Impersonation

Admin users can impersonate other users to debug issues or view the application as that user. The feature spans session management, dedicated API endpoints, and the frontend admin menu.

## Overview

Admins (users whose email is in the `admin_emails` list in `server_config.json`) can select another user from a picker and start an impersonation session. During impersonation, the admin sees the app as the target user while the session cookie carries both identities. Impersonation is time-limited (1 hour) and validated on every request. An impersonation session cannot use the routes that issue or reveal credentials or destroy the account, and every request it makes is written to the log under the admin's name.

## Key Files

**Backend:**
- `auth/session.py` -- `set_impersonation_cookie()` issues the cookie; cookie deserialization with `imp` field handling annotates the user dict with `_impersonator_uid`, `_impersonator_email`, `_impersonator_name`. Also holds the `forbid_impersonation` dependency and the audit line (`ImpersonationAuditMiddleware` plus the hook in `get_user_from_cookie()`)
- `quest.py` -- Installs `ImpersonationAuditMiddleware` on the app
- `config/plugins.py` -- `mount_plugin_oauth_routers()` adds `forbid_impersonation` to every plugin connection router
- `chat/auth.py` -- `is_admin()` and `require_admin()` dependency
- `chat/routes/__init__.py` -- `admin_router` with router-level `forbid_impersonation` and `require_admin`
- `chat/routes/admin.py` -- Impersonation endpoints (`admin_list_users`, `admin_impersonate` on `admin_router`; `admin_stop_impersonation` on `router`)
- `chat/routes/user.py` -- `GET /app/api/me` exposes impersonation state fields
- `db/user_store.py` -- `list_all_users()` returns all users with safe fields (id, email, name)

**Frontend:**
- `frontend/src/components/AdminOpsMenu.tsx` -- The admin menu hosting the user picker and the end-impersonation action; rendered inline in the sidebar's `UserInfoBar.tsx`, or floating on the System Reports page, which has no sidebar
- `frontend/src/contexts/AuthContext.tsx` -- `isImpersonating`, `impersonatorEmail`, `impersonatorName` state values
- `frontend/src/api/client.ts` -- `fetchAdminUsers()`, `impersonateUser()`, `stopImpersonation()`
- `frontend/src/utils/auth.ts` -- `is_impersonating`, `impersonator_email`, `impersonator_name` on the `/me` response type (`checkSession()`)

## Impersonation Flow

1. Admin opens the admin menu and chooses to impersonate -- `frontend/src/components/AdminOpsMenu.tsx`
2. Frontend fetches user list via `GET /app/api/admin/users` -- `chat/routes/admin.py` (`admin_list_users`). Returns all users except the requesting admin
3. Admin selects a target user. Frontend sends `POST /app/api/admin/impersonate` with `{user_id}` -- `chat/routes/admin.py` (`admin_impersonate`)
4. Backend validates admin status (via `admin_router`'s `forbid_impersonation` and `require_admin`) and creates a signed cookie `{v, uid: target, e: target epoch, imp: admin, ie: admin epoch}` that expires one hour after issue -- `auth/session.py` (`set_impersonation_cookie()`)
5. Frontend reloads; `GET /app/api/me` returns the target user's identity plus `is_impersonating: true`, `impersonator_email`, `impersonator_name` -- `chat/routes/user.py`
6. AuthContext stores the impersonation state, and AdminOpsMenu shows it and hides the admin-only items while it lasts -- `frontend/src/contexts/AuthContext.tsx`, `frontend/src/components/AdminOpsMenu.tsx`

## Ending Impersonation

1. Admin ends the impersonation from AdminOpsMenu -- `frontend/src/components/AdminOpsMenu.tsx`
2. Frontend sends `POST /app/api/admin/stop-impersonation` -- `chat/routes/admin.py` (`admin_stop_impersonation`)
3. Backend reads the current cookie to extract `_impersonator_uid`, creates a new normal 30-day cookie for the admin under the admin's current session epoch
4. Frontend navigates to `/` (to avoid stale conversation URLs from the impersonated user's session) and reloads

## Session Validation

On every request, `get_user_from_cookie()` in `auth/session.py` checks if the cookie contains an `imp` field. If present:

- Rejects a signature older than `IMPERSONATION_MAX_AGE_SECONDS` (one hour; `session_max_age()`), whatever the browser kept
- Validates `imp` is a positive integer and `ie` a non-negative one
- Looks up the impersonator user via `get_user_by_id()` and requires `ie` to equal the impersonator's current session epoch (the target's own epoch is checked through `e`, like any session)
- Confirms the impersonator is still an admin via `is_admin()`
- If any check fails, the cookie is treated as invalid (returns `None`), effectively ending the impersonation

This means revoking an admin's access (removing their email from `admin_emails` in `server_config.json`) immediately invalidates all their active impersonation sessions, and so does any session revocation of either account (see [Auth -- Session Cookies](auth.md#session-cookies)). Signing out of an impersonation revokes the admin's sessions, not the target's.

## Forbidden Routes

Routes that issue, reveal, rotate or revoke credentials, change the password or destroy the account declare `forbid_impersonation` (`auth/session.py`), which answers 403 `impersonation_forbidden` to an impersonation session:

- the `users.api_key` surfaces: `GET /api/instructions` (embeds the key) and `POST /api/reset-api-key` in `quest.py`, `POST /auth/reset-api-key` in `auth/google_login.py`, and the deprecated `GET /app/api/user` in `chat/routes/user.py`
- every inference API key route (`chat/routes/inference_api_keys.py`)
- password change (`auth/password_login.py`), logout-and-disconnect and delete-account (`chat/routes/user.py`)
- every credential-connection route: the core routers declare the dependency on the router itself (`auth/connections.py`, `auth/service_key.py`, `auth/airtable.py`, `auth/ramp.py`, `auth/google_services.py`), and `mount_plugin_oauth_routers()` adds it to each plugin's `/auth/<id>` router
- every admin route (`admin_router` in `chat/routes/__init__.py`, covering `chat/routes/admin.py` and `chat/routes/dreaming.py`): the router declares `forbid_impersonation` and `require_admin`, refusing impersonation sessions even when an admin impersonates another admin. Only `POST /app/api/admin/stop-impersonation` stays on `router` outside those dependencies so the admin can always exit impersonation

The dependency reads only the signed cookie's `imp` claim, with no database lookup, so it runs before the route's own user resolution. Any correctly signed cookie with an `imp` field counts, including one whose impersonation no longer validates.

Everything else stays available to an impersonation session: conversations, files, user settings, connector status, the tools acting on the target's data, logout and stop-impersonation. Those requests are covered by the audit line. In the frontend only the password form (`frontend/src/components/settings/PasswordSection.tsx`) is hidden while impersonating; the other settings that call forbidden routes stay visible and their requests fail with the 403.

## Audit Log

Every request served under impersonation writes one INFO line on the `auth.session` logger, prefixed `[impersonation]`, naming the admin's and the target's email and user id plus the request method and path (never the query string, which can carry OAuth codes). The target appears as `user=<email>`, following the [Logging](logging.md) convention.

- `get_user_from_cookie()` writes the line once it has validated the impersonation, so a request that resolves no identity writes none.
- `ImpersonationAuditMiddleware` (pure ASGI, installed in `quest.py`) gives each HTTP request and WebSocket connection a record, held in a context variable, with its method and path, and limits it to one line. A WebSocket logs once at connect (method `WEBSOCKET`); its heartbeat re-validations do not repeat it.
- A request refused by `forbid_impersonation` never resolves the identity, so the dependency logs its own WARNING `[impersonation] refused` line with both user ids. The `[admin] ... started impersonating ...` line from `admin_impersonate` maps the ids to emails.

## Constraints

- Credential, account and admin routes return 403 `impersonation_forbidden` while impersonating (including nested `POST /admin/impersonate`; see [Forbidden Routes](#forbidden-routes))
- Impersonation cookies expire 1 hour after issue (vs. 30 days for normal sessions), enforced by the signature timestamp on the server, not only by the browser
- The user list endpoint (`GET /admin/users`) excludes the requesting admin from results
- Admin routes on `admin_router` enforce `forbid_impersonation` and `require_admin` (403 for non-admins); `POST /admin/stop-impersonation` validates the impersonator cookie directly so it stays reachable when impersonating any user (admin, non-admin, or offboarded)

## Design Decisions

**Why carry the impersonator ID in the cookie rather than a separate server-side session store?**
Auth uses signed cookies with no server-side session table (revocation is the per-account session epoch on `users`). Adding impersonation via the same cookie mechanism keeps the architecture consistent and avoids introducing session storage infrastructure. The cookie is signed and validated on every request, so tamper resistance is maintained.

**Why refuse credential and account routes instead of trusting the support use?**
Anything an impersonation session could mint or store (an API key, an inference key, a connection credential) outlives the one-hour window, and revoking every connection or deleting the account cannot be undone. Hiding these in the frontend would leave the routes callable, so the server refuses them.

**Why check the cookie claim rather than the resolved user?**
Routes resolve the user in different ways (dependencies, inline `get_user_from_cookie()`, plugin routers). A request-level check on the signed `imp` claim covers all of them, runs before any of them, needs no database lookup, and fails closed.

**Why write the audit line in `get_user_from_cookie()` rather than in the middleware?**
Only identity resolution knows that the impersonation is valid and has both users' emails. The middleware only supplies the request's method and path.

**Why a 1-hour lifetime for impersonation cookies?**
Impersonation is a privileged operation. A short-lived cookie limits the blast radius if an admin forgets to end an impersonation session or if the cookie is somehow leaked; the server checks the signature's age, so a copy kept outside the browser expires on the same schedule.

**Why validate the impersonator on every request instead of just at impersonation start?**
An admin's access can be revoked at any time by editing `server_config.json`. Validating on every request ensures revocation takes effect immediately, not just when the impersonation cookie expires.

**Why navigate to `/` when ending impersonation?**
The admin may be viewing a conversation URL that belongs to the impersonated user. Navigating to the root avoids 404s or permission errors when the session switches back to the admin's own identity.
