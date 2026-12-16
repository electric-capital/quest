"""CreateCalendarInviteHandler and Google Calendar preview helpers."""

from __future__ import annotations

import logging
from urllib.parse import quote

import httpx

from auth.google_credentials import make_authenticated_request
from chat.action_request_types._calendar import (
    CALENDAR_API_BASE,
    CALENDAR_EVENTS_SCOPE,
    _EMAIL_RE,
    _attendee_explicit_optional,
    _build_meet_conference_data,
    _calendar_reauth_message,
    _check_order,
    _extract_meet_link,
    _format_attendee_preview,
    _format_preview_datetime,
    _format_preview_end,
    _format_preview_time,
    _format_recurrence_preview,
    _format_send_updates_preview,
    _format_transparency,
    _is_all_day,
    _normalize_timezone,
    _parse_event_datetime,
    _parse_event_time,
    _reauth_or_api_error,
    _validate_add_google_meet,
    _validate_attendees,
    _validate_recurrence,
    _validate_send_updates,
    _validate_transparency,
)
from chat.action_request_types._google import require_google_scope
from chat.action_request_types._param_validation import reject_unknown_params
from chat.action_request_types.base import ActionRequestHandler
from db.models import ActionRequestType

logger = logging.getLogger(__name__)

# Re-exported for callers/tests that import these helpers from this module.
__all__ = [
    "CALENDAR_API_BASE",
    "CreateCalendarInviteHandler",
    "_EMAIL_RE",
    "_calendar_reauth_message",
    "_format_preview_datetime",
    "_normalize_timezone",
    "_parse_event_datetime",
    "_resolve_calendar_name",
]


# `calendar_name` is server-injected after validation by
# enrich_params_for_preview; not model-supplied.
_ALLOWED_PARAMS = frozenset({
    "summary",
    "start",
    "end",
    "calendar_id",
    "time_zone",
    "attendees",
    "location",
    "description",
    "add_google_meet",
    "recurrence",
    "transparency",
    "send_updates",
})


async def _resolve_calendar_name(calendar_id: str, user: dict | None) -> str | None:
    if not user or not user.get("google_services_oauth"):
        return None

    path = quote(calendar_id, safe="")
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await make_authenticated_request(
                client,
                user,
                "GET",
                f"{CALENDAR_API_BASE}/users/me/calendarList/{path}",
            )
        if response.status_code >= 400:
            return None
        payload = response.json()
        summary = payload.get("summary")
        if summary and str(summary).strip():
            return str(summary).strip()
    except Exception:
        logger.warning(
            "[calendar_invite] Failed to resolve calendar name for %s",
            calendar_id,
            exc_info=True,
        )
    return None


class CreateCalendarInviteHandler(ActionRequestHandler):
    """Create a Google Calendar event that can optionally invite attendees."""

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.CREATE_CALENDAR_INVITE

    @property
    def display_name(self) -> str:
        return "Create Calendar Invite"

    @property
    def approve_label(self) -> str:
        return "Create"

    @property
    def resolved_label(self) -> str:
        return "Created"

    def summary_snippet(self, params: dict) -> str:
        return str(params.get("summary") or "")

    async def enrich_params_for_preview(self, params: dict, user: dict) -> None:
        calendar_name = await _resolve_calendar_name(params["calendar_id"], user)
        if calendar_name:
            params["calendar_name"] = calendar_name

    async def render_preview(self, params: dict, user: dict | None = None) -> list[dict]:
        calendar_value = params.get("calendar_name") or params.get("calendar_id") or "primary"
        if calendar_value == params.get("calendar_id") and user:
            resolved = await _resolve_calendar_name(str(calendar_value), user)
            if resolved:
                calendar_value = resolved

        time_zone = params.get("time_zone")
        fields = [
            {"key": "Title", "value": params.get("summary", "")},
            {"key": "Calendar", "value": str(calendar_value)},
            {"key": "Start", "value": _format_preview_time(params["start"], time_zone)},
            {"key": "End", "value": _format_preview_end(params["end"], time_zone)},
        ]

        recurrence = params.get("recurrence") or []
        if recurrence:
            fields.append({
                "key": "Recurrence",
                "value": _format_recurrence_preview(recurrence),
            })

        attendees = params.get("attendees") or []
        if attendees:
            fields.append({
                "key": "Attendees",
                "value": ", ".join(_format_attendee_preview(a) for a in attendees),
            })

        if params.get("add_google_meet"):
            fields.append({
                "key": "Video call",
                "value": "Google Meet link will be generated",
            })

        if params.get("transparency"):
            fields.append({
                "key": "Show as",
                "value": _format_transparency(params["transparency"]),
            })

        if params.get("location"):
            fields.append({"key": "Location", "value": params["location"]})

        if params.get("description"):
            fields.append({"key": "Description", "value": params["description"]})

        fields.append({
            "key": "Notifications",
            "value": _format_send_updates_preview(
                params.get("send_updates"),
                has_attendees=bool(attendees),
                action="create",
            ),
        })

        return fields

    def validate_params(self, params: dict) -> dict:
        reject_unknown_params(self.type_name.value, params, _ALLOWED_PARAMS)

        summary = params.get("summary")
        if not summary or not str(summary).strip():
            raise ValueError("Missing required parameter: summary")
        summary_str = str(summary).strip()

        time_zone = _normalize_timezone(params.get("time_zone"))
        start_val = _parse_event_time(params.get("start"), "start", time_zone)
        end_val = _parse_event_time(params.get("end"), "end", time_zone)
        _check_order(start_val, end_val)

        calendar_id = str(params.get("calendar_id") or "primary").strip() or "primary"

        validated: dict = {
            "summary": summary_str,
            "start": start_val,
            "end": end_val,
            "calendar_id": calendar_id,
        }

        if time_zone:
            validated["time_zone"] = time_zone

        raw_attendees = params.get("attendees")
        if raw_attendees is not None:
            attendees = _validate_attendees(
                raw_attendees,
                preserve_explicit_required=False,
            )
            if attendees:
                validated["attendees"] = attendees

        for optional_key in ("location", "description"):
            value = params.get(optional_key)
            if value is not None and str(value).strip():
                validated[optional_key] = str(value).strip()

        if "add_google_meet" in params and params.get("add_google_meet") is not None:
            if _validate_add_google_meet(params["add_google_meet"]):
                validated["add_google_meet"] = True

        if "recurrence" in params and params.get("recurrence") is not None:
            rules = _validate_recurrence(params["recurrence"])
            if rules:
                validated["recurrence"] = rules

        if "transparency" in params and params.get("transparency") is not None:
            validated["transparency"] = _validate_transparency(params["transparency"])

        if "send_updates" in params and params.get("send_updates") is not None:
            validated["send_updates"] = _validate_send_updates(params["send_updates"])

        return validated

    async def execute(
        self,
        params: dict,
        user: dict,
        *,
        conversation_id: str | None = None,
        project_id: str | None = None,
    ) -> dict:
        require_google_scope(user, CALENDAR_EVENTS_SCOPE, _calendar_reauth_message())

        if _is_all_day(params["start"]):
            start_obj: dict = {"date": params["start"]}
            end_obj: dict = {"date": params["end"]}
        else:
            start_obj = {"dateTime": params["start"]}
            end_obj = {"dateTime": params["end"]}
            if params.get("time_zone"):
                start_obj["timeZone"] = params["time_zone"]
                end_obj["timeZone"] = params["time_zone"]

        body: dict = {
            "summary": params["summary"],
            "start": start_obj,
            "end": end_obj,
        }

        if params.get("location"):
            body["location"] = params["location"]

        if "description" in params:
            body["description"] = params["description"]

        if params.get("recurrence"):
            body["recurrence"] = params["recurrence"]

        if params.get("transparency"):
            body["transparency"] = params["transparency"]

        if params.get("add_google_meet"):
            body["conferenceData"] = _build_meet_conference_data()

        attendees = params.get("attendees") or []
        if attendees:
            api_attendees = []
            for entry in attendees:
                if isinstance(entry, dict):
                    item: dict = {"email": entry["email"]}
                    if _attendee_explicit_optional(entry) is True:
                        item["optional"] = True
                    api_attendees.append(item)
                else:
                    api_attendees.append({"email": entry})
            body["attendees"] = api_attendees

        request_params: dict[str, str] = {}
        if "send_updates" in params:
            request_params["sendUpdates"] = params["send_updates"]
        elif attendees:
            request_params["sendUpdates"] = "all"

        if params.get("add_google_meet"):
            request_params["conferenceDataVersion"] = "1"

        calendar_path = quote(params["calendar_id"], safe="")

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await make_authenticated_request(
                    client,
                    user,
                    "POST",
                    f"{CALENDAR_API_BASE}/calendars/{calendar_path}/events",
                    json=body,
                    params=request_params or None,
                )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_calendar_reauth_message()) from exc
            raise

        if response.status_code >= 400:
            raise _reauth_or_api_error(response, what="creating the event")

        payload = response.json()
        result: dict = {
            "success": True,
            "calendar_id": params["calendar_id"],
            "event_id": payload.get("id"),
            "html_link": payload.get("htmlLink"),
            "summary": payload.get("summary", params["summary"]),
        }
        meet_link = _extract_meet_link(payload)
        if meet_link:
            result["meet_link"] = meet_link
        return result
