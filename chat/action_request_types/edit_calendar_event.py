"""EditCalendarEventHandler -- approve-to-write action request for editing an
existing Google Calendar event.

The model issues a
``create_action_request(request_type="edit_calendar_event",
params={"event_id": "...", "expected_updated": "<event.updated>",
"start": "...", "end": "..."}, reasoning="...")`` call which appends an
inline approval card to the chat. On Approve, the handler PATCHes the
event via the Calendar v3 ``events.patch`` endpoint with only the
supplied fields.

Read-before-write enforcement: ``expected_updated`` must carry the
``updated`` timestamp of the event the model just read (a GET on
``/calendars/{calendarId}/events/{eventId}``). The handler compares it
against the live event twice -- at proposal time in
``validate_against_upstream()`` (same-turn rejection, no card) and again
at Approve time in ``execute()`` (TOCTOU close: the event may have
changed while the card sat open). A mismatch means the model is about to
overwrite a version of the event it never read, so the write is refused
with instructions to re-read the event.

Proposal-time validation also captures the live event (title, times,
attendees, location, description, transparency, conference status,
recurrence scope) as the server-injected ``current_event`` param so the
preview card can render before/after values and a line diff for
description changes.
"""

from __future__ import annotations

import logging

import httpx

from auth.google_credentials import make_authenticated_request
from chat.action_request_types._calendar import (
    CALENDAR_EVENTS_SCOPE,
    _attendee_email,
    _attendee_explicit_optional,
    _build_meet_conference_data,
    _calendar_reauth_message,
    _check_order,
    _event_url,
    _extract_meet_link,
    _format_attendee_preview,
    _format_preview_end,
    _format_preview_time,
    _format_send_updates_preview,
    _format_transparency,
    _is_all_day,
    _normalize_timezone,
    _parse_event_time,
    _reauth_or_api_error,
    _same_instant,
    _snapshot_event,
    _validate_add_google_meet,
    _validate_attendees,
    _validate_event_id,
    _validate_expected_updated,
    _validate_send_updates,
    _validate_transparency,
)
from chat.action_request_types._google import require_google_scope
from chat.action_request_types._param_validation import reject_unknown_params
from chat.action_request_types._skill_content_edit import build_content_diff
from chat.action_request_types.base import ActionRequestHandler
from chat.action_request_types.create_calendar_invite import _resolve_calendar_name
from db.models import ActionRequestType

logger = logging.getLogger(__name__)

# `calendar_name` and `current_event` are server-injected after the
# model-supplied params validate (enrich_params_for_preview /
# validate_against_upstream); they are not model-suppliable and therefore
# not in the allow-list (parallels `calendar_name` on create_calendar_invite).
_ALLOWED_PARAMS = frozenset({
    "event_id",
    "calendar_id",
    "expected_updated",
    "summary",
    "start",
    "end",
    "time_zone",
    "attendees",
    "location",
    "description",
    "transparency",
    "add_google_meet",
    "send_updates",
})

# The subset of params that actually change the event. At least one is
# required; the rest of the allow-list identifies the target or controls
# notification delivery.
_EDITABLE_FIELDS = (
    "summary",
    "start",
    "end",
    "time_zone",
    "attendees",
    "location",
    "description",
    "transparency",
    "add_google_meet",
)

_FIELD_LABELS = {
    "summary": "Title",
    "start": "Start",
    "end": "End",
    "time_zone": "Time zone",
    "attendees": "Attendees",
    "location": "Location",
    "description": "Description",
    "transparency": "Show as",
    "add_google_meet": "Video call",
}


async def _fetch_event(user: dict, params: dict) -> httpx.Response:
    async with httpx.AsyncClient(timeout=30.0) as client:
        return await make_authenticated_request(client, user, "GET", _event_url(params))


def _changed_fields(params: dict, current: dict | None) -> list[str]:
    """Supplied editable fields that differ from the live snapshot.

    Without a snapshot every supplied field counts as a change.
    """
    changed = []
    for field in _EDITABLE_FIELDS:
        if field not in params:
            continue
        if current is None:
            changed.append(field)
            continue
        new_value = params[field]
        live_value = current.get(field)
        if field in ("start", "end"):
            same = (
                live_value is not None
                and _is_all_day(new_value) == _is_all_day(live_value)
                and (
                    new_value == live_value
                    if _is_all_day(new_value)
                    else _same_instant(new_value, live_value)
                )
            )
        elif field == "attendees":
            new_emails = sorted(_attendee_email(a).lower() for a in new_value)
            live_emails = sorted(e.lower() for e in (live_value or []))
            if new_emails != live_emails:
                same = False
            else:
                live_opt = {e.lower() for e in (current.get("optional_attendees") or [])}
                same = True
                for entry in new_value:
                    explicit_opt = _attendee_explicit_optional(entry)
                    if explicit_opt is not None:
                        was_opt = _attendee_email(entry).lower() in live_opt
                        if explicit_opt != was_opt:
                            same = False
                            break
        elif field == "transparency":
            same = str(new_value or "opaque") == str(live_value or "opaque")
        elif field == "add_google_meet":
            same = not bool(new_value) or bool(current.get("has_conference"))
        else:
            same = str(new_value or "") == str(live_value or "")
        if not same:
            changed.append(field)
    return changed


class EditCalendarEventHandler(ActionRequestHandler):
    """Update fields on an existing Google Calendar event after approval.

    Params:
        event_id (str): The event id (from a Calendar API read).
        calendar_id (str, optional): Defaults to ``"primary"``.
        expected_updated (str): The event's ``updated`` timestamp as read
            by the model. Verified against the live event at proposal time
            and again at Approve time.
        summary / location / description (str, optional): Replacement
            values. An empty string clears location or description.
        start / end (str, optional): RFC3339 datetimes or all-day
            ``YYYY-MM-DD`` dates. Either may be supplied alone; the pair is
            validated against the live event's other bound.
        time_zone (str, optional): IANA zone applied to the event's start
            and end.
        attendees (list[str | dict], optional): The COMPLETE replacement
            attendee list -- omitted addresses are removed. Entries may be
            email strings or ``{"email": "...", "optional": true|false}``.
        transparency (str, optional): ``"opaque"`` (busy) or
            ``"transparent"`` (free).
        add_google_meet (bool, optional): Attach a new Google Meet link
            when the event does not already have conferencing.
        send_updates (str, optional): ``"all"``, ``"externalOnly"``, or
            ``"none"``. Defaults to ``"all"`` when attendees are present.
    """

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.EDIT_CALENDAR_EVENT

    @property
    def display_name(self) -> str:
        return "Edit Calendar Event"

    @property
    def approve_label(self) -> str:
        return "Update"

    @property
    def resolved_label(self) -> str:
        return "Updated"

    def summary_snippet(self, params: dict) -> str:
        current = params.get("current_event")
        if isinstance(current, dict) and current.get("summary"):
            return str(current["summary"])
        return str(params.get("summary") or params.get("event_id") or "")

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def validate_params(self, params: dict) -> dict:
        reject_unknown_params(self.type_name.value, params, _ALLOWED_PARAMS)

        event_id = _validate_event_id(params.get("event_id"))
        expected_updated = _validate_expected_updated(
            params.get("expected_updated"), required=True,
        )
        calendar_id = str(params.get("calendar_id") or "primary").strip() or "primary"

        validated: dict = {
            "event_id": event_id,
            "calendar_id": calendar_id,
            "expected_updated": expected_updated,
        }

        if "summary" in params:
            summary = params.get("summary")
            if summary is None or not str(summary).strip():
                raise ValueError("summary must be a non-empty string when supplied")
            validated["summary"] = str(summary).strip()

        time_zone = _normalize_timezone(params.get("time_zone"))
        if time_zone:
            validated["time_zone"] = time_zone

        for bound in ("start", "end"):
            if bound in params:
                validated[bound] = _parse_event_time(params.get(bound), bound, time_zone)
        if "start" in validated and "end" in validated:
            _check_order(validated["start"], validated["end"])

        if "attendees" in params:
            validated["attendees"] = _validate_attendees(
                params.get("attendees"),
                preserve_explicit_required=True,
            )

        for optional_key in ("location", "description"):
            if optional_key in params:
                value = params.get(optional_key)
                validated[optional_key] = "" if value is None else str(value).strip()

        if "transparency" in params and params.get("transparency") is not None:
            validated["transparency"] = _validate_transparency(params["transparency"])

        if "add_google_meet" in params and params.get("add_google_meet") is not None:
            if _validate_add_google_meet(params["add_google_meet"]):
                validated["add_google_meet"] = True

        if "send_updates" in params and params.get("send_updates") is not None:
            validated["send_updates"] = _validate_send_updates(params["send_updates"])

        if not any(field in validated for field in _EDITABLE_FIELDS):
            raise ValueError(
                "No changes supplied. Pass at least one of: "
                + ", ".join(_EDITABLE_FIELDS)
            )

        return validated

    async def validate_against_upstream(self, params: dict, user: dict) -> dict:
        """Verify expected_updated against the live event at proposal time.

        Also rejects unknown events, no-op edits, adding Meet to an event
        that already has a conference link, and start/end pairs that end
        up out of order once merged with the live event, and captures the
        ``current_event`` snapshot for the preview card. Transient
        failures (network, 401/403, 5xx) log a WARNING and fall through --
        execute() re-verifies at Approve time, so the safety check is
        never skipped, only deferred.
        """
        if not (user.get("google_services_oauth") or {}).get("access_token"):
            # No Google connection: the authoritative "connect Google
            # Services" error belongs to execute(); don't mask it as
            # Invalid parameters.
            return params

        try:
            response = await _fetch_event(user, params)
        except Exception:
            logger.warning(
                "[edit_calendar_event] event fetch failed during proposal "
                "validation; deferring verification to execute()",
                exc_info=True,
            )
            return params

        if response.status_code == 404:
            raise ValueError(
                f"Event not found: '{params['event_id']}' on calendar "
                f"'{params['calendar_id']}'. Check the event_id and calendar_id "
                "(list the calendar's events via authed_get to find it)."
            )
        if response.status_code >= 400:
            logger.warning(
                "[edit_calendar_event] event fetch returned %s during proposal "
                "validation; deferring verification to execute()",
                response.status_code,
            )
            return params

        event = response.json()
        current = _snapshot_event(event)

        if current.get("status") == "cancelled":
            raise ValueError(
                f"Event '{params['event_id']}' is cancelled (deleted); it cannot "
                "be edited. Propose a create_calendar_invite instead."
            )

        if not _same_instant(params["expected_updated"], current.get("updated")):
            raise ValueError(
                "expected_updated does not match the live event -- it changed "
                "since you read it (live `updated` is "
                f"{current.get('updated')!r}). Re-read the event via authed_get "
                f"{_event_url(params)} and pass its current `updated` value as "
                "expected_updated."
            )

        if params.get("add_google_meet") and current.get("has_conference"):
            existing = current.get("meet_link")
            detail = f" ({existing})" if existing else ""
            raise ValueError(
                f"Event '{params['event_id']}' already has a conference link "
                f"attached{detail}; cannot add another Google Meet link."
            )

        effective_start = params.get("start") or current.get("start")
        effective_end = params.get("end") or current.get("end")
        if ("start" in params or "end" in params) and effective_start and effective_end:
            _check_order(effective_start, effective_end)

        if not _changed_fields(params, current):
            raise ValueError(
                "No changes: every supplied field already matches the event. "
                "Nothing to update."
            )

        params = dict(params)
        params["current_event"] = current
        return params

    async def enrich_params_for_preview(self, params: dict, user: dict) -> None:
        calendar_name = await _resolve_calendar_name(params["calendar_id"], user)
        if calendar_name:
            params["calendar_name"] = calendar_name

    # ------------------------------------------------------------------
    # Preview
    # ------------------------------------------------------------------

    async def render_preview(self, params: dict, user: dict | None = None) -> list[dict]:
        current = params.get("current_event")
        if not isinstance(current, dict):
            current = None

        calendar_value = params.get("calendar_name") or params.get("calendar_id") or "primary"
        event_label = (current or {}).get("summary") or params.get("event_id", "")
        fields: list[dict] = [
            {"key": "Event", "value": str(event_label)},
            {"key": "Calendar", "value": str(calendar_value)},
        ]
        if current:
            if current.get("recurring_series"):
                fields.append({"key": "Scope", "value": "Entire recurring series"})
            elif current.get("recurring_instance"):
                fields.append({"key": "Scope", "value": "This occurrence only"})

        time_zone = params.get("time_zone") or (current or {}).get("time_zone")

        def _before_after(before: str, after: str) -> str:
            if current is None:
                return after
            if before == after:
                return after
            return f"{before or '(empty)'}  →  {after or '(empty)'}"

        for field in _EDITABLE_FIELDS:
            if field not in params:
                continue
            label = _FIELD_LABELS[field]
            new_value = params[field]
            old_value = (current or {}).get(field) if current else None
            if field == "description":
                if current is not None and str(old_value or "") != str(new_value or ""):
                    fields.append({
                        "key": label,
                        "value": "changed",
                        "type": "skill_content_diff",
                        "diff": build_content_diff(str(old_value or ""), str(new_value or "")),
                    })
                else:
                    fields.append({"key": label, "value": str(new_value or "(empty)")})
            elif field == "start":
                fields.append({
                    "key": label,
                    "value": _before_after(
                        _format_preview_time(old_value, time_zone),
                        _format_preview_time(new_value, time_zone),
                    ),
                })
            elif field == "end":
                fields.append({
                    "key": label,
                    "value": _before_after(
                        _format_preview_end(old_value, time_zone),
                        _format_preview_end(new_value, time_zone),
                    ),
                })
            elif field == "attendees":
                new_set = list(new_value)
                old_set = list(old_value or []) if current else []
                if current is None:
                    fields.append({
                        "key": label,
                        "value": ", ".join(_format_attendee_preview(e) for e in new_set) or "(none)",
                    })
                else:
                    old_lower = {o.lower() for o in old_set}
                    new_lower = {_attendee_email(n).lower() for n in new_set}
                    old_opt_lower = {
                        o.lower() for o in (current.get("optional_attendees") or [])
                    }
                    added = [
                        _format_attendee_preview(e)
                        for e in new_set
                        if _attendee_email(e).lower() not in old_lower
                    ]
                    removed = [e for e in old_set if e.lower() not in new_lower]
                    marked_optional = [
                        _attendee_email(e)
                        for e in new_set
                        if _attendee_email(e).lower() in old_lower
                        and _attendee_explicit_optional(e) is True
                        and _attendee_email(e).lower() not in old_opt_lower
                    ]
                    marked_required = [
                        _attendee_email(e)
                        for e in new_set
                        if _attendee_email(e).lower() in old_lower
                        and _attendee_explicit_optional(e) is False
                        and _attendee_email(e).lower() in old_opt_lower
                    ]
                    parts = []
                    if added:
                        parts.append("add " + ", ".join(added))
                    if removed:
                        parts.append("remove " + ", ".join(removed))
                    if marked_optional:
                        parts.append("mark optional: " + ", ".join(marked_optional))
                    if marked_required:
                        parts.append("mark required: " + ", ".join(marked_required))
                    fields.append({
                        "key": label,
                        "value": (
                            "; ".join(parts)
                            or ", ".join(_format_attendee_preview(e) for e in new_set)
                            or "(none)"
                        ),
                    })
            elif field == "transparency":
                fields.append({
                    "key": label,
                    "value": _before_after(
                        _format_transparency(old_value),
                        _format_transparency(new_value),
                    ),
                })
            elif field == "add_google_meet":
                if new_value:
                    fields.append({
                        "key": label,
                        "value": "Add Google Meet link",
                    })
            else:
                fields.append({
                    "key": label,
                    "value": _before_after(str(old_value or ""), str(new_value or "")),
                })

        if "attendees" in params:
            has_attendees: bool | None = bool(params["attendees"])
        elif current is not None:
            has_attendees = bool(current.get("attendees"))
        else:
            has_attendees = None

        fields.append({
            "key": "Notifications",
            "value": _format_send_updates_preview(
                params.get("send_updates"),
                has_attendees=has_attendees,
                action="edit",
            ),
        })
        return fields

    # ------------------------------------------------------------------
    # Execute
    # ------------------------------------------------------------------

    async def execute(
        self,
        params: dict,
        user: dict,
        *,
        conversation_id: str | None = None,
        project_id: str | None = None,
    ) -> dict:
        require_google_scope(user, CALENDAR_EVENTS_SCOPE, _calendar_reauth_message())

        # Re-read the live event: the card may have sat open while the
        # event changed underneath it.
        try:
            live_resp = await _fetch_event(user, params)
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_calendar_reauth_message()) from exc
            raise
        if live_resp.status_code == 404:
            raise RuntimeError(
                f"Event '{params['event_id']}' no longer exists on calendar "
                f"'{params['calendar_id']}'."
            )
        if live_resp.status_code >= 400:
            raise _reauth_or_api_error(live_resp, what="reading the event")

        live_event = live_resp.json()
        current = _snapshot_event(live_event)
        if current.get("status") == "cancelled":
            raise RuntimeError(
                f"Event '{params['event_id']}' has been deleted since this "
                "request was created; nothing to update."
            )
        if not _same_instant(params["expected_updated"], current.get("updated")):
            raise RuntimeError(
                "The event changed since this request was created; refusing "
                "to overwrite a version that was never read. Re-read the "
                "event and issue a new edit_calendar_event request with its "
                "current `updated` value as expected_updated."
            )
        if params.get("add_google_meet") and current.get("has_conference"):
            raise RuntimeError(
                f"Event '{params['event_id']}' already has a conference link "
                "attached; refusing to overwrite it."
            )

        body: dict = {}
        if "summary" in params:
            body["summary"] = params["summary"]
        if "location" in params:
            body["location"] = params["location"]
        if "description" in params:
            body["description"] = params["description"]
        if "transparency" in params:
            body["transparency"] = params["transparency"]
        if params.get("add_google_meet"):
            body["conferenceData"] = _build_meet_conference_data()

        if any(key in params for key in ("start", "end", "time_zone")):
            effective_start = params.get("start") or current.get("start")
            effective_end = params.get("end") or current.get("end")
            if not effective_start or not effective_end:
                raise RuntimeError(
                    "The event has no readable start/end; supply both start and end."
                )
            _check_order(effective_start, effective_end)
            time_zone = params.get("time_zone") or current.get("time_zone")
            for key, value in (("start", effective_start), ("end", effective_end)):
                # Send the complete bound object so PATCH's merge semantics
                # cannot leave a stale `date` next to a new `dateTime` (or
                # vice versa) when the event switches between all-day and
                # timed.
                if _is_all_day(value):
                    body[key] = {"date": value, "dateTime": None, "timeZone": None}
                else:
                    body[key] = {"dateTime": value, "date": None}
                    if time_zone:
                        body[key]["timeZone"] = time_zone

        if "attendees" in params:
            # Preserve each kept attendee's existing record (responseStatus,
            # optional, organizer flags) by matching on email; apply explicit
            # `optional` overrides when supplied.
            live_by_email = {
                str(a.get("email", "")).lower(): a
                for a in (live_event.get("attendees") or [])
                if isinstance(a, dict) and a.get("email")
            }
            patched_attendees = []
            for entry in params["attendees"]:
                email = _attendee_email(entry)
                record = dict(live_by_email.get(email.lower(), {"email": email}))
                explicit_opt = _attendee_explicit_optional(entry)
                if explicit_opt is not None:
                    record["optional"] = explicit_opt
                patched_attendees.append(record)
            body["attendees"] = patched_attendees

        resulting_attendees = (
            params["attendees"] if "attendees" in params else current.get("attendees") or []
        )
        request_params: dict[str, str] = {}
        if "send_updates" in params:
            request_params["sendUpdates"] = params["send_updates"]
        elif resulting_attendees:
            request_params["sendUpdates"] = "all"

        if params.get("add_google_meet"):
            request_params["conferenceDataVersion"] = "1"

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await make_authenticated_request(
                    client,
                    user,
                    "PATCH",
                    _event_url(params),
                    json=body,
                    params=request_params or None,
                )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_calendar_reauth_message()) from exc
            raise

        if response.status_code >= 400:
            raise _reauth_or_api_error(response, what="updating the event")

        payload = response.json()
        result: dict = {
            "success": True,
            "calendar_id": params["calendar_id"],
            "event_id": payload.get("id", params["event_id"]),
            "html_link": payload.get("htmlLink") or current.get("html_link"),
            "summary": payload.get("summary", params.get("summary") or current.get("summary")),
            "updated_fields": [f for f in _EDITABLE_FIELDS if f in params],
            "updated": payload.get("updated"),
        }
        meet_link = _extract_meet_link(payload)
        if meet_link:
            result["meet_link"] = meet_link
        return result
