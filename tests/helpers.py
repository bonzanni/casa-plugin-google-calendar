"""Shared test helpers, fixtures and constants.

`tests/fixtures/` holds Google's answers recorded in Task 1's live checks
(sanitised: the operator is operator@example.com, the second mailbox
jo@example.org), copied unchanged, plus three made here, each a copy of one
recorded file with exactly the change named:

- `get_event_no_organiser.json`: copied from `get_event_invitation.json`;
  organiser field removed and the event ID changed to `noorg1`.
- `list_calendars_more.json`: copied from `list_calendars.json`; one calendar
  appended: ID `shared@example.org`, `summary` `Shared`, `timeZone` as the
  others (a listed calendar carries no role, C1).
- `list_events_writer.json`: copied from `list_events.json`; top-level
  `accessRole` set to `writer` (no calendar with that role was there to read
  live, C1).

`ID`, `ID_ARG`, `TITLES`, `STARTS` and `LATER` are literals read off the
fixture files, so no test learns them through `google_shape`.
"""

import collections
import copy
import dataclasses
import datetime
import functools
import json
import os
import re
from unittest.mock import MagicMock

import anyio

from google_shape import access_role, calendars, events_in

_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def run(fn, /, **kwargs):
    return anyio.run(functools.partial(fn, **kwargs))


def load(name: str) -> dict:
    with open(os.path.join(_FIXTURES, f"{name}.json"), encoding="utf-8") as f:
        return json.load(f)


SCHEMA = {tool["name"]: {"properties": {}, **tool["inputSchema"]} for tool in load("tools_list")["tools"]}

OP = "operator@example.com"
CALS = {c.id: c for c in calendars(load("list_calendars_more"), OP)}
CAL = dataclasses.replace(CALS[OP], role=access_role(load("list_events")))
WRITER = dataclasses.replace(CALS["shared@example.org"], role=access_role(load("list_events_writer")))
SECONDARY = dataclasses.replace(
    CALS["c_26e445eb9fb3f9db4518b8d6334df53866f13121022872211aff6f265060bee2@example.net"],
    role=access_role(load("list_events")))

ID = "id"
ID_ARG = "eventId"

KINDS = ["timed", "all_day", "untitled", "occurrence", "series", "organised_with_guests", "invitation",
         "invitation_series", "no_organiser", "from_mail", "focus_time", "out_of_office", "working_location",
         "secondary"]
EVENTS = {kind: events_in(load(f"get_event_{kind}"))[0] for kind in KINDS}
IDS = {kind: EVENTS[kind][ID] for kind in KINDS}
TITLES = {
    "timed": "Probe C13",
    "all_day": "Zebrafish",
    "untitled": "",
    "occurrence": "Probe C4",
    "series": "Probe C4",
    "organised_with_guests": "Probe C2",
    "invitation": "Probe A",
    "invitation_series": "Probe B",
    "no_organiser": "Probe A",
    "from_mail": "Flight to Example City (XX 1234)",
    "focus_time": "Focus time",
    "out_of_office": "Out of office",
    "working_location": "Probe C15 home",
    "secondary": "Probe C12",
}
STARTS = {
    "timed": "2027-01-11T10:00:00+01:00",
    "all_day": "2026-11-03",
    "untitled": "2026-11-03T16:00:00+01:00",
    "occurrence": "2027-01-19T10:00:00+01:00",
    "series": "2027-01-12T10:00:00+01:00",
    "organised_with_guests": "2027-01-14T10:00:00+01:00",
    "invitation": "2026-12-25T11:00:00+01:00",
    "invitation_series": "2026-12-25T14:00:00+01:00",
    "no_organiser": "2026-12-25T11:00:00+01:00",
    "from_mail": "2026-03-14T19:37:00+01:00",
    "focus_time": "2026-11-03T10:00:00+01:00",
    "out_of_office": "2026-11-03T13:00:00+01:00",
    "working_location": "2027-01-02T09:00:00+01:00",
    "secondary": "2027-01-13T10:00:00+01:00",
}
START = STARTS["timed"]
LATER = "2027-01-11T11:00:00+01:00"


# ── The server's tests ─────────────────────────────────────────────────────

GOOGLE_URL = "https://accounts.google.com/o?state=s"
_REF_RE = re.compile(r"^casa-cap-[0-9a-f]{32}$")
REDIRECT_URI = "https://casa.example.com/callback/plg-google-calendar--oauth"

Call = collections.namedtuple("Call", "tool arguments confirm")


class _Broker:
    """Casa's deposit route as `server._deposit_link` reaches it: records
    every deposit, answers with a reference of Casa's shape, or refuses with
    `refuse`'s code exactly as `casa_broker.deposit_link` raises it."""

    def __init__(self):
        self.deposits = []
        self.refuse = None

    def __call__(self, slot, url, *, label, caption):
        import casa_broker
        if self.refuse is not None:
            raise casa_broker.DepositFailed(self.refuse)
        self.deposits.append((slot, url, label, caption))
        return "casa-cap-%032x" % len(self.deposits)


def _assert_handed_over(result):
    """The link went to Casa intact; the result carries Casa's reference in
    `auth_url` and not one byte of the URL."""
    import server
    broker = server._deposit_link
    assert broker.deposits and broker.deposits[-1][:2] == ("auth_url", GOOGLE_URL)
    assert _REF_RE.fullmatch(result["auth_url"])
    assert "accounts.google.com" not in json.dumps(result)


class _Refresh:
    """Stands in for the token endpoint: counts calls and raises the queued
    failures first."""

    def __init__(self, *failures):
        self.calls = 0
        self.failures = list(failures)

    def __call__(self, refresh_token, scopes=()):
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        return MagicMock(name="live-credentials")


def served_schema(tool: str) -> dict:
    """The input schema `tool` is served with."""
    import server
    return {t.name: t for t in run(server.mcp.list_tools)}[tool].input_schema


def served_properties(tool: str) -> set[str]:
    return set(served_schema(tool)["properties"])


def validated(tool: str, **arguments) -> dict:
    """The SDK's own check of a call's arguments: what the tool would be
    called with, or ValidationError."""
    import server
    return next(t for t in server.mcp._tool_manager.list_tools()
                if t.name == tool).fn_metadata.validate_arguments(arguments)


_TOMORROW = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
READ_CALLS = {
    "list_calendars": {},
    "list_events": {},
    "search_events": {"query": "Dentist"},
    "get_event": {"eventId": IDS["timed"]},
    "suggest_time": {"attendeeEmails": ["jo@example.org"],
                     "startTime": f"{_TOMORROW}T09:00:00", "endTime": f"{_TOMORROW}T17:00:00"},
}


def _attendee(event: dict, address: str) -> dict | None:
    return next((a for a in event.get("attendees", []) if a.get("email", "").lower() == address.lower()), None)


def response_of(event: dict, address: str) -> str | None:
    """That attendee's answer in an event object (`responseStatus`, as respond_to_event.json spells it)."""
    row = _attendee(event, address)
    return None if row is None else row.get("responseStatus")


def note_of(event: dict, address: str) -> str | None:
    """That attendee's note in an event object (`comment`, as respond_to_event.json spells it)."""
    row = _attendee(event, address)
    return None if row is None else row.get("comment")


def _when(value: str) -> dict:
    return {"date": value} if len(value.strip()) == 10 else {"dateTime": value}


# Arguments a write passes through to the event object under the same name.
_EVENT_FIELDS = ("eventType", "visibility", "colorId", "guestPermissions", "workingLocationProperties")


class FakeGoogle:
    """Google's Calendar MCP server as `server._google` reaches it. Answers
    with the recorded fixtures; an entry it made or changed is what get_event
    answers for that ID afterwards. It never asks for a confirmation."""

    WRITING = ("create_event", "update_event", "delete_event", "respond_to_event")

    def __init__(self):
        self.calls = []
        self.answers = []
        self._held = {IDS[kind]: load(f"get_event_{kind}") for kind in KINDS}
        self._failures = []
        self._made = 0

    @property
    def writes(self):
        return [c for c in self.calls if c.tool in self.WRITING]

    def fail_next(self, exc: BaseException, *, tool: str | None = None) -> None:
        self._failures.append((tool, exc))

    async def call(self, tool: str, arguments: dict, *, confirm: str = "none") -> dict:
        self.calls.append(Call(tool, copy.deepcopy(arguments), confirm))
        for i, (only, exc) in enumerate(self._failures):
            if only is None or only == tool:
                del self._failures[i]
                raise exc
        answer = getattr(self, f"_{tool}")(arguments)
        self.answers.append(answer)
        return copy.deepcopy(answer)

    def _list_calendars(self, arguments):
        return load("list_calendars_more")

    def _list_events(self, arguments):
        return load("list_events_writer") if arguments.get("calendarId") == WRITER.id else load("list_events")

    def _search_events(self, arguments):
        return load("search_events")

    def _suggest_time(self, arguments):
        return load("suggest_time_omitted")

    def _get_event(self, arguments):
        from google_mcp import GoogleToolError
        held = self._held.get(arguments["eventId"])
        if held is None:
            raise GoogleToolError(f"Event not found: {arguments['eventId']}")
        return copy.deepcopy(held)

    def _hold(self, event: dict) -> dict:
        self._held[event["id"]] = copy.deepcopy(event)
        return event

    def _create_event(self, arguments):
        self._made += 1
        event = {k: v for k, v in load("create_event").items() if k not in ("description", "location")}
        event.update(id=f"made{self._made}", summary=arguments.get("summary", ""),
                     start=_when(arguments["startTime"]), end=_when(arguments["endTime"]))
        for name in ("description", "location"):
            if arguments.get(name):
                event[name] = arguments[name]
        if arguments.get("attendees"):
            event["attendees"] = [{"email": a["email"], "responseStatus": "needsAction"}
                                  for a in arguments["attendees"]]
        if arguments.get("recurrenceData"):
            event["recurrence"] = list(arguments["recurrenceData"])
        event.update({k: arguments[k] for k in _EVENT_FIELDS if k in arguments})
        return self._hold(event)

    def _update_event(self, arguments):
        held = self._held.get(arguments["eventId"])
        event = copy.deepcopy(held) if held is not None else dict(load("update_event"), id=arguments["eventId"])
        for name in ("summary", "description", "location"):
            if name in arguments:
                if arguments[name]:
                    event[name] = arguments[name]
                else:
                    event.pop(name, None)
        if arguments.get("startTime"):
            event["start"] = _when(arguments["startTime"])
        if arguments.get("endTime"):
            event["end"] = _when(arguments["endTime"])
        removed = {a.lower() for a in arguments.get("removedAttendeeEmails", [])}
        attendees = [a for a in event.get("attendees", []) if a.get("email", "").lower() not in removed]
        attendees += [{"email": a["email"], "responseStatus": "needsAction"}
                      for a in arguments.get("addedAttendees", [])]
        if attendees or "attendees" in event:
            event["attendees"] = attendees
        event.update({k: arguments[k] for k in _EVENT_FIELDS if k in arguments})
        return self._hold(event)

    def _delete_event(self, arguments):
        return load("delete_event")

    def _respond_to_event(self, arguments):
        event = self._get_event(arguments)
        row = _attendee(event, OP)
        if row is None:
            row = {"email": OP, "self": True}
            event.setdefault("attendees", []).append(row)
        row["responseStatus"] = arguments["responseStatus"]
        if "responseComment" in arguments:
            row["comment"] = arguments["responseComment"]
        return self._hold(event)
