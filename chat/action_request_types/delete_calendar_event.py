"""DeleteCalendarEventHandler -- approve-to-write action request for
cancelling/deleting a Google Calendar event or a single recurring instance.

Calls ``DELETE /calendar/v3/calendars/{calendarId}/events/{eventId}`` after
user approval. Proposal-time validation (``validate_against_upstream``)
verifies the event exists and is not already cancelled, optionally checks
``expected_updated`` when supplied, and snapshots the live summary, times,
attendees, and recurring scope so the approval card clearly states what
will be deleted and who will be notified.
"""

from __future__ import annotations

import logging

import httpx

from auth.google_credentials import make_authenticated_request
from chat.action_request_types._calendar import (
    CALENDAR_EVENTS_SCOPE,
    _calendar_reauth_message,
    _event_url,
    _format_event_range,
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
    "send_updates",
})


async def _fetch_event(user: dict, params: dict) -> httpx.Response:
    async with httpx.AsyncClient(timeout=30.0) as client:
        return await make_authenticated_request(client, user, "GET", _event_url(params))


class DeleteCalendarEventHandler(ActionRequestHandler):
    """Cancel / delete an existing Google Calendar event after approval."""

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.DELETE_CALENDAR_EVENT

    @property
    def display_name(self) -> str:
        return "Delete Calendar Event"

    @property
    def approve_label(self) -> str:
        return "Delete"

    @property
    def resolved_label(self) -> str:
        return "Deleted"

    def summary_snippet(self, params: dict) -> str:
        current = params.get("current_event")
        if isinstance(current, dict) and current.get("summary"):
            return str(current["summary"])
        return str(params.get("event_id") or "")

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def validate_params(self, params: dict) -> dict:
        reject_unknown_params(self.type_name.value, params, _ALLOWED_PARAMS)

        event_id = _validate_event_id(params.get("event_id"))
        calendar_id = str(params.get("calendar_id") or "primary").strip() or "primary"

        validated: dict = {
            "event_id": event_id,
            "calendar_id": calendar_id,
        }

        if "expected_updated" in params and params.get("expected_updated") is not None:
            expected_updated = _validate_expected_updated(
                params.get("expected_updated"), required=False,
            )
            if expected_updated:
                validated["expected_updated"] = expected_updated

        if "send_updates" in params and params.get("send_updates") is not None:
            validated["send_updates"] = _validate_send_updates(params["send_updates"])

        return validated

    async def validate_against_upstream(self, params: dict, user: dict) -> dict:
        """Verify the event exists, is not cancelled, and capture live preview info."""
        if not (user.get("google_services_oauth") or {}).get("access_token"):
            return params

        try:
            response = await _fetch_event(user, params)
        except Exception:
            logger.warning(
                "[delete_calendar_event] event fetch failed during proposal "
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
                "[delete_calendar_event] event fetch returned %s during "
                "proposal validation; deferring verification to execute()",
                response.status_code,
            )
            return params

        event = response.json()
        current = _snapshot_event(event)

        if current.get("status") == "cancelled":
            raise ValueError(
                f"Event '{params['event_id']}' is already cancelled (deleted)."
            )

        if params.get("expected_updated") and not _same_instant(
            params["expected_updated"], current.get("updated"),
        ):
            raise ValueError(
                "expected_updated does not match the live event -- it changed "
                "since you read it (live `updated` is "
                f"{current.get('updated')!r}). Re-read the event via authed_get "
                f"{_event_url(params)} and pass its current `updated` value as "
                "expected_updated."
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

        attendees: list[str] = []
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

            if current.get("location"):
                fields.append({"key": "Location", "value": str(current["location"])})

            attendees = list(current.get("attendees") or [])
            if attendees:
                fields.append({"key": "Attendees", "value": ", ".join(attendees)})

        has_attendees: bool | None = bool(attendees) if current is not None else None
        fields.append({
            "key": "Notifications",
            "value": _format_send_updates_preview(
                params.get("send_updates"),
                has_attendees=has_attendees,
                action="delete",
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
                f"Event '{params['event_id']}' has already been deleted."
            )

        if params.get("expected_updated") and not _same_instant(
            params["expected_updated"], current.get("updated"),
        ):
            raise RuntimeError(
                "The event changed since this request was created; refusing "
                "to delete a version that was never read. Re-read the event "
                "and issue a new delete_calendar_event request with its "
                "current `updated` value as expected_updated."
            )

        effective_send_updates = params.get("send_updates") or (
            "all" if current.get("attendees") else "none"
        )

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await make_authenticated_request(
                    client,
                    user,
                    "DELETE",
                    _event_url(params),
                    params={"sendUpdates": effective_send_updates},
                )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_calendar_reauth_message()) from exc
            raise

        if response.status_code == 410:
            raise RuntimeError(
                f"Event '{params['event_id']}' has already been deleted."
            )
        if response.status_code >= 400:
            raise _reauth_or_api_error(response, what="deleting the event")

        return {
            "success": True,
            "calendar_id": params["calendar_id"],
            "event_id": params["event_id"],
            "summary": current.get("summary") or "",
            "send_updates": effective_send_updates,
            "deleted": True,
        }
