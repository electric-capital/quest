"""Google Calendar API instructions for the system prompt.

Calendar read operations use ``authed_get`` (GET endpoints) and
``authed_post`` (``POST /calendar/v3/freeBusy``) directly against the
Google Calendar API v3 at ``https://www.googleapis.com/calendar/v3/...``.
Write operations go through the Action Requests system
(``create_calendar_invite``, ``edit_calendar_event``,
``respond_to_calendar_event``, ``delete_calendar_event``).
"""

CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"


# ---------------------------------------------------------------------------
# Instruction text for the Calendar API
# ---------------------------------------------------------------------------

def get_instructions(base_url: str) -> str:
    """Calendar API documentation section (accessed via authed_get / authed_post)."""
    from auth.config import allowed_login_domain

    login_domain = allowed_login_domain()
    return f"""## Google Calendar API (via authed_get / authed_post)

Access the Google Calendar API using `authed_get` (for GET endpoints) and `authed_post` (for `POST /calendar/v3/freeBusy`) with the full Google Calendar API URL. Authentication is handled automatically.

**Base URL:** `{CALENDAR_API_BASE}`

**Key API Paths:**

| Path | Tool | Description |
|------|------|-------------|
| `/calendar/v3/users/me/calendarList` | `authed_get` | List calendars in calendar list |
| `/calendar/v3/users/me/calendarList/{{calendarId}}` | `authed_get` | Get a specific calendar |
| `/calendar/v3/users/me/settings/timezone` | `authed_get` | Get the user's primary calendar timezone |
| `/calendar/v3/calendars/{{calendarId}}/events` | `authed_get` | List events in a calendar |
| `/calendar/v3/calendars/{{calendarId}}/events/{{eventId}}` | `authed_get` | Get a specific event |
| `/calendar/v3/calendars/{{calendarId}}/events/{{eventId}}/instances` | `authed_get` | List instances of a recurring event |
| `/calendar/v3/freeBusy` | **`authed_post`** | Query multi-person free/busy availability |

**Calendar List Parameters:**
- `maxResults`: Maximum number of calendars per page
- `pageToken`: Token for pagination
- `showDeleted`: Include deleted calendars
- `showHidden`: Include hidden calendars
- `fields`: Fields to include in response (e.g., 'items(id,summary)'). Use to reduce response size and save tokens.

**Event List / Instances Parameters:**
- `maxResults`: Maximum number of events per page (default: 250)
- `pageToken`: Token for pagination
- `timeMin`: Lower bound (inclusive) for event start time (RFC3339 timestamp, e.g., '2025-01-28T00:00:00Z')
- `timeMax`: Upper bound (exclusive) for event end time (RFC3339 timestamp)
- `q`: Free text search terms (on `/events`)
- `singleEvents`: Whether to expand recurring events (default: false, set to true for individual instances)
- `orderBy`: Order of events ('startTime' requires singleEvents=true, or 'updated')
- `fields`: Fields to include in response (e.g., 'items(summary,start,end,attendees)'). Use to reduce response size and save tokens.

**Free/Busy Query Body (`POST /calendar/v3/freeBusy` via `authed_post`):**
Use `freeBusy` to check availability across multiple people in one call, including colleagues whose calendars expose free/busy-only access (where reading `/events` fails or omits details):
- `timeMin` (string, required): Start of the interval (RFC3339 timestamp).
- `timeMax` (string, required): End of the interval (RFC3339 timestamp).
- `timeZone` (string, optional): IANA timezone for returned intervals (defaults to UTC).
- `items` (array of `{{"id": "<calendar_id_or_email>"}}`, required): Calendars/emails to query (use `"primary"` for the signed-in user).

**Example tool calls:**

```
# List all calendars
tool_call(tool_name="authed_get", arguments={{"url": "{CALENDAR_API_BASE}/users/me/calendarList"}})

# Get primary calendar details
tool_call(tool_name="authed_get", arguments={{"url": "{CALENDAR_API_BASE}/users/me/calendarList/primary"}})

# Get user's default calendar timezone
tool_call(tool_name="authed_get", arguments={{"url": "{CALENDAR_API_BASE}/users/me/settings/timezone"}})

# List upcoming events from primary calendar
tool_call(tool_name="authed_get", arguments={{"url": "{CALENDAR_API_BASE}/calendars/primary/events?timeMin=2025-01-28T00:00:00Z&singleEvents=true&orderBy=startTime&maxResults=10"}})

# List events in a date range
tool_call(tool_name="authed_get", arguments={{"url": "{CALENDAR_API_BASE}/calendars/primary/events?timeMin=2025-01-01T00:00:00Z&timeMax=2025-02-01T00:00:00Z&singleEvents=true"}})

# Search for events by text
tool_call(tool_name="authed_get", arguments={{"url": "{CALENDAR_API_BASE}/calendars/primary/events?q=meeting&singleEvents=true"}})

# Get specific event
tool_call(tool_name="authed_get", arguments={{"url": "{CALENDAR_API_BASE}/calendars/primary/events/EVENT_ID"}})

# List individual instances of a recurring event
tool_call(tool_name="authed_get", arguments={{"url": "{CALENDAR_API_BASE}/calendars/primary/events/MASTER_EVENT_ID/instances?timeMin=2025-01-28T00:00:00Z&maxResults=10"}})

# List events with only summary and times (saves tokens)
tool_call(tool_name="authed_get", arguments={{"url": "{CALENDAR_API_BASE}/calendars/primary/events?timeMin=2025-01-28T00:00:00Z&singleEvents=true&orderBy=startTime&fields=items(summary,start,end)"}})

# Check multi-person free/busy availability
tool_call(tool_name="authed_post", arguments={{"url": "{CALENDAR_API_BASE}/freeBusy", "body": {{"timeMin": "2026-03-18T15:00:00Z", "timeMax": "2026-03-19T01:00:00Z", "timeZone": "America/Los_Angeles", "items": [{{"id": "primary"}}, {{"id": "colleague@{login_domain}"}}]}}}})
```

**Important Notes:**
- Use 'primary' as the calendar ID for the user's primary calendar
- For event listing with `orderBy=startTime`, you must set `singleEvents=true`
- Timestamps must be in RFC3339 format (e.g., '2025-01-28T00:00:00Z')
- Calendar IDs can be obtained from the calendar list call
- Calendars of other @{login_domain} users are usually visible from the Google Calendar API even if they are not in the user's calendarList. You can query their events by using their email address as the `calendarId` (e.g., `{CALENDAR_API_BASE}/calendars/colleague@{login_domain}/events`), or check availability across multiple people with `authed_post` on `/calendar/v3/freeBusy`
- Use the `fields` parameter to request only the data you need, which reduces response size and saves tokens. Example: `fields=items(summary,start,end)` for event listings.

---

## Calendar Write Operations (via create_action_request)

All calendar writes go through `create_action_request` so the user can
approve before any event is created, modified, responded to, or deleted.
Never POST/PATCH/DELETE to the Calendar API directly (only the read-only
`freeBusy` lookup uses `authed_post`). `create_action_request` is
top-level only -- if you are running as a sub-agent, do not call it;
return the proposed `request_type` and `params` to the parent via
`agent_task_response` instead.

### `create_calendar_invite` — create a Google Calendar event

Parameters:
- `summary` (string, required): Event title.
- `start` (string, required): Start time as an RFC3339 datetime with a
  timezone offset (e.g. `2026-03-18T16:00:00-07:00`), OR a `YYYY-MM-DD`
  date for an all-day event.
- `end` (string, required): End time matching `start`'s kind -- an
  RFC3339 datetime or an exclusive `YYYY-MM-DD` date (a one-day event on
  `2026-03-18` ends on `2026-03-19`).
- `calendar_id` (string, optional): Defaults to `"primary"`. For a
  non-primary calendar, first look up its id via `authed_get` on
  `{CALENDAR_API_BASE}/users/me/calendarList`.
- `attendees` (array, optional): Attendee list. Each item may be an
  email string (`"alice@example.com"`) or an object
  `{{"email": "bob@example.com", "optional": true}}` to mark an attendee
  as optional.
- `location` (string, optional): Free-form location string.
- `description` (string, optional): Event description / notes.
- `time_zone` (string, optional): IANA timezone (e.g.
  `America/Los_Angeles`). Required for naive datetimes or recurring
  timed events; when omitted, timed events use the offset embedded in
  `start` / `end`.
- `add_google_meet` (boolean, optional): Set `true` to generate and
  attach a Google Meet link; the returned result includes `meet_link`.
- `recurrence` (array of string, optional): RFC 5545 `RRULE` / `EXDATE`
  strings (e.g. `["RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR;COUNT=10"]`,
  optionally paired with `EXDATE;VALUE=DATE:20260325`).
- `transparency` (string, optional): `"opaque"` (Busy, default) or
  `"transparent"` (Free -- use for FYI holds).
- `send_updates` (string, optional): `"all"`, `"externalOnly"`, or
  `"none"`. Defaults to `"all"` when attendees are present; set `"none"`
  for silent holds.

Example params:
```json
{{
  "summary": "Team sync",
  "start": "2026-03-18T16:00:00-07:00",
  "end": "2026-03-18T16:30:00-07:00",
  "calendar_id": "primary",
  "attendees": ["alice@example.com", {{"email": "bob@example.com", "optional": true}}],
  "add_google_meet": true,
  "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=WE"],
  "transparency": "opaque",
  "send_updates": "all",
  "location": "Room 4",
  "description": "Weekly sync",
  "time_zone": "America/Los_Angeles"
}}
```

Best practices:
- Check availability first via `authed_post` on `/calendar/v3/freeBusy`
  (or `authed_get` on `/events`) before proposing a meeting time.
- To change an EXISTING event (e.g. "move the 3pm meeting to 4pm"), use
  `edit_calendar_event` below -- never create a duplicate invite.

### `edit_calendar_event` — update an existing Google Calendar event

Read the event first with `authed_get` on
`{CALENDAR_API_BASE}/calendars/{{calendarId}}/events/{{eventId}}` (the
full resource, not a `fields=`-trimmed list row) so you have its `id`,
`updated` timestamp, and current values. Only the fields you pass are
changed; everything else on the event is left untouched.

Parameters:
- `event_id` (string, required): The event's `id` from the read.
- `expected_updated` (string, required): The event's `updated` timestamp
  exactly as returned by the read. The edit is rejected -- at proposal
  time and again at approval time -- if the event has changed since,
  so you never overwrite a version you have not seen. On rejection,
  re-read the event and propose again with the new value.
- `calendar_id` (string, optional): Defaults to `"primary"`; must be the
  calendar the event was read from.
- `summary` (string, optional): New title.
- `start` / `end` (string, optional): New times as RFC3339 datetimes
  with a timezone offset, or `YYYY-MM-DD` dates for all-day events
  (all-day `end` is exclusive). Either may be given alone; when
  switching between timed and all-day, pass both.
- `time_zone` (string, optional): IANA timezone applied to the event's
  start and end.
- `attendees` (array, optional): The COMPLETE replacement attendee list
  -- include the existing attendees you want to keep; anyone omitted is
  removed. Entries may be email strings (preserving existing `optional`
  and `responseStatus` flags) or `{{"email": "...", "optional": true|false}}`
  to add or toggle optional status.
- `location` (string, optional): New location; `""` clears it.
- `description` (string, optional): New description; `""` clears it.
  The approval card shows a line diff against the current description.
- `transparency` (string, optional): `"opaque"` (Busy) or
  `"transparent"` (Free).
- `add_google_meet` (boolean, optional): Set `true` to attach a new
  Google Meet link when the event does not already have a conference
  link; rejected if conferencing is already attached.
- `send_updates` (string, optional): `"all"`, `"externalOnly"`, or
  `"none"`. Defaults to `"all"` when the resulting event has attendees;
  use `"none"` for silent description/metadata tweaks.

Example params (move a meeting one hour later and add an attendee):
```json
{{
  "event_id": "abc123def456",
  "calendar_id": "primary",
  "expected_updated": "2026-03-10T18:22:41.512Z",
  "start": "2026-03-18T17:00:00-07:00",
  "end": "2026-03-18T17:30:00-07:00",
  "attendees": ["alice@example.com", {{"email": "bob@example.com", "optional": true}}],
  "send_updates": "all"
}}
```

Notes:
- Editing a recurring event's master id changes EVERY occurrence; to
  change one occurrence, list the calendar's events with
  `singleEvents=true` (or `/events/{{masterId}}/instances`) and use that
  instance's id (it looks like `<masterId>_20260318T160000Z`). The
  approval card states which scope applies.
- Cancelled (deleted) events cannot be edited.
- A request whose fields all match the event already is rejected as a
  no-op.

### `respond_to_calendar_event` — RSVP to a Google Calendar invite

Read the event first with `authed_get` on
`{CALENDAR_API_BASE}/calendars/{{calendarId}}/events/{{eventId}}` to
obtain its `updated` timestamp and confirm the signed-in user is listed
as an attendee (`self: true`). Only the signed-in user's attendee entry
is modified; all other attendees and event fields are preserved.

Parameters:
- `event_id` (string, required): Event id (master id for an entire
  recurring series, or expanded instance id from `singleEvents=true` /
  `/instances` for a single occurrence).
- `expected_updated` (string, required): The event's `updated` timestamp
  from the read (verified at proposal time and Approve time).
- `response_status` (string, required): `"accepted"`, `"declined"`, or
  `"tentative"`.
- `comment` (string, optional): Optional response note (e.g.
  `"Out of office"`, `"Joining 5 min late"`; `""` clears an existing
  comment).
- `calendar_id` (string, optional): Defaults to `"primary"`.
- `send_updates` (string, optional): `"all"` (default -- notifies
  organizer), `"externalOnly"`, or `"none"`.

Example params:
```json
{{
  "event_id": "abc123def456_20260318T160000Z",
  "calendar_id": "primary",
  "expected_updated": "2026-03-10T18:22:41.512Z",
  "response_status": "declined",
  "comment": "Out of office"
}}
```

### `delete_calendar_event` — cancel / delete a Google Calendar event

Cancel or delete an event (or a single recurring occurrence) after
approval. Read the event first so you have the exact `event_id` (master
id cancels the entire series; expanded instance id cancels only that
occurrence).

Parameters:
- `event_id` (string, required): The event or instance id to delete.
- `calendar_id` (string, optional): Defaults to `"primary"`.
- `expected_updated` (string, optional): When supplied, verified against
  the live event's `updated` timestamp at proposal and Approve time.
- `send_updates` (string, optional): `"all"`, `"externalOnly"`, or
  `"none"`. Defaults to `"all"` when attendees are present (and `"none"`
  otherwise). The approval card shows who will be notified and whether
  the deletion targets a single occurrence or an entire recurring series.

Example params:
```json
{{
  "event_id": "abc123def456",
  "calendar_id": "primary",
  "expected_updated": "2026-03-10T18:22:41.512Z",
  "send_updates": "all"
}}
```"""
