"""Entries and calendars as the plugin sees them, and the comparisons its rules use.

Nothing here knows Google's field names; `google_shape` turns Google's answers
into these.
"""

from dataclasses import dataclass
from datetime import date, datetime
from email.utils import parseaddr


@dataclass(frozen=True)
class Calendar:
    id: str
    name: str
    primary: bool             # its ID is the signed-in address (list_calendars has no flag, C1)
    role: str | None          # "owner" | "writer" | "reader" | "busy_only"; None as calendars() gives it (C1)


@dataclass(frozen=True)
class Entry:
    calendar_id: str          # the resolved calendar's real ID, never "" or "primary"
    event_id: str
    series_id: str | None     # on an occurrence: the ID of its series
    is_series: bool           # True on the series entry itself
    title: str                # "" when untitled
    start: str                # as Google gives it: a date for an all-day entry, else a date-time
    guests: frozenset[str]    # address() of every attendee, the operator left out
    organiser: str | None     # address(); None when Google names none
    organised_by_operator: bool   # organiser is None, or is the operator; where Google names the calendar
                                  # itself as organiser (C12), the creator is the organiser
    operator_invited: bool    # the operator is among the attendees, on a row not marked organizer
    kind: str                 # "ordinary" | "out_of_office" | "focus_time" | "working_location" | "other"


def address(text: str) -> str:
    """The address in `text`, stripped and lower-cased: "Jo <Jo@Example.org>" -> "jo@example.org"."""
    found = parseaddr(text)[1].strip().lower()
    if "@" not in found:
        raise ValueError(f"Not an email address: {text}.")
    return found


def _instant(text: str):
    text = text.strip()
    if len(text) == 10:
        return date.fromisoformat(text)          # before datetime: fromisoformat reads a date as midnight
    return datetime.fromisoformat(text)


def same_time(a: str, b: str) -> bool:
    """Equal instants however spelled; a date equals only that date; other text only itself."""
    try:
        x, y = _instant(a), _instant(b)
    except ValueError:
        return a.strip() == b.strip()
    return type(x) is type(y) and x == y


def same_title(a: str, b: str) -> bool:
    return a.strip() == b.strip()


def own_addresses(operator: str, calendar: Calendar) -> frozenset[str]:
    """The operator's own addresses, lower-cased. A calendar's ID is never counted:
    it can be another person's address on a calendar the operator manages."""
    return frozenset({operator.lower()})
