import textwrap
from pathlib import Path

import pytest

import google_args
from entries import Calendar
from google_shape import (CONTENT_ORIGIN, NEVER_PASSED, NOTIFY_ALL, NOTIFY_NONE, SENT, TYPE_FIELD, WITH_CREATE_EVENT,
                          WITH_UPDATE, access_role, annotate, annotate_event, calendars, change_with,
                          create_arguments, delete_arguments, entry, events_in, omitted_guests, respond_arguments,
                          update_arguments)
from helpers import CAL, EVENTS, ID, ID_ARG, IDS, KINDS, OP, SCHEMA, SECONDARY, STARTS, TITLES, WRITER, load


def test_calendars_give_the_primary_by_its_id_and_no_role():
    cals = calendars(load("list_calendars"), OP)
    assert [c.id for c in cals if c.primary] == [OP] and {c.role for c in cals} == {None}
    assert CAL.primary and not WRITER.primary and CAL.role == SECONDARY.role == "owner" and WRITER.role == "writer"

def test_access_role_is_list_events_access_role():
    assert access_role(load("list_events")) == "owner" and access_role(load("list_events_writer")) == "writer"
    assert access_role({**load("list_events"), "accessRole": "freeBusyReader"}) == "busy_only"
    assert access_role({**load("list_events"), "accessRole": "writerWithoutPrivateAccess"}) == access_role({}) == "reader"

@pytest.mark.parametrize("kind", KINDS)
def test_entry_reads_the_fixture(kind):
    calendar = SECONDARY if kind == "secondary" else CAL
    e = entry(EVENTS[kind], calendar, OP)
    assert (e.calendar_id, e.event_id, e.title, e.start) == (calendar.id, IDS[kind], TITLES[kind], STARTS[kind])

def test_series_and_occurrence():
    occurrence, series = entry(EVENTS["occurrence"], CAL, OP), entry(EVENTS["series"], CAL, OP)
    assert occurrence.series_id == IDS["series"] and not occurrence.is_series
    assert series.is_series and series.series_id is None
    assert entry(EVENTS["invitation_series"], CAL, OP).is_series
    timed = entry(EVENTS["timed"], CAL, OP)
    assert timed.series_id is None and not timed.is_series

def test_kinds():
    assert [entry(EVENTS[k], CAL, OP).kind for k in ("timed", "focus_time", "out_of_office", "working_location")] \
        == ["ordinary", "focus_time", "out_of_office", "working_location"]
    other = {**EVENTS["timed"], TYPE_FIELD: "somethingNew"}
    untyped = {k: v for k, v in EVENTS["timed"].items() if k != TYPE_FIELD}
    assert entry(other, CAL, OP).kind == "other" and entry(untyped, CAL, OP).kind == "ordinary"

def test_operator_is_not_a_guest():
    e = entry(EVENTS["organised_with_guests"], CAL, OP)
    assert e.guests == {"jo@example.org"} and e.organised_by_operator

def test_invitation_is_somebody_elses():
    e = entry(EVENTS["invitation"], CAL, OP)
    assert e.organiser == "jo@example.org" and not e.organised_by_operator

def test_no_organiser_is_the_operators():
    e = entry(EVENTS["no_organiser"], CAL, OP)
    assert e.organiser is None and e.organised_by_operator

def test_secondary_calendar_entry_is_the_operators():
    e = entry(EVENTS["secondary"], SECONDARY, OP)
    assert e.organised_by_operator and SECONDARY.id.lower() not in e.guests and OP not in e.guests

def test_an_entry_another_person_made_on_a_managed_calendar_is_theirs():
    by_jo = {**EVENTS["secondary"], "creator": {"email": "jo@example.org"}}
    e = entry(by_jo, SECONDARY, OP)
    assert e.organiser == "jo@example.org" and not e.organised_by_operator
    nobody = {k: v for k, v in EVENTS["secondary"].items() if k != "creator"}
    assert not entry(nobody, SECONDARY, OP).organised_by_operator
    assert entry(nobody, SECONDARY, OP).organiser == SECONDARY.id.lower()
    on_mine = {**EVENTS["timed"], "creator": {"email": "jo@example.org"}}
    assert entry(on_mine, CAL, OP).organiser == "jo@example.org" and not entry(on_mine, CAL, OP).organised_by_operator
    no_creator = {k: v for k, v in EVENTS["timed"].items() if k != "creator"}
    assert not entry(no_creator, CAL, OP).organised_by_operator
    team = Calendar(id="Cal-1@Group.Example.org", name="Team", primary=False, role="owner")
    on_team = {**by_jo, "organizer": {"email": "cal-1@group.example.org", "self": True}}
    assert entry(on_team, team, OP).organiser == "jo@example.org"
    assert change_with(e, SECONDARY) is None and change_with(entry(on_team, team, OP), team) is None
    jos_own = Calendar(id="jo@example.org", name="Jo", primary=False, role="owner")
    mine_there = {**EVENTS["timed"], "organizer": {"email": "jo@example.org"}, "creator": {"email": OP}}
    theirs = {**EVENTS["timed"], "organizer": {"email": "jo@example.org"}, "creator": {"email": "jo@example.org"}}
    assert entry(mine_there, jos_own, OP).organised_by_operator and not entry(theirs, jos_own, OP).organised_by_operator
    jos_copy = entry(EVENTS["organised_with_guests"], jos_own, OP)
    assert jos_copy.organised_by_operator and jos_copy.guests == {"jo@example.org"}
    assert change_with(jos_copy, jos_own) == "change_meeting"

def test_operator_invited_is_the_operator_among_the_attendees():
    assert entry(EVENTS["invitation"], CAL, OP).operator_invited
    assert not entry(EVENTS["from_mail"], CAL, OP).operator_invited          # its one attendee row is the operator, marked organizer
    assert not entry(EVENTS["timed"], CAL, OP).operator_invited and not entry(EVENTS["secondary"], SECONDARY, OP).operator_invited
    assert not entry(EVENTS["organised_with_guests"], CAL, OP).operator_invited
    jos_meeting = entry({**EVENTS["organised_with_guests"], "creator": {"email": "jo@example.org"}}, CAL, OP)
    assert not jos_meeting.organised_by_operator and not jos_meeting.operator_invited and change_with(jos_meeting, CAL) is None

def test_entry_from_sparse_event():
    e = entry({ID: "x"}, CAL, OP)
    assert (e.title, e.start, e.guests, e.organiser, e.series_id, e.is_series, e.kind) \
        == ("", "", frozenset(), None, None, False, "ordinary") and e.organised_by_operator

@pytest.mark.parametrize("kind,calendar,expected", [
    ("timed", "WRITER", None), ("invitation", "WRITER", None), ("invitation", "CAL", "respond_to_event"),
    ("focus_time", "CAL", "change_meeting"), ("out_of_office", "CAL", "change_meeting"),
    ("organised_with_guests", "CAL", "change_meeting"), ("series", "CAL", "change_meeting"),
    ("occurrence", "CAL", "update_event"), ("timed", "CAL", "update_event")])
def test_change_with(kind, calendar, expected):
    calendar = {"CAL": CAL, "WRITER": WRITER}[calendar]
    assert change_with(entry(EVENTS[kind], calendar, OP), calendar) == expected

def test_annotate_event_adds_change_with_to_a_copy():
    out = annotate_event(EVENTS["timed"], CAL, OP)
    assert out["change_with"] == "update_event" and "change_with" not in EVENTS["timed"]
    assert {k: v for k, v in out.items() if k != "change_with"} == EVENTS["timed"]

def test_annotate_event_names_whom_an_answer_goes_to():
    out = annotate_event(EVENTS["invitation"], CAL, OP)
    assert out["change_with"] == "respond_to_event" and out["answer_to"] == "jo@example.org"
    assert "answer_to" not in annotate_event(EVENTS["timed"], CAL, OP)

def test_annotate_a_read_result():
    raw = load("list_events"); r = annotate(raw, CAL, OP)
    assert r["access"] == "yours or you manage it" and r["content_origin"] == CONTENT_ORIGIN
    assert events_in(r) and all("change_with" in ev and "access" not in ev for ev in events_in(r))
    assert raw == load("list_events")
    assert all(annotate(empty, WRITER, OP)["access"] == "can edit, not yours" for empty in ({}, {"text": "No events found."}))

def test_events_in():
    assert events_in(load("list_events")) and events_in(load("get_event_timed"))[0][ID] == IDS["timed"]
    assert all(len(events_in(load(n))) == 1 for n in ("create_event", "update_event", "respond_to_event"))
    assert events_in({}) == [] and events_in({"text": "Created"}) == []

def test_omitted_guests():
    assert omitted_guests(load("suggest_time_omitted")) == ["jo@example.org"] and omitted_guests(load("list_events")) == []

S, E = "2026-12-10T14:00:00+01:00", "2026-12-10T15:00:00+01:00"

def test_create_arguments():
    assert create_arguments(calendar_id="c", title="T", start=S, end=E, description="D", location="L",
                            guests=["jo@example.org"], repeat=["RRULE:FREQ=WEEKLY;COUNT=6"],
                            extra={"timeZone": "America/New_York"}, notify=NOTIFY_ALL) == {
        "calendarId": "c", "summary": "T", "startTime": S, "endTime": E, "description": "D", "location": "L",
        "attendees": [{"email": "jo@example.org"}], "recurrenceData": ["RRULE:FREQ=WEEKLY;COUNT=6"],
        "timeZone": "America/New_York", "notificationLevel": "ALL"}
    assert create_arguments(calendar_id="c", title="T", start=S, end=E, extra={}, notify=None) == {
        "calendarId": "c", "summary": "T", "startTime": S, "endTime": E}

def test_update_arguments():
    assert update_arguments(calendar_id="c", event_id="e",
                            changes={"title": "T", "start": S, "end": E, "description": "", "location": "L"},
                            add_guests=["kim@example.net"], drop_guests=["jo@example.org"],
                            extra={"colorId": "5"}, notify=NOTIFY_NONE) == {
        "calendarId": "c", "eventId": "e", "summary": "T", "startTime": S, "endTime": E, "description": "",
        "location": "L", "addedAttendees": [{"email": "kim@example.net"}],
        "removedAttendeeEmails": ["jo@example.org"], "colorId": "5", "notificationLevel": "NONE"}
    assert update_arguments(calendar_id="c", event_id="e", changes={"title": ""}, extra={}, notify=None) == {
        "calendarId": "c", "eventId": "e", "summary": ""}

def test_delete_arguments():
    assert delete_arguments(calendar_id="c", event_id="e", notify=NOTIFY_NONE) == {
        "calendarId": "c", "eventId": "e", "notificationLevel": "NONE"}
    assert delete_arguments(calendar_id="c", event_id="e", notify=None) == {"calendarId": "c", "eventId": "e"}

def test_respond_arguments():
    assert respond_arguments(calendar_id="c", event_id="e", response="maybe", note="N", notify=NOTIFY_NONE) == {
        "calendarId": "c", "eventId": "e", "responseStatus": "tentative", "responseComment": "N",
        "notificationLevel": "NONE"}
    assert respond_arguments(calendar_id="c", event_id="e", response="decline", notify=None) == {
        "calendarId": "c", "eventId": "e", "responseStatus": "declined"}

def test_every_google_name_we_send_is_in_the_recorded_schema():
    assert set(SENT) == {"create_event", "update_event", "delete_event", "respond_to_event"}
    for tool, names in SENT.items():
        assert names <= set(SCHEMA[tool]["properties"]), (tool, names - set(SCHEMA[tool]["properties"]))
    assert ID_ARG in SENT["delete_event"]

def test_with_options_never_carry_the_plugins_own_arguments():
    assert not (set(WITH_CREATE_EVENT) | set(WITH_UPDATE)) & NEVER_PASSED

def test_every_google_tool_has_descriptions(monkeypatch):
    """google_args.py is what its docstring's code makes of the recorded tools/list."""
    monkeypatch.chdir(Path(__file__).parents[1])
    code = textwrap.dedent(google_args.__doc__.split(":\n\n", 1)[1])
    made = {}
    exec(code, made)
    assert set(google_args.ARGUMENTS) == set(SCHEMA) and google_args.ARGUMENTS == made["arguments"]

def test_option_shapes_and_values_are_googles():
    args = google_args.ARGUMENTS
    for tool, name, shown in [
            ("suggest_time", "preferences", ('"startHour": string', '"endHour": string', '"HH:mm"', '"excludeWeekends"',
                                            '"pageSize"')),
            ("create_event", "workingLocationProperties", ('"type": "WORKING_LOCATION_TYPE_UNSPECIFIED" | "HOME_OFFICE" | '
                                                          '"CUSTOM_LOCATION" | "OFFICE_LOCATION"', '"customLocationLabel"',
                                                          '"officeLocation": {"buildingId"')),
            ("create_event", "availability", ('"AVAILABILITY_BUSY"', '"AVAILABILITY_FREE"')),
            ("update_event", "guestPermissions", ('"guestsCanModify": boolean',)),
            ("update_event", "overrideReminders", ('a list of {"method": string',)),
            ("update_event", "addedAttachments", ('a list of {"fileUrl": string',)),
            ("list_events", "eventType", ('"WORKING_LOCATION"', '"BIRTHDAY"'))]:
        assert all(text in args[tool][name] for text in shown), (tool, name)
    assert '"timeZone"' not in args["create_event"]["workingLocationProperties"]      # output only
