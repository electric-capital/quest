"""RespondToCalendarEventHandler -- approve-to-write action request for
RSVPing to an existing Google Calendar invite.

Updates ONLY the signed-in user's attendee entry (``self: true``) on the
event via Calendar v3 ``events.patch``, preserving every other attendee
and every other field on the event. Enforces read-before-write
``expected_updated`` verification at both proposal time
(``validate_against_upstream``) and Approve time (``execute``).
"""

from __future__ import annotations

import logging

import httpx

from auth.google_credentials import make_authenticated_request
from chat.action_request_types._calendar import (
    CALENDAR_EVENTS_SCOPE,
    VALID_RESPONSE_STATUSES,
    _calendar_reauth_message,
    _event_url,
    _find_self_attendee,
    _format_event_range,
    _format_response_status,
    _format_send_updates_preview,
    _reauth_or_api_error,
    _same_instant,
    _snapshot_event,
    _validate_event_id,
    _validate_expected_updated,
    _validate_send_updates,
)
from chat.action_request_types._google import require_google_scope
from chat.action_request_types._param_validation import reject_unknown_params
from chat.action_request_types.base import ActionRequestHandler
from chat.action_request_types.create_calendar_invite import _resolve_calendar_name
from db.models import ActionRequestType

logger = logging.getLogger(__name__)

# `calendar_name` and `current_event` are server-injected after validation;
# never model-supplied.
_ALLOWED_PARAMS = frozenset({
    "event_id",
    "calendar_id",
    "expected_updated",
    "response_status",
    "comment",
    "send_updates",
})


async def _fetch_event(user: dict, params: dict) -> httpx.Response:
    async with httpx.AsyncClient(timeout=30.0) as client:
        return await make_authenticated_request(client, user, "GET", _event_url(params))


class RespondToCalendarEventHandler(ActionRequestHandler):
    """Accept, decline, or tentatively accept a Google Calendar invite."""

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.RESPOND_TO_CALENDAR_EVENT

    @property
    def display_name(self) -> str:
        return "Respond to Calendar Event"

    @property
    def approve_label(self) -> str:
        return "Respond"

    @property
    def resolved_label(self) -> str:
        return "Responded"

    def summary_snippet(self, params: dict) -> str:
        status_label = _format_response_status(params.get("response_status"))
        current = params.get("current_event")
        title = ""
        if isinstance(current, dict) and current.get("summary"):
            title = str(current["summary"])
        elif params.get("event_id"):
            title = str(params["event_id"])
        if status_label and title:
            return f"{status_label}: {title}"
        return status_label or title

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def validate_params(self, params: dict) -> dict:
        reject_unknown_params(self.type_name.value, params, _ALLOWED_PARAMS)

        event_id = _validate_event_id(params.get("event_id"))
        expected_updated = _validate_expected_updated(
            params.get("expected_updated"), required=True,
        )

        raw_status = params.get("response_status")
        if not isinstance(raw_status, str) or not raw_status.strip():
            raise ValueError(
                "Missing required parameter: response_status "
                "(must be one of: accepted, declined, tentative)"
            )
        response_status = raw_status.strip().lower()
        if response_status not in VALID_RESPONSE_STATUSES:
            raise ValueError(
                f"response_status must be one of: accepted, declined, tentative "
                f"(got {raw_status!r})"
            )

        calendar_id = str(params.get("calendar_id") or "primary").strip() or "primary"

        validated: dict = {
            "event_id": event_id,
            "calendar_id": calendar_id,
            "expected_updated": expected_updated,
            "response_status": response_status,
        }

        if "comment" in params:
            raw_comment = params.get("comment")
            validated["comment"] = "" if raw_comment is None else str(raw_comment).strip()

        if "send_updates" in params and params.get("send_updates") is not None:
            validated["send_updates"] = _validate_send_updates(params["send_updates"])

        return validated

    async def validate_against_upstream(self, params: dict, user: dict) -> dict:
        """Verify the live event, ``expected_updated``, and ``self: true`` attendee."""
        if not (user.get("google_services_oauth") or {}).get("access_token"):
            return params

        try:
            response = await _fetch_event(user, params)
        except Exception:
            logger.warning(
                "[respond_to_calendar_event] event fetch failed during proposal "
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
                "[respond_to_calendar_event] event fetch returned %s during "
                "proposal validation; deferring verification to execute()",
                response.status_code,
            )
            return params

        event = response.json()
        current = _snapshot_event(event)

        if current.get("status") == "cancelled":
            raise ValueError(
                f"Event '{params['event_id']}' is cancelled (deleted); cannot RSVP to it."
            )

        if not _same_instant(params["expected_updated"], current.get("updated")):
            raise ValueError(
                "expected_updated does not match the live event -- it changed "
                "since you read it (live `updated` is "
                f"{current.get('updated')!r}). Re-read the event via authed_get "
                f"{_event_url(params)} and pass its current `updated` value as "
                "expected_updated."
            )

        self_attendee = current.get("self_attendee")
        if not self_attendee:
            raise ValueError(
                f"You are not listed as an attendee (`self: true`) on event "
                f"'{params['event_id']}', so you cannot RSVP to it."
            )

        same_status = self_attendee.get("response_status") == params["response_status"]
        same_comment = (
            "comment" not in params
            or params["comment"] == (self_attendee.get("comment") or "")
        )
        if same_status and same_comment:
            raise ValueError(
                f"No changes: your RSVP is already '{params['response_status']}'"
                + (" with the same comment." if "comment" in params else ".")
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

            when = _format_event_range(
                current.get("start"),
                current.get("end"),
                current.get("time_zone"),
            )
            if when:
                fields.append({"key": "When", "value": when})

            if current.get("organizer"):
                fields.append({"key": "Organizer", "value": str(current["organizer"])})

        new_label = _format_response_status(params.get("response_status"))
        self_attendee = (current or {}).get("self_attendee") if current else None
        old_status = (
            self_attendee.get("response_status")
            if isinstance(self_attendee, dict)
            else None
        )
        if old_status and old_status != params.get("response_status"):
            response_text = f"{_format_response_status(old_status)}  →  {new_label}"
        else:
            response_text = new_label
        fields.append({"key": "Response", "value": response_text})

        if "comment" in params:
            new_comment = params["comment"]
            old_comment = (
                str(self_attendee.get("comment") or "")
                if isinstance(self_attendee, dict)
                else ""
            )
            if old_comment and old_comment != new_comment:
                comment_text = f"{old_comment}  →  {new_comment or '(cleared)'}"
            else:
                comment_text = new_comment or "(cleared)"
            fields.append({"key": "Comment", "value": comment_text})

        fields.append({
            "key": "Notifications",
            "value": _format_send_updates_preview(
                params.get("send_updates"),
                has_attendees=True,
                action="respond",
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
                "request was created; cannot RSVP."
            )
        if not _same_instant(params["expected_updated"], current.get("updated")):
            raise RuntimeError(
                "The event changed since this request was created; refusing "
                "to overwrite a version that was never read. Re-read the "
                "event and issue a new respond_to_calendar_event request with "
                "its current `updated` value as expected_updated."
            )

        live_attendees = live_event.get("attendees") or []
        if _find_self_attendee(live_event) is None:
            raise RuntimeError(
                f"You are not listed as an attendee (`self: true`) on event "
                f"'{params['event_id']}', so your RSVP cannot be updated."
            )

        patched_attendees = []
        for attendee in live_attendees:
            if isinstance(attendee, dict) and attendee.get("self") is True:
                updated_self = dict(attendee)
                updated_self["responseStatus"] = params["response_status"]
                if "comment" in params:
                    if params["comment"]:
                        updated_self["comment"] = params["comment"]
                    else:
                        updated_self.pop("comment", None)
                patched_attendees.append(updated_self)
            else:
                patched_attendees.append(attendee)

        send_updates = params.get("send_updates") or "all"

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await make_authenticated_request(
                    client,
                    user,
                    "PATCH",
                    _event_url(params),
                    json={"attendees": patched_attendees},
                    params={"sendUpdates": send_updates},
                )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_calendar_reauth_message()) from exc
            raise

        if response.status_code >= 400:
            raise _reauth_or_api_error(response, what="updating RSVP")

        payload = response.json()
        result: dict = {
            "success": True,
            "calendar_id": params["calendar_id"],
            "event_id": payload.get("id", params["event_id"]),
            "html_link": payload.get("htmlLink") or current.get("html_link"),
            "summary": payload.get("summary") or current.get("summary"),
            "response_status": params["response_status"],
            "updated": payload.get("updated"),
        }
        if "comment" in params:
            result["comment"] = params["comment"]
        return result
