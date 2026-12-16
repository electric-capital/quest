"""Shared Google Calendar helpers for calendar action-request handlers.

Used by ``create_calendar_invite.py``, ``edit_calendar_event.py``,
``respond_to_calendar_event.py``, and ``delete_calendar_event.py``: API
constants, OAuth reauth/error helpers, RFC3339 & all-day date parsing and
preview formatting, attendee / recurrence / transparency / Meet /
``send_updates`` validation, and live-event snapshotting.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from dateutil import parser as dateutil_parser
from dateutil.rrule import rrulestr

from chat.action_request_types._google import _extract_google_api_error
from chat.action_request_types._param_validation import reject_unknown_params

logger = logging.getLogger(__name__)

CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"
CALENDAR_EVENTS_SCOPE = "https://www.googleapis.com/auth/calendar.events"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_@.\-]{1,1024}$")

VALID_SEND_UPDATES = frozenset({"all", "externalOnly", "none"})
VALID_TRANSPARENCIES = frozenset({"opaque", "transparent"})
VALID_RESPONSE_STATUSES = frozenset({"accepted", "declined", "tentative"})

_ATTENDEE_ALLOWED_KEYS = frozenset({"email", "optional"})

_VALID_RRULE_FREQS = frozenset({"DAILY", "WEEKLY", "MONTHLY", "YEARLY"})
_VALID_RRULE_KEYS = frozenset({
    "FREQ",
    "UNTIL",
    "COUNT",
    "INTERVAL",
    "BYSECOND",
    "BYMINUTE",
    "BYHOUR",
    "BYDAY",
    "BYMONTHDAY",
    "BYYEARDAY",
    "BYWEEKNO",
    "BYMONTH",
    "BYSETPOS",
    "WKST",
})
_EXDATE_RE = re.compile(
    r"^EXDATE(?:;(?:VALUE=DATE|TZID=[^:;]+))*:([0-9T,Z]+)$"
)
_EXDATE_TOKEN_RE = re.compile(r"^(\d{8})(?:T(\d{6})(Z?))?$")
_BYDAY_TOKEN_RE = re.compile(r"^([+-]?\d+)?(MO|TU|WE|TH|FR|SA|SU)$")

_DAY_NAMES = {
    "MO": "Mon",
    "TU": "Tue",
    "WE": "Wed",
    "TH": "Thu",
    "FR": "Fri",
    "SA": "Sat",
    "SU": "Sun",
}

_RESPONSE_STATUS_LABELS = {
    "accepted": "Accepted",
    "declined": "Declined",
    "tentative": "Tentative",
    "needsAction": "Needs action",
}


# ---------------------------------------------------------------------------
# Reauth / URL / error helpers
# ---------------------------------------------------------------------------


def _calendar_reauth_message() -> str:
    return (
        "Google Calendar write access requires reconnecting Google Services via "
        "Settings > Data Connections."
    )


def _event_url(params: dict) -> str:
    calendar_path = quote(str(params.get("calendar_id") or "primary"), safe="")
    event_path = quote(str(params["event_id"]), safe="")
    return f"{CALENDAR_API_BASE}/calendars/{calendar_path}/events/{event_path}"


def _reauth_or_api_error(response: httpx.Response, *, what: str) -> RuntimeError:
    if response.status_code in (401, 403):
        error_text = _extract_google_api_error(response).lower()
        if "insufficient" in error_text or "permission" in error_text or "scope" in error_text:
            return RuntimeError(_calendar_reauth_message())
    return RuntimeError(
        f"Google Calendar API error ({what}): {_extract_google_api_error(response)}"
    )


# ---------------------------------------------------------------------------
# Time / date helpers
# ---------------------------------------------------------------------------


def _normalize_timezone(time_zone: object) -> str | None:
    if time_zone is None:
        return None
    time_zone_str = str(time_zone).strip()
    if not time_zone_str:
        return None
    try:
        ZoneInfo(time_zone_str)
    except Exception as exc:
        raise ValueError(f"time_zone must be a valid IANA timezone: {time_zone_str}") from exc
    return time_zone_str


def _is_all_day(value: str | None) -> bool:
    return bool(value) and bool(_DATE_ONLY_RE.match(value))


def _parse_event_datetime(value: object, field_name: str, time_zone: str | None) -> datetime:
    if value is None or not str(value).strip():
        raise ValueError(f"Missing required parameter: {field_name}")

    raw_value = str(value).strip()
    try:
        parsed = dateutil_parser.isoparse(raw_value)
    except Exception as exc:
        raise ValueError(
            f"{field_name} must be a valid RFC3339 datetime"
        ) from exc

    if parsed.tzinfo is None:
        if not time_zone:
            raise ValueError(
                f"{field_name} must include a timezone offset or provide time_zone"
            )
        parsed = parsed.replace(tzinfo=ZoneInfo(time_zone))

    return parsed


def _parse_event_time(value: object, field_name: str, time_zone: str | None) -> str:
    """Normalize a model-supplied start/end.

    Accepts an all-day ``YYYY-MM-DD`` date (returned unchanged) or an
    RFC3339 datetime (returned as an aware ISO string, the naive case
    localized to ``time_zone``). Raises ValueError on anything else.
    """
    if value is None or not str(value).strip():
        raise ValueError(f"Missing required parameter: {field_name}")
    raw = str(value).strip()
    if _DATE_ONLY_RE.match(raw):
        try:
            date.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError(f"{field_name} must be a valid YYYY-MM-DD date") from exc
        return raw
    return _parse_event_datetime(raw, field_name, time_zone).isoformat()


def _time_sort_key(value: str) -> datetime:
    """A comparable datetime for either an all-day date or an RFC3339 value."""
    if _is_all_day(value):
        return datetime.combine(date.fromisoformat(value), datetime.min.time())
    return dateutil_parser.isoparse(value)


def _check_order(start: str, end: str) -> None:
    if _is_all_day(start) != _is_all_day(end):
        raise ValueError(
            "start and end must both be all-day dates (YYYY-MM-DD) or both "
            "be RFC3339 datetimes. When switching an event between timed and "
            "all-day, supply both start and end."
        )
    if _time_sort_key(end) <= _time_sort_key(start):
        if _is_all_day(start):
            raise ValueError(
                "end must be after start (all-day end dates are exclusive: "
                "a one-day event on 2026-03-18 ends on 2026-03-19)"
            )
        raise ValueError("end must be after start")


def _same_instant(a: object, b: object) -> bool:
    """Whether two RFC3339 strings name the same instant (format-tolerant)."""
    a_str = str(a or "").strip()
    b_str = str(b or "").strip()
    if a_str == b_str:
        return True
    if not a_str or not b_str:
        return False
    try:
        return dateutil_parser.isoparse(a_str) == dateutil_parser.isoparse(b_str)
    except (ValueError, OverflowError):
        return False


def _live_time(bound: dict | None) -> str | None:
    """The comparable string form of a live event start/end object."""
    if not isinstance(bound, dict):
        return None
    if bound.get("date"):
        return str(bound["date"])
    if bound.get("dateTime"):
        return str(bound["dateTime"])
    return None


def _format_date_label(d: date) -> str:
    return d.strftime("%b %d, %Y").replace(" 0", " ")


def _format_preview_datetime(value: str, time_zone: str | None) -> str:
    parsed = dateutil_parser.isoparse(value)
    if time_zone:
        try:
            parsed = parsed.astimezone(ZoneInfo(time_zone))
        except Exception:
            logger.warning(
                "[calendar_invite] Failed to convert preview datetime to %s",
                time_zone,
                exc_info=True,
            )
    month_day = parsed.strftime("%b %d, %Y").replace(" 0", " ")
    time_part = parsed.strftime("%I:%M %p").lstrip("0")
    zone_part = parsed.strftime("%Z")
    return f"{month_day}, {time_part} {zone_part}".strip()


def _format_preview_time(value: str | None, time_zone: str | None) -> str:
    if not value:
        return ""
    if _is_all_day(value):
        parsed = date.fromisoformat(value)
        return _format_date_label(parsed) + " (all day)"
    try:
        return _format_preview_datetime(value, time_zone)
    except (ValueError, OverflowError):
        return value


def _format_preview_end(value: str | None, time_zone: str | None) -> str:
    """All-day end dates are exclusive in the API; show the inclusive day."""
    if value and _is_all_day(value):
        inclusive = date.fromisoformat(value) - timedelta(days=1)
        return _format_date_label(inclusive) + " (all day)"
    return _format_preview_time(value, time_zone)


def _format_event_range(start: str | None, end: str | None, time_zone: str | None) -> str:
    """Compact single-line range for RSVP / Delete approval cards."""
    if not start:
        return ""
    if _is_all_day(start):
        start_d = date.fromisoformat(start)
        if end and _is_all_day(end):
            inclusive_end = date.fromisoformat(end) - timedelta(days=1)
            if inclusive_end <= start_d:
                return f"{_format_date_label(start_d)} (all day)"
            return f"{_format_date_label(start_d)} – {_format_date_label(inclusive_end)} (all day)"
        return f"{_format_date_label(start_d)} (all day)"
    start_str = _format_preview_time(start, time_zone)
    if not end:
        return start_str
    end_str = _format_preview_time(end, time_zone)
    return f"{start_str} – {end_str}"


# ---------------------------------------------------------------------------
# Common parameter validators
# ---------------------------------------------------------------------------


def _validate_event_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing required parameter: event_id")
    event_id = value.strip()
    if not _EVENT_ID_RE.match(event_id):
        raise ValueError(
            f"event_id does not look like a Google Calendar event id: "
            f"'{event_id[:80]}'. Pass the `id` field from a Calendar API "
            "event read, not the event URL."
        )
    return event_id


def _validate_expected_updated(value: object, *, required: bool = True) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if not required:
            return None
        raise ValueError(
            "Missing required parameter: expected_updated. Read the event "
            "first (authed_get on /calendars/{calendarId}/events/{eventId}) "
            "and pass its `updated` timestamp, so the write can be verified "
            "against the live event."
        )
    if not isinstance(value, str):
        raise ValueError(
            "expected_updated must be the event's `updated` RFC3339 timestamp"
        )
    expected_updated = value.strip()
    try:
        dateutil_parser.isoparse(expected_updated)
    except (ValueError, OverflowError) as exc:
        raise ValueError(
            "expected_updated must be the event's `updated` RFC3339 timestamp"
        ) from exc
    return expected_updated


def _validate_send_updates(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("send_updates must be one of: all, externalOnly, none")
    cleaned = value.strip()
    if cleaned not in VALID_SEND_UPDATES:
        raise ValueError(
            f"send_updates must be one of: all, externalOnly, none (got {cleaned!r})"
        )
    return cleaned


def _validate_transparency(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("transparency must be 'opaque' (busy) or 'transparent' (free)")
    cleaned = value.strip().lower()
    if cleaned not in VALID_TRANSPARENCIES:
        raise ValueError(
            f"transparency must be 'opaque' (busy) or 'transparent' (free) (got {value!r})"
        )
    return cleaned


def _validate_add_google_meet(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("add_google_meet must be a boolean")
    return value


def _format_transparency(value: str | None) -> str:
    if value == "transparent":
        return "Free (transparent)"
    if value == "opaque":
        return "Busy (opaque)"
    return str(value or "")


def _format_response_status(value: str | None) -> str:
    if not value:
        return ""
    return _RESPONSE_STATUS_LABELS.get(value, value.capitalize())


def _format_send_updates_preview(
    send_updates: str | None,
    *,
    has_attendees: bool | None,
    action: str,
) -> str:
    """Human-readable Notifications preview row across calendar actions."""
    if action == "respond":
        effective = send_updates or "all"
        if effective == "none":
            return "None (organizer will not be emailed)"
        if effective == "externalOnly":
            return "External organizer only will be emailed"
        return "Organizer will be notified"

    if action == "delete":
        if has_attendees is False:
            return "None (no attendees)"
        effective = send_updates or ("all" if has_attendees else "none")
        if has_attendees is None and send_updates is None:
            return "Default (attendees will be emailed if present)"
        if effective == "none":
            return "None (no cancellation emails will be sent)"
        if effective == "externalOnly":
            return "External attendees only will be emailed about the cancellation"
        return "All attendees will be emailed about the cancellation"

    if action == "create":
        if not has_attendees:
            if send_updates == "none":
                return "None (no invite emails will be sent)"
            return "None (no attendees)"
        effective = send_updates or "all"
        if effective == "none":
            return "None (no invite emails will be sent)"
        if effective == "externalOnly":
            return "External attendees only will be emailed"
        return "All attendees will be emailed"

    # action == "edit"
    if has_attendees is False:
        if send_updates == "none":
            return "None (no update emails will be sent)"
        return "None (no attendees)"
    if has_attendees is None:
        if send_updates == "none":
            return "None (no update emails will be sent)"
        if send_updates == "externalOnly":
            return "External attendees only will be emailed about the change"
        if send_updates == "all":
            return "Attendees will be emailed about the change"
        return "Default (attendees will be emailed if present)"
    effective = send_updates or "all"
    if effective == "none":
        return "None (no update emails will be sent)"
    if effective == "externalOnly":
        return "External attendees only will be emailed about the change"
    return "Attendees will be emailed about the change"


# ---------------------------------------------------------------------------
# Attendee helpers
# ---------------------------------------------------------------------------


def _attendee_email(entry: str | dict) -> str:
    if isinstance(entry, dict):
        return str(entry.get("email") or "")
    return str(entry)


def _attendee_explicit_optional(entry: str | dict) -> bool | None:
    if isinstance(entry, dict) and "optional" in entry:
        return bool(entry["optional"])
    return None


def _format_attendee_preview(entry: str | dict) -> str:
    email = _attendee_email(entry)
    if _attendee_explicit_optional(entry) is True:
        return f"{email} (optional)"
    return email


def _validate_attendees(
    raw_attendees: object,
    *,
    preserve_explicit_required: bool = False,
) -> list[str | dict]:
    """Validate and normalize a list of attendees.

    Each element may be either an email string (``"alice@example.com"``) or
    an object ``{"email": "bob@example.com", "optional": true}``. Plain
    strings remain strings in the normalized list (preserving backward
    compatibility with existing callers and tests); entries with
    ``optional: true`` (or ``optional: false`` when
    *preserve_explicit_required* is True, so edits can flip an existing
    optional attendee back to required) are stored as dicts.
    """
    if not isinstance(raw_attendees, list):
        raise ValueError(
            "attendees must be a list of email addresses or "
            "{email, optional} objects"
        )

    normalized: list[str | dict] = []
    seen_index: dict[str, int] = {}

    for idx, attendee in enumerate(raw_attendees):
        explicit_optional: bool | None = None
        if isinstance(attendee, dict):
            reject_unknown_params(
                f"attendees[{idx}]",
                attendee,
                _ATTENDEE_ALLOWED_KEYS,
                path=f"attendees[{idx}]",
            )
            raw_email = attendee.get("email")
            if not isinstance(raw_email, str) or not raw_email.strip():
                raise ValueError(
                    f"attendees[{idx}].email must be a non-empty email address"
                )
            email = raw_email.strip()
            if "optional" in attendee:
                if not isinstance(attendee["optional"], bool):
                    raise ValueError(
                        f"attendees[{idx}].optional must be a boolean"
                    )
                explicit_optional = attendee["optional"]
        else:
            email = str(attendee).strip()
            if not email:
                continue

        if not _EMAIL_RE.match(email):
            raise ValueError(f"attendees must contain valid email addresses: {email}")

        key = email.lower()
        if key in seen_index:
            continue
        seen_index[key] = len(normalized)

        if explicit_optional is True:
            normalized.append({"email": email, "optional": True})
        elif explicit_optional is False and preserve_explicit_required:
            normalized.append({"email": email, "optional": False})
        else:
            normalized.append(email)

    return normalized


# ---------------------------------------------------------------------------
# Recurrence helpers (RFC 5545 RRULE / EXDATE)
# ---------------------------------------------------------------------------


def _parse_rrule_parts(rule_body: str) -> dict[str, str]:
    if not rule_body:
        raise ValueError("RRULE must not be empty")
    parts: dict[str, str] = {}
    for segment in rule_body.split(";"):
        if "=" not in segment:
            raise ValueError(f"Invalid RRULE segment (expected KEY=VALUE): {segment!r}")
        key, val = segment.split("=", 1)
        key = key.strip().upper()
        val = val.strip().upper()
        if not key or not val:
            raise ValueError(f"Invalid RRULE segment: {segment!r}")
        if key not in _VALID_RRULE_KEYS:
            raise ValueError(f"Unsupported RRULE parameter: {key}")
        if key in parts:
            raise ValueError(f"Duplicate RRULE parameter: {key}")
        parts[key] = val
    return parts


def _validate_rrule(rule: str) -> str:
    body = rule[len("RRULE:"):].strip()
    parts = _parse_rrule_parts(body)
    freq = parts.get("FREQ")
    if not freq or freq not in _VALID_RRULE_FREQS:
        raise ValueError(
            "RRULE must specify FREQ as one of DAILY, WEEKLY, MONTHLY, YEARLY"
        )
    if "COUNT" in parts and "UNTIL" in parts:
        raise ValueError("RRULE cannot specify both COUNT and UNTIL")
    for positive_int_key in ("COUNT", "INTERVAL"):
        if positive_int_key in parts:
            try:
                num = int(parts[positive_int_key])
            except ValueError as exc:
                raise ValueError(
                    f"RRULE {positive_int_key} must be a positive integer"
                ) from exc
            if num < 1:
                raise ValueError(f"RRULE {positive_int_key} must be >= 1")

    normalized = "RRULE:" + ";".join(f"{k}={v}" for k, v in parts.items())

    # Validate full RFC 5545 semantics with dateutil.rrule.rrulestr.
    until = parts.get("UNTIL", "")
    dtstart = (
        datetime(2026, 1, 1, tzinfo=timezone.utc)
        if until.endswith("Z")
        else datetime(2026, 1, 1)
    )
    try:
        rrulestr(normalized, dtstart=dtstart)
    except Exception as exc:
        raise ValueError(f"Invalid RFC 5545 RRULE '{rule}': {exc}") from exc

    return normalized


def _validate_exdate(rule: str) -> str:
    match = _EXDATE_RE.match(rule)
    if not match:
        raise ValueError(
            f"Invalid EXDATE entry '{rule}'. Expected format like "
            "'EXDATE;VALUE=DATE:20260325', 'EXDATE:20260325T170000Z', or "
            "'EXDATE;TZID=America/Los_Angeles:20260325T100000'."
        )
    header, _, raw_values = rule.partition(":")
    for param in header.split(";")[1:]:
        if param.startswith("TZID="):
            tzid = param[len("TZID="):]
            try:
                ZoneInfo(tzid)
            except Exception as exc:
                raise ValueError(f"EXDATE has invalid TZID timezone: {tzid}") from exc

    tokens = raw_values.split(",")
    for tok in tokens:
        tmatch = _EXDATE_TOKEN_RE.match(tok)
        if not tmatch:
            raise ValueError(f"Invalid EXDATE value '{tok}' in '{rule}'")
        date_part, time_part, _z = tmatch.groups()
        try:
            if time_part:
                datetime.strptime(date_part + time_part, "%Y%m%d%H%M%S")
            else:
                datetime.strptime(date_part, "%Y%m%d")
        except ValueError as exc:
            raise ValueError(f"Invalid EXDATE calendar date '{tok}' in '{rule}'") from exc
    return rule


def _validate_recurrence(raw: object) -> list[str]:
    """Validate a list of RFC 5545 RRULE / EXDATE strings."""
    if not isinstance(raw, list):
        raise ValueError(
            "recurrence must be a list of RFC 5545 RRULE / EXDATE strings"
        )
    if not raw:
        return []

    validated: list[str] = []
    has_rrule = False
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"recurrence[{idx}] must be a non-empty string")
        entry = item.strip()
        if "\n" in entry or "\r" in entry:
            raise ValueError(
                f"recurrence[{idx}] must be a single RFC 5545 rule (no newlines)"
            )
        upper = entry.upper()
        if upper.startswith("RRULE:"):
            validated.append(_validate_rrule(entry))
            has_rrule = True
        elif upper.startswith("EXDATE:") or upper.startswith("EXDATE;"):
            # Preserve TZID case while uppercasing the property prefix if needed.
            if not entry.startswith("EXDATE"):
                entry = "EXDATE" + entry[len("EXDATE"):]
            validated.append(_validate_exdate(entry))
        else:
            raise ValueError(
                f"recurrence[{idx}] must start with 'RRULE:' or 'EXDATE' (got {entry!r})"
            )

    if not has_rrule:
        raise ValueError("recurrence must include at least one RRULE entry")

    return validated


def _ordinal(n: int) -> str:
    if n == -1:
        return "last"
    if n < 0:
        return f"{abs(n)}th-to-last"
    if 11 <= (n % 100) <= 13:
        return f"{n}th"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _format_byday(byday: str) -> str:
    tokens = [t.strip() for t in byday.split(",") if t.strip()]
    if tokens == ["MO", "TU", "WE", "TH", "FR"]:
        return "Mon–Fri"
    formatted: list[str] = []
    for tok in tokens:
        m = _BYDAY_TOKEN_RE.match(tok)
        if not m:
            formatted.append(tok)
            continue
        pos, day = m.groups()
        day_label = _DAY_NAMES.get(day, day)
        if pos:
            formatted.append(f"the {_ordinal(int(pos))} {day_label}")
        else:
            formatted.append(day_label)
    return ", ".join(formatted)


def _format_rrule_preview(rule: str) -> str:
    body = rule[len("RRULE:"):] if rule.upper().startswith("RRULE:") else rule
    try:
        parts = _parse_rrule_parts(body)
    except ValueError:
        return rule

    freq = parts.get("FREQ", "")
    interval = int(parts.get("INTERVAL", "1"))

    if interval == 1:
        base = {
            "DAILY": "Daily",
            "WEEKLY": "Weekly",
            "MONTHLY": "Monthly",
            "YEARLY": "Yearly",
        }.get(freq, freq.capitalize())
    else:
        unit = {
            "DAILY": "days",
            "WEEKLY": "weeks",
            "MONTHLY": "months",
            "YEARLY": "years",
        }.get(freq, freq.lower())
        base = f"Every {interval} {unit}"

    extras: list[str] = []
    if "BYDAY" in parts:
        byday_text = _format_byday(parts["BYDAY"])
        if freq == "WEEKLY" and interval == 1 and parts["BYDAY"] == "MO,TU,WE,TH,FR":
            base = "Every weekday (Mon–Fri)"
        else:
            extras.append(f"on {byday_text}")
    if "BYMONTHDAY" in parts:
        extras.append(f"on day {parts['BYMONTHDAY']}")
    if "BYMONTH" in parts:
        month_names = [
            date(2026, int(m), 1).strftime("%b")
            for m in parts["BYMONTH"].split(",")
            if m.isdigit() and 1 <= int(m) <= 12
        ]
        if month_names:
            extras.append(f"in {', '.join(month_names)}")

    text = " ".join([base, *extras])

    if "COUNT" in parts:
        count = int(parts["COUNT"])
        text += f", {count} time" if count == 1 else f", {count} times"
    elif "UNTIL" in parts:
        until = parts["UNTIL"]
        m = _EXDATE_TOKEN_RE.match(until)
        if m:
            try:
                d = datetime.strptime(m.group(1), "%Y%m%d").date()
                text += f", until {_format_date_label(d)}"
            except ValueError:
                text += f", until {until}"
        else:
            text += f", until {until}"

    handled = {"FREQ", "INTERVAL", "BYDAY", "BYMONTHDAY", "BYMONTH", "COUNT", "UNTIL", "WKST"}
    unhandled = [f"{k}={v}" for k, v in parts.items() if k not in handled]
    if unhandled:
        text += f" ({';'.join(unhandled)})"

    return text


def _format_recurrence_preview(rules: list[str]) -> str:
    """Render RFC 5545 RRULE / EXDATE entries as human-readable text."""
    rrule_texts: list[str] = []
    exdate_labels: list[str] = []

    for rule in rules:
        upper = rule.upper()
        if upper.startswith("RRULE:"):
            rrule_texts.append(_format_rrule_preview(rule))
        elif upper.startswith("EXDATE"):
            _, _, raw_vals = rule.partition(":")
            for tok in raw_vals.split(","):
                m = _EXDATE_TOKEN_RE.match(tok.strip())
                if m:
                    try:
                        d = datetime.strptime(m.group(1), "%Y%m%d").date()
                        exdate_labels.append(_format_date_label(d))
                        continue
                    except ValueError:
                        pass
                if tok.strip():
                    exdate_labels.append(tok.strip())
        else:
            rrule_texts.append(rule)

    summary = "; ".join(rrule_texts)
    if exdate_labels:
        excl = f"excluding {', '.join(exdate_labels)}"
        summary = f"{summary}; {excl}" if summary else excl
    return summary


# ---------------------------------------------------------------------------
# Conference / Google Meet helpers
# ---------------------------------------------------------------------------


def _build_meet_conference_data() -> dict:
    return {
        "createRequest": {
            "requestId": str(uuid.uuid4()),
            "conferenceSolutionKey": {"type": "hangoutsMeet"},
        }
    }


def _extract_meet_link(event: dict) -> str | None:
    """Return the Google Meet / conference URL from a Calendar event payload."""
    hangout = event.get("hangoutLink")
    if isinstance(hangout, str) and hangout.strip():
        return hangout.strip()
    conf = event.get("conferenceData")
    if isinstance(conf, dict):
        entry_points = conf.get("entryPoints") or []
        if isinstance(entry_points, list):
            for ep in entry_points:
                if (
                    isinstance(ep, dict)
                    and ep.get("entryPointType") == "video"
                    and isinstance(ep.get("uri"), str)
                    and ep["uri"].strip()
                ):
                    return ep["uri"].strip()
            for ep in entry_points:
                if (
                    isinstance(ep, dict)
                    and isinstance(ep.get("uri"), str)
                    and ep["uri"].strip()
                ):
                    return ep["uri"].strip()
    return None


def _event_has_conference(event: dict) -> bool:
    if _extract_meet_link(event):
        return True
    conf = event.get("conferenceData")
    if isinstance(conf, dict):
        if conf.get("conferenceId"):
            return True
        create_req = conf.get("createRequest")
        if isinstance(create_req, dict) and create_req.get("requestId"):
            return True
    return False


# ---------------------------------------------------------------------------
# Live event snapshot
# ---------------------------------------------------------------------------


def _find_self_attendee(event: dict) -> dict | None:
    """Return the signed-in user's attendee entry (``self: true``), or None."""
    for attendee in event.get("attendees") or []:
        if isinstance(attendee, dict) and attendee.get("self") is True:
            return attendee
    return None


def _snapshot_event(event: dict) -> dict:
    """Reduce a live event resource to the fields preview cards and checks use."""
    attendees: list[str] = []
    optional_attendees: list[str] = []
    for attendee in event.get("attendees") or []:
        if isinstance(attendee, dict) and attendee.get("email"):
            email = str(attendee["email"])
            attendees.append(email)
            if attendee.get("optional") is True:
                optional_attendees.append(email)

    start = event.get("start") if isinstance(event.get("start"), dict) else {}
    end = event.get("end") if isinstance(event.get("end"), dict) else {}

    organizer_obj = event.get("organizer") if isinstance(event.get("organizer"), dict) else {}
    organizer = organizer_obj.get("email") or organizer_obj.get("displayName") or ""

    self_entry = _find_self_attendee(event)
    self_attendee = None
    if self_entry is not None:
        self_attendee = {
            "email": str(self_entry.get("email") or ""),
            "response_status": str(self_entry.get("responseStatus") or ""),
            "comment": str(self_entry.get("comment") or ""),
        }

    return {
        "summary": str(event.get("summary") or ""),
        "start": _live_time(start),
        "end": _live_time(end),
        "time_zone": start.get("timeZone") or end.get("timeZone"),
        "attendees": attendees,
        "optional_attendees": optional_attendees,
        "location": str(event.get("location") or ""),
        "description": str(event.get("description") or ""),
        "transparency": str(event.get("transparency") or "opaque"),
        "has_conference": _event_has_conference(event),
        "meet_link": _extract_meet_link(event),
        "organizer": str(organizer),
        "self_attendee": self_attendee,
        "html_link": event.get("htmlLink"),
        "updated": event.get("updated"),
        "status": event.get("status"),
        # A master event carries `recurrence`; an expanded instance carries
        # `recurringEventId`. Editing/deleting/responding to the former
        # touches every occurrence.
        "recurring_series": bool(event.get("recurrence")),
        "recurring_instance": bool(event.get("recurringEventId")),
    }
