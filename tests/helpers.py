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

import dataclasses
import functools
import json
import os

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
