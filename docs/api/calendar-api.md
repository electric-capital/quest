# Calendar API Documentation

This document describes how Quest accesses Google Calendar data for reads and writes.

## Overview

Calendar read operations use `authed_get` for GET endpoints and `authed_post` for multi-person `POST /calendar/v3/freeBusy` queries directly against the Google Calendar API v3 at `https://www.googleapis.com/calendar/v3/...`. The handler in `chat/gemini_api/authed_get.py` matches the hostname and path prefix, loads the user's Google Services OAuth credentials, and injects a Bearer token into each request. Verb-scoped allow-lists (`allowed_endpoints` and `allowed_post_endpoints`) restrict which paths can be called. Calendar write operations go through the Action Requests system (`create_calendar_invite`, `edit_calendar_event`, `respond_to_calendar_event`, and `delete_calendar_event`).

## Authentication

Calendar access requires the user to have connected Google Services. `authed_get` and `authed_post` load credentials via `get_valid_service_credentials()` in `auth/google_credentials.py` and inject a Bearer token.

**OAuth scopes** (in `GOOGLE_SERVICE_SCOPES`, `auth/config.py`, granted via `/auth/google-services`):
- `calendar.readonly` -- Read access for `authed_get` and `authed_post` (`freeBusy`)
- `calendar.events` -- Write access for the four calendar action request handlers

The Google Calendar entry in `_SERVICE_REGISTRY` sets `requires_user: True` and `retry_on_401: True`.

## Calendar Read Access (via `authed_get` / `authed_post`)

Allowed GET and POST endpoint regexes live in the `www.googleapis.com/calendar/v3` entry of `_SERVICE_REGISTRY` (`chat/gemini_api/authed_get.py`):

- **`authed_get` (`allowed_endpoints`)**: calendar list, individual calendar metadata, the user's primary timezone setting, event lists, individual events, and recurring-event instances.
- **`authed_post` (`allowed_post_endpoints`)**: `POST /calendar/v3/freeBusy` for multi-person availability lookups (works even when colleagues expose free/busy-only calendars).

Query parameter and body documentation surfaced to the LLM lives in `api/calendar.py` (`get_instructions()`), loaded via the `system:calendar` skill in `chat/system_skills/catalog.py`.

## Cross-Organization Calendar Visibility

Calendars of other users in the same Google Workspace domain are usually visible from the Google Calendar API even if they are not in the user's `calendarList`. Their events can be queried by using their email address as the `calendarId` (e.g., `https://www.googleapis.com/calendar/v3/calendars/colleague@example.com/events`), and multi-person availability can be checked via `authed_post` on `/calendar/v3/freeBusy`.

## Calendar Write Access

Quest does not expose a direct Calendar write endpoint. All four writes go through the Action Requests system and call the Google Calendar API only after approval, requiring the `calendar.events` scope. Shared validation, time/date parsing, recurrence/attendee/Meet/notification formatting, and live-event snapshotting live in `chat/action_request_types/_calendar.py`; `calendar_name` is resolved via `enrich_params_for_preview` (`_resolve_calendar_name` in `create_calendar_invite.py`).

- **Create** -- `create_calendar_invite` (`chat/action_request_types/create_calendar_invite.py`): `events.insert` supporting timed RFC3339 or all-day `YYYY-MM-DD` events, validated RFC 5545 `recurrence` (`RRULE` / `EXDATE`, rendered human-readably on the card), optional `add_google_meet` (`conferenceData.createRequest` with `conferenceDataVersion=1`, returning `meet_link`), `transparency` (`opaque` / `transparent`), required or optional attendees (`{"email": "...", "optional": true}`), `location`, `description`, and `send_updates` (`all` / `externalOnly` / `none`).
- **Edit** -- `edit_calendar_event` (`chat/action_request_types/edit_calendar_event.py`): `events.patch` carrying only supplied fields from `_EDITABLE_FIELDS` (`summary`, `start`/`end`, `time_zone`, complete replacement `attendees` preserving live attendee records with optionality overrides, `location`, `description`, `transparency`, `add_google_meet` when no conference is attached yet) plus `send_updates`.
  - Enforces read-before-write via `expected_updated` in both `validate_against_upstream()` (same-turn rejection on 404, cancelled status, stale timestamp, existing conference when adding Meet, no-op, or out-of-order merged times; injects `current_event`) and `execute()` (TOCTOU close).
- **RSVP** -- `respond_to_calendar_event` (`chat/action_request_types/respond_to_calendar_event.py`): `events.patch` updating only the signed-in user's attendee entry (`self: true`) with `response_status` (`accepted` / `declined` / `tentative`) and optional `comment` while preserving all other attendees and fields. Enforces the same proposal-time and approve-time `expected_updated` check and rejects events where the user is not an attendee or the RSVP is a no-op.
- **Delete** -- `delete_calendar_event` (`chat/action_request_types/delete_calendar_event.py`): `events.delete` (`DELETE /calendars/{calendarId}/events/{eventId}`) with `send_updates` (defaults to `all` when attendees are present). `validate_against_upstream()` verifies the event exists, is not already cancelled, optionally checks `expected_updated`, and captures live summary/times/attendees/scope for the approval card.

Across edit, RSVP, and delete, targeting a recurring master id affects the entire series while an expanded instance id (from `singleEvents=true` or `/instances`) affects only that occurrence; the approval card states which scope applies and always displays the notification behavior.

## Design Decisions

**Why `authed_get` and `authed_post` instead of proxy endpoints?**
Calendar reads are standard Google Calendar API requests. Using `authed_get` / `authed_post` with per-user OAuth avoids dedicated proxy endpoints in `quest.py` and reuses credential injection, hostname/path allow-lists, and 401 retry logic. `freeBusy` sits on the independent `allowed_post_endpoints` allow-list so GETs and write verbs stay separated.

**Why route writes through Action Requests instead of `authed_post`?**
Calendar writes (creating, editing, RSVPing, and deleting events) mutate external state and notify attendees, so they require explicit user approval before execution. Reads (`authed_get` and `freeBusy` via `authed_post`) are read-only and safe to execute without approval.
