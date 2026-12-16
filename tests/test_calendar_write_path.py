"""Tests for the complete Google Calendar everyday write & read path (#322).

Covers:
- ``create_calendar_invite``: all-day dates, Google Meet conferencing,
  RFC 5545 recurrence (RRULE / EXDATE) validation & human-readable preview,
  transparency, optional attendees, and ``send_updates``.
- ``respond_to_calendar_event``: validation, proposal-time & execute-time
  ``expected_updated`` verification, ``self: true`` attendee patching
  (preserving all other attendees/fields), comments, recurring scope,
  preview cards.
- ``delete_calendar_event``: validation, proposal-time verification &
  snapshot, recurring scope, attendee notification defaults & overrides,
  HTTP 204 & 410 handling.
- ``authed_get`` / ``authed_post``: ``POST /calendar/v3/freeBusy``,
  ``GET /calendar/v3/users/me/settings/timezone``,
  ``GET /calendar/v3/calendars/{id}/events/{id}/instances``, verb isolation,
  and ``system:calendar`` catalog metadata.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest


def _run(coro):
    return asyncio.run(coro)


def _preview_map(fields: list[dict]) -> dict[str, dict]:
    return {f["key"]: f for f in fields}


UPDATED = "2026-03-10T18:22:41.512Z"


def _user(scopes=("https://www.googleapis.com/auth/calendar.events",), connected=True):
    if not connected:
        return {"id": 1, "google_services_oauth": {}}
    return {
        "id": 1,
        "google_services_oauth": {"access_token": "tok", "scopes": list(scopes)},
    }


def _live_event(**overrides):
    event = {
        "id": "evt123",
        "status": "confirmed",
        "summary": "Weekly Review",
        "updated": UPDATED,
        "htmlLink": "https://calendar.google.com/event?eid=evt123",
        "organizer": {"email": "organizer@example.com", "displayName": "Org"},
        "start": {"dateTime": "2026-03-18T16:00:00-07:00", "timeZone": "America/Los_Angeles"},
        "end": {"dateTime": "2026-03-18T16:30:00-07:00", "timeZone": "America/Los_Angeles"},
        "attendees": [
            {"email": "organizer@example.com", "organizer": True, "responseStatus": "accepted"},
            {
                "email": "me@example.com",
                "self": True,
                "displayName": "Me",
                "responseStatus": "needsAction",
                "optional": True,
            },
            {"email": "bob@example.com", "responseStatus": "accepted"},
        ],
        "location": "Conf Room B",
        "description": "Quarterly planning",
    }
    event.update(overrides)
    return event


class _FakeResponse:
    def __init__(self, payload=None, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("empty response body")
        return self._payload


# ===========================================================================
# 1. CreateCalendarInviteHandler enhancements
# ===========================================================================


class TestCreateCalendarInviteEnhancements:
    def _handler(self):
        from chat.action_request_types.create_calendar_invite import CreateCalendarInviteHandler
        return CreateCalendarInviteHandler()

    def test_all_day_event_validate_preview_and_execute(self, monkeypatch):
        captured = []

        async def _fake_request(client, user, method, url, **kwargs):
            captured.append({"method": method, "url": url, "kwargs": kwargs})
            return _FakeResponse({
                "id": "allday1",
                "htmlLink": "https://calendar.google.com/event?eid=allday1",
                "summary": "Company Offsite",
            })

        monkeypatch.setattr(
            "chat.action_request_types.create_calendar_invite.make_authenticated_request",
            _fake_request,
        )
        handler = self._handler()
        params = handler.validate_params({
            "summary": "Company Offsite",
            "start": "2026-04-01",
            "end": "2026-04-03",
            "transparency": "transparent",
        })
        assert params["start"] == "2026-04-01"
        assert params["end"] == "2026-04-03"
        assert params["transparency"] == "transparent"

        fields = _preview_map(_run(handler.render_preview(params)))
        assert fields["Start"]["value"] == "Apr 1, 2026 (all day)"
        assert fields["End"]["value"] == "Apr 2, 2026 (all day)"  # exclusive end shown inclusive
        assert fields["Show as"]["value"] == "Free (transparent)"
        assert fields["Notifications"]["value"] == "None (no attendees)"

        result = _run(handler.execute(params, _user()))
        assert result["success"] is True
        body = captured[0]["kwargs"]["json"]
        assert body["start"] == {"date": "2026-04-01"}
        assert body["end"] == {"date": "2026-04-03"}
        assert body["transparency"] == "transparent"
        assert captured[0]["kwargs"]["params"] is None

    def test_all_day_validation_errors(self):
        handler = self._handler()
        with pytest.raises(ValueError, match="exclusive"):
            handler.validate_params({
                "summary": "Offsite",
                "start": "2026-04-01",
                "end": "2026-04-01",
            })
        with pytest.raises(ValueError, match="both be all-day"):
            handler.validate_params({
                "summary": "Offsite",
                "start": "2026-04-01",
                "end": "2026-04-01T17:00:00Z",
            })
        with pytest.raises(ValueError, match="valid YYYY-MM-DD"):
            handler.validate_params({
                "summary": "Offsite",
                "start": "2026-02-30",
                "end": "2026-03-01",
            })

    def test_google_meet_recurrence_optional_attendees_and_send_updates(self, monkeypatch):
        captured = []

        async def _fake_request(client, user, method, url, **kwargs):
            captured.append({"method": method, "url": url, "kwargs": kwargs})
            return _FakeResponse({
                "id": "meet1",
                "htmlLink": "https://calendar.google.com/event?eid=meet1",
                "summary": "Design Sync",
                "conferenceData": {
                    "entryPoints": [
                        {"entryPointType": "phone", "uri": "tel:+1234567890"},
                        {"entryPointType": "video", "uri": "https://meet.google.com/xyz-abcd-efg"},
                    ],
                },
            })

        monkeypatch.setattr(
            "chat.action_request_types.create_calendar_invite.make_authenticated_request",
            _fake_request,
        )
        handler = self._handler()
        params = handler.validate_params({
            "summary": "Design Sync",
            "start": "2026-03-18T10:00:00-07:00",
            "end": "2026-03-18T10:30:00-07:00",
            "time_zone": "America/Los_Angeles",
            "attendees": [
                "alice@example.com",
                {"email": "bob@example.com", "optional": True},
            ],
            "add_google_meet": True,
            "recurrence": [
                "RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR;COUNT=6",
                "EXDATE;VALUE=DATE:20260325",
            ],
            "send_updates": "none",
        })
        fields = _preview_map(_run(handler.render_preview(params)))
        assert fields["Attendees"]["value"] == "alice@example.com, bob@example.com (optional)"
        assert fields["Video call"]["value"] == "Google Meet link will be generated"
        assert fields["Recurrence"]["value"] == "Weekly on Mon, Wed, Fri, 6 times; excluding Mar 25, 2026"
        assert fields["Notifications"]["value"] == "None (no invite emails will be sent)"

        result = _run(handler.execute(params, _user()))
        assert result["meet_link"] == "https://meet.google.com/xyz-abcd-efg"
        req = captured[0]["kwargs"]
        assert req["params"] == {"sendUpdates": "none", "conferenceDataVersion": "1"}
        assert req["json"]["attendees"] == [
            {"email": "alice@example.com"},
            {"email": "bob@example.com", "optional": True},
        ]
        assert req["json"]["recurrence"] == [
            "RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR;COUNT=6",
            "EXDATE;VALUE=DATE:20260325",
        ]
        assert req["json"]["conferenceData"]["createRequest"]["conferenceSolutionKey"] == {
            "type": "hangoutsMeet",
        }

    def test_recurrence_validation_and_human_preview_cases(self):
        from chat.action_request_types._calendar import (
            _format_recurrence_preview,
            _validate_recurrence,
        )

        assert _format_recurrence_preview(["RRULE:FREQ=DAILY"]) == "Daily"
        assert _format_recurrence_preview(["RRULE:FREQ=DAILY;INTERVAL=2"]) == "Every 2 days"
        assert _format_recurrence_preview(["RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"]) == (
            "Every weekday (Mon–Fri)"
        )
        assert _format_recurrence_preview(["RRULE:FREQ=MONTHLY;BYDAY=2TU;UNTIL=20261231T235959Z"]) == (
            "Monthly on the 2nd Tue, until Dec 31, 2026"
        )
        assert _format_recurrence_preview(["RRULE:FREQ=MONTHLY;BYDAY=-1FR"]) == (
            "Monthly on the last Fri"
        )

        with pytest.raises(ValueError, match="list of RFC 5545"):
            _validate_recurrence("RRULE:FREQ=DAILY")
        with pytest.raises(ValueError, match="FREQ"):
            _validate_recurrence(["RRULE:COUNT=5"])
        with pytest.raises(ValueError, match="both COUNT and UNTIL"):
            _validate_recurrence(["RRULE:FREQ=DAILY;COUNT=5;UNTIL=20261231"])
        with pytest.raises(ValueError, match="at least one RRULE"):
            _validate_recurrence(["EXDATE;VALUE=DATE:20260325"])
        with pytest.raises(ValueError, match="no newlines"):
            _validate_recurrence(["RRULE:FREQ=DAILY\nEXDATE:20260325"])
        with pytest.raises(ValueError, match="Invalid EXDATE"):
            _validate_recurrence(["RRULE:FREQ=DAILY", "EXDATE:not-a-date"])
        with pytest.raises(ValueError, match="invalid TZID"):
            _validate_recurrence(["RRULE:FREQ=DAILY", "EXDATE;TZID=Not/AZone:20260325T100000"])
        with pytest.raises(ValueError, match="Unsupported RRULE parameter"):
            _validate_recurrence(["RRULE:FREQ=DAILY;FOO=BAR"])

    def test_attendee_object_validation_errors(self):
        handler = self._handler()
        base = {
            "summary": "Sync",
            "start": "2026-03-18T10:00:00Z",
            "end": "2026-03-18T10:30:00Z",
        }
        with pytest.raises(ValueError, match="attendees\\[0\\]\\.role"):
            handler.validate_params({**base, "attendees": [{"email": "a@b.com", "role": "host"}]})
        with pytest.raises(ValueError, match="optional must be a boolean"):
            handler.validate_params({**base, "attendees": [{"email": "a@b.com", "optional": "yes"}]})
        with pytest.raises(ValueError, match="valid email"):
            handler.validate_params({**base, "attendees": [{"email": "nope", "optional": True}]})


# ===========================================================================
# 2. RespondToCalendarEventHandler (RSVP)
# ===========================================================================


class TestRespondToCalendarEvent:
    def _handler(self):
        from chat.action_request_types.respond_to_calendar_event import (
            RespondToCalendarEventHandler,
        )
        return RespondToCalendarEventHandler()

    def _params(self, **overrides):
        p = {
            "event_id": "evt123",
            "calendar_id": "primary",
            "expected_updated": UPDATED,
            "response_status": "accepted",
        }
        p.update(overrides)
        return p

    def _mock_api(self, monkeypatch, *, event=None, get_status=200, patch_status=200,
                  captured=None, raise_on_get=None):
        event = _live_event() if event is None else event

        async def _fake_request(client, user, method, url, **kwargs):
            if captured is not None:
                captured.append({"method": method, "url": url, "kwargs": kwargs})
            if "/calendarList/" in url:
                return _FakeResponse({"summary": "Work"})
            if method == "GET":
                if raise_on_get is not None:
                    raise raise_on_get
                return _FakeResponse(event if get_status == 200 else {}, status_code=get_status)
            if method == "PATCH":
                merged = dict(event)
                merged.update(kwargs.get("json") or {})
                merged["updated"] = "2026-03-11T01:00:00.000Z"
                return _FakeResponse(
                    merged if patch_status == 200 else {"error": {"message": "rsvp failed"}},
                    status_code=patch_status,
                )
            return _FakeResponse({}, status_code=500)

        monkeypatch.setattr(
            "chat.action_request_types.respond_to_calendar_event.make_authenticated_request",
            _fake_request,
        )
        monkeypatch.setattr(
            "chat.action_request_types.create_calendar_invite.make_authenticated_request",
            _fake_request,
        )

    def test_metadata_and_registration(self):
        from chat.action_request_types import get_handler
        from db.models import ActionRequestType

        handler = self._handler()
        assert handler.type_name == ActionRequestType.RESPOND_TO_CALENDAR_EVENT
        assert handler.display_name == "Respond to Calendar Event"
        assert handler.approve_label == "Respond"
        assert handler.resolved_label == "Responded"
        assert get_handler("respond_to_calendar_event") is not None

    def test_validate_params(self):
        handler = self._handler()
        validated = handler.validate_params(self._params(
            response_status="  Tentative ",
            comment="  Joining 5 min late ",
            send_updates="none",
        ))
        assert validated["response_status"] == "tentative"
        assert validated["comment"] == "Joining 5 min late"
        assert validated["send_updates"] == "none"

        with pytest.raises(ValueError, match="response_status"):
            handler.validate_params(self._params(response_status="maybe"))
        with pytest.raises(ValueError, match="expected_updated"):
            handler.validate_params({"event_id": "evt123", "response_status": "accepted"})
        with pytest.raises(ValueError, match="event_id"):
            handler.validate_params({"expected_updated": UPDATED, "response_status": "accepted"})

    def test_upstream_checks_and_preview(self, monkeypatch):
        self._mock_api(monkeypatch, event=_live_event(recurringEventId="master1"))
        handler = self._handler()
        params = handler.validate_params(self._params(
            response_status="declined",
            comment="Out of office",
        ))
        params = _run(handler.validate_against_upstream(params, _user()))
        _run(handler.enrich_params_for_preview(params, _user()))
        assert params["calendar_name"] == "Work"

        fields = _preview_map(_run(handler.render_preview(params)))
        assert fields["Event"]["value"] == "Weekly Review"
        assert fields["Calendar"]["value"] == "Work"
        assert fields["Scope"]["value"] == "This occurrence only"
        assert "Mar 18, 2026" in fields["When"]["value"]
        assert fields["Organizer"]["value"] == "organizer@example.com"
        assert fields["Response"]["value"] == "Needs action  →  Declined"
        assert fields["Comment"]["value"] == "Out of office"
        assert fields["Notifications"]["value"] == "Organizer will be notified"

    def test_upstream_rejects_missing_self_stale_cancelled_and_noop(self, monkeypatch):
        handler = self._handler()

        # Not an attendee (no self: true)
        no_self = _live_event(attendees=[{"email": "bob@example.com", "responseStatus": "accepted"}])
        self._mock_api(monkeypatch, event=no_self)
        with pytest.raises(ValueError, match="self: true"):
            _run(handler.validate_against_upstream(handler.validate_params(self._params()), _user()))

        # Stale expected_updated
        self._mock_api(monkeypatch, event=_live_event(updated="2026-03-11T09:00:00Z"))
        with pytest.raises(ValueError, match="expected_updated does not match"):
            _run(handler.validate_against_upstream(handler.validate_params(self._params()), _user()))

        # Cancelled
        self._mock_api(monkeypatch, event=_live_event(status="cancelled"))
        with pytest.raises(ValueError, match="cancelled"):
            _run(handler.validate_against_upstream(handler.validate_params(self._params()), _user()))

        # 404
        self._mock_api(monkeypatch, get_status=404)
        with pytest.raises(ValueError, match="Event not found"):
            _run(handler.validate_against_upstream(handler.validate_params(self._params()), _user()))

        # No-op (already accepted with same comment)
        already = _live_event(attendees=[
            {"email": "me@example.com", "self": True, "responseStatus": "accepted", "comment": "On it"},
        ])
        self._mock_api(monkeypatch, event=already)
        with pytest.raises(ValueError, match="No changes"):
            _run(handler.validate_against_upstream(
                handler.validate_params(self._params(response_status="accepted", comment="On it")),
                _user(),
            ))

        # Transient error falls through
        self._mock_api(monkeypatch, get_status=503)
        p = handler.validate_params(self._params())
        assert _run(handler.validate_against_upstream(p, _user())) == p

    def test_execute_patches_only_self_attendee_and_preserves_others(self, monkeypatch):
        captured = []
        self._mock_api(monkeypatch, captured=captured)
        handler = self._handler()
        params = handler.validate_params(self._params(
            response_status="tentative",
            comment="Joining 5 min late",
        ))
        result = _run(handler.execute(params, _user()))

        patch = [c for c in captured if c["method"] == "PATCH"]
        assert len(patch) == 1
        body = patch[0]["kwargs"]["json"]
        assert set(body) == {"attendees"}
        assert body["attendees"] == [
            {"email": "organizer@example.com", "organizer": True, "responseStatus": "accepted"},
            {
                "email": "me@example.com",
                "self": True,
                "displayName": "Me",
                "responseStatus": "tentative",
                "optional": True,
                "comment": "Joining 5 min late",
            },
            {"email": "bob@example.com", "responseStatus": "accepted"},
        ]
        assert patch[0]["kwargs"]["params"] == {"sendUpdates": "all"}
        assert result["success"] is True
        assert result["response_status"] == "tentative"
        assert result["comment"] == "Joining 5 min late"

    def test_execute_clears_comment_when_empty_string(self, monkeypatch):
        captured = []
        event = _live_event(attendees=[
            {"email": "me@example.com", "self": True, "responseStatus": "accepted", "comment": "Old note"},
        ])
        self._mock_api(monkeypatch, event=event, captured=captured)
        handler = self._handler()
        params = handler.validate_params(self._params(response_status="accepted", comment=""))
        _run(handler.execute(params, _user()))
        patched_self = [c for c in captured if c["method"] == "PATCH"][0]["kwargs"]["json"]["attendees"][0]
        assert "comment" not in patched_self
        assert patched_self["responseStatus"] == "accepted"

    def test_execute_toctou_and_scope_checks(self, monkeypatch):
        handler = self._handler()
        params = handler.validate_params(self._params())
        with pytest.raises(RuntimeError, match="not connected"):
            _run(handler.execute(params, _user(connected=False)))
        with pytest.raises(RuntimeError, match="reconnecting Google Services"):
            _run(handler.execute(params, _user(scopes=("https://www.googleapis.com/auth/calendar.readonly",))))

        captured = []
        self._mock_api(monkeypatch, event=_live_event(updated="2026-03-11T09:00:00Z"), captured=captured)
        with pytest.raises(RuntimeError, match="changed since this request was created"):
            _run(handler.execute(params, _user()))
        assert [c["method"] for c in captured] == ["GET"]


# ===========================================================================
# 3. DeleteCalendarEventHandler
# ===========================================================================


class TestDeleteCalendarEvent:
    def _handler(self):
        from chat.action_request_types.delete_calendar_event import DeleteCalendarEventHandler
        return DeleteCalendarEventHandler()

    def _mock_api(self, monkeypatch, *, event=None, get_status=200, delete_status=204,
                  captured=None, raise_on_get=None):
        event = _live_event() if event is None else event

        async def _fake_request(client, user, method, url, **kwargs):
            if captured is not None:
                captured.append({"method": method, "url": url, "kwargs": kwargs})
            if "/calendarList/" in url:
                return _FakeResponse({"summary": "Work"})
            if method == "GET":
                if raise_on_get is not None:
                    raise raise_on_get
                return _FakeResponse(event if get_status == 200 else {}, status_code=get_status)
            if method == "DELETE":
                if delete_status == 204:
                    return _FakeResponse(None, status_code=204)
                return _FakeResponse({"error": {"message": "delete failed"}}, status_code=delete_status)
            return _FakeResponse({}, status_code=500)

        monkeypatch.setattr(
            "chat.action_request_types.delete_calendar_event.make_authenticated_request",
            _fake_request,
        )
        monkeypatch.setattr(
            "chat.action_request_types.create_calendar_invite.make_authenticated_request",
            _fake_request,
        )

    def test_metadata_and_registration(self):
        from chat.action_request_types import get_handler
        from db.models import ActionRequestType

        handler = self._handler()
        assert handler.type_name == ActionRequestType.DELETE_CALENDAR_EVENT
        assert handler.display_name == "Delete Calendar Event"
        assert handler.approve_label == "Delete"
        assert handler.resolved_label == "Deleted"
        assert get_handler("delete_calendar_event") is not None

    def test_upstream_snapshot_and_preview_with_recurring_scope(self, monkeypatch):
        self._mock_api(monkeypatch, event=_live_event(recurrence=["RRULE:FREQ=WEEKLY"]))
        handler = self._handler()
        params = handler.validate_params({"event_id": "evt123"})
        params = _run(handler.validate_against_upstream(params, _user()))
        _run(handler.enrich_params_for_preview(params, _user()))

        fields = _preview_map(_run(handler.render_preview(params)))
        assert fields["Event"]["value"] == "Weekly Review"
        assert fields["Calendar"]["value"] == "Work"
        assert fields["Scope"]["value"] == "Entire recurring series"
        assert "Mar 18, 2026" in fields["When"]["value"]
        assert fields["Location"]["value"] == "Conf Room B"
        assert "bob@example.com" in fields["Attendees"]["value"]
        assert fields["Notifications"]["value"] == "All attendees will be emailed about the cancellation"

    def test_upstream_rejects_404_cancelled_and_stale_expected_updated(self, monkeypatch):
        handler = self._handler()

        self._mock_api(monkeypatch, get_status=404)
        with pytest.raises(ValueError, match="Event not found"):
            _run(handler.validate_against_upstream(
                handler.validate_params({"event_id": "evt123"}), _user(),
            ))

        self._mock_api(monkeypatch, event=_live_event(status="cancelled"))
        with pytest.raises(ValueError, match="already cancelled"):
            _run(handler.validate_against_upstream(
                handler.validate_params({"event_id": "evt123"}), _user(),
            ))

        self._mock_api(monkeypatch, event=_live_event(updated="2026-03-11T09:00:00Z"))
        with pytest.raises(ValueError, match="expected_updated does not match"):
            _run(handler.validate_against_upstream(
                handler.validate_params({"event_id": "evt123", "expected_updated": UPDATED}),
                _user(),
            ))

    def test_execute_delete_defaults_and_overrides_send_updates(self, monkeypatch):
        # With attendees, default sendUpdates=all
        captured = []
        self._mock_api(monkeypatch, captured=captured)
        handler = self._handler()
        result = _run(handler.execute(handler.validate_params({"event_id": "evt123"}), _user()))
        delete_call = [c for c in captured if c["method"] == "DELETE"][0]
        assert delete_call["url"].endswith("/calendars/primary/events/evt123")
        assert delete_call["kwargs"]["params"] == {"sendUpdates": "all"}
        assert result == {
            "success": True,
            "calendar_id": "primary",
            "event_id": "evt123",
            "summary": "Weekly Review",
            "send_updates": "all",
            "deleted": True,
        }

        # Explicit send_updates=none
        captured.clear()
        result_silent = _run(handler.execute(
            handler.validate_params({"event_id": "evt123", "send_updates": "none"}),
            _user(),
        ))
        assert [c for c in captured if c["method"] == "DELETE"][0]["kwargs"]["params"] == {
            "sendUpdates": "none",
        }
        assert result_silent["send_updates"] == "none"

        # No attendees -> default sendUpdates=none
        captured.clear()
        self._mock_api(monkeypatch, event=_live_event(attendees=[]), captured=captured)
        result_solo = _run(handler.execute(handler.validate_params({"event_id": "evt123"}), _user()))
        assert [c for c in captured if c["method"] == "DELETE"][0]["kwargs"]["params"] == {
            "sendUpdates": "none",
        }
        assert result_solo["send_updates"] == "none"

    def test_execute_handles_410_and_scope_checks(self, monkeypatch):
        handler = self._handler()
        params = handler.validate_params({"event_id": "evt123"})
        with pytest.raises(RuntimeError, match="not connected"):
            _run(handler.execute(params, _user(connected=False)))

        self._mock_api(monkeypatch, delete_status=410)
        with pytest.raises(RuntimeError, match="already been deleted"):
            _run(handler.execute(params, _user()))


# ===========================================================================
# 4. Read-path allow-lists (freeBusy, instances, timezone) & system:calendar
# ===========================================================================


class TestCalendarReadPathAndSkillCatalog:
    def test_calendar_allow_lists(self):
        from chat.gemini_api.authed_get import _SERVICE_REGISTRY

        entry = _SERVICE_REGISTRY["www.googleapis.com/calendar/v3"]
        get_pats = entry["_allowed_endpoints"]
        post_pats = entry["_allowed_post_endpoints"]

        # GET allow-list includes timezone + recurring instances, excludes freeBusy
        assert any(p.match("/calendar/v3/users/me/settings/timezone") for p in get_pats)
        assert any(p.match("/calendar/v3/calendars/primary/events/abc123/instances") for p in get_pats)
        assert not any(p.match("/calendar/v3/freeBusy") for p in get_pats)

        # POST allow-list includes ONLY freeBusy; event writes are unreachable
        assert any(p.match("/calendar/v3/freeBusy") for p in post_pats)
        assert not any(p.match("/calendar/v3/calendars/primary/events") for p in post_pats)
        assert not any(p.match("/calendar/v3/calendars/primary/events/abc123") for p in post_pats)

    def test_freebusy_via_authed_post_and_rejected_via_authed_get(self, monkeypatch):
        from chat.gemini_api import authed_get
        from chat.gemini_api.authed_get import handle_authed_get, handle_authed_post

        captured = []

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return None

            async def post(self, url, headers=None, json=None):
                captured.append(("POST", str(url), json))
                return httpx.Response(200, json={"kind": "calendar#freeBusy", "calendars": {}})

            async def get(self, url, headers=None):
                captured.append(("GET", str(url), None))
                return httpx.Response(200, json={"id": "timezone", "value": "America/Los_Angeles"})

        class _FakeCreds:
            token = "ya29.test"

        async def _fake_loader(user):
            return _FakeCreds()

        monkeypatch.setattr(authed_get.httpx, "AsyncClient", _FakeClient)
        monkeypatch.setitem(
            authed_get._SERVICE_REGISTRY["www.googleapis.com/calendar/v3"],
            "load_credentials",
            _fake_loader,
        )

        body = {
            "timeMin": "2026-03-18T15:00:00Z",
            "timeMax": "2026-03-19T01:00:00Z",
            "items": [{"id": "primary"}, {"id": "colleague@example.com"}],
        }
        post_res = json.loads(_run(handle_authed_post(
            "https://www.googleapis.com/calendar/v3/freeBusy",
            body=body,
            user=_user(),
        )))
        assert post_res["kind"] == "calendar#freeBusy"
        assert captured[0] == ("POST", "https://www.googleapis.com/calendar/v3/freeBusy", body)

        # GET on freeBusy is rejected
        get_err = json.loads(_run(handle_authed_get(
            "https://www.googleapis.com/calendar/v3/freeBusy",
            user=_user(),
        )))
        assert "not allowed" in get_err["error"]

        # POST on events is rejected (writes must go through action requests)
        write_err = json.loads(_run(handle_authed_post(
            "https://www.googleapis.com/calendar/v3/calendars/primary/events",
            body={"summary": "Sneaky"},
            user=_user(),
        )))
        assert "not allowed" in write_err["error"]

        # GET on settings/timezone succeeds
        tz_res = json.loads(_run(handle_authed_get(
            "https://www.googleapis.com/calendar/v3/users/me/settings/timezone",
            user=_user(),
        )))
        assert tz_res["value"] == "America/Los_Angeles"

    def test_system_calendar_catalog_description_is_accurate(self):
        from chat.system_skills import CATALOG

        skill = CATALOG["system:calendar"]
        assert "free/busy via authed_get" not in skill.description
        assert "authed_post" in skill.description
        assert "edit" in skill.description.lower()
        assert "rsvp" in skill.description.lower()
        assert "delete" in skill.description.lower()
