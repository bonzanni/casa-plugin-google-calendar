"""create_event, update_event and delete_event: the operator's own entries, without a tap."""
import dataclasses
import json

import pytest

import server
from google_shape import (NEVER_PASSED, NOTIFY_NONE, WITH_CREATE, create_arguments, delete_arguments, entry,
                          update_arguments)
from helpers import CAL, EVENTS, IDS, LATER, OP, TITLES, WRITER, run, served_properties
from rules import Refusal

NOTHING = "Nothing to change: give a change_ value or a with_ option."
OK_CALL = {"create_event": dict(title="Dentist", start="2026-12-10T09:00:00", end="2026-12-10T10:00:00"),
           "update_event": dict(eventId=IDS["timed"], change_title="Dentist"),
           "delete_event": dict(eventId=IDS["timed"])}


# Test policy item 3: a write without a tap always sends NONE.
@pytest.mark.parametrize("tool", ["create_event", "update_event", "delete_event"])
def test_untapped_writes_send_no_mail(fake, tool):
    run(getattr(server, tool), **OK_CALL[tool])
    assert [(c.tool, c.arguments.get("notificationLevel")) for c in fake.writes] == [(tool, NOTIFY_NONE)]


# Test policy item 2, create side.
def test_create_takes_and_sends_no_guests(fake):
    assert served_properties("create_event") == {"title", "start", "end", "calendarId", "description", "location", "repeat",
        *(f"with_{n}" for n in WITH_CREATE), "with_eventType", "with_workingLocationProperties"}
    assert not ({n for g in NEVER_PASSED for n in (g, f"with_{g}")} | {"guests"}) & served_properties("create_event")
    run(server.create_event, **OK_CALL["create_event"])
    assert not (NEVER_PASSED - {"notificationLevel"}) & set(fake.writes[0].arguments)


def test_create_sends_what_it_was_given(fake):
    run(server.create_event, title="Desk day", start="2026-12-10T09:00:00", end="2026-12-10T17:00:00",
        description="Notes", location="Office", repeat=["RRULE:FREQ=WEEKLY;COUNT=2"], with_colorId="5",
        with_eventType="WORKING_LOCATION", with_workingLocationProperties={"type": "HOME_OFFICE"})
    assert fake.writes[0].arguments == create_arguments(
        calendar_id=CAL.id, title="Desk day", start="2026-12-10T09:00:00", end="2026-12-10T17:00:00",
        description="Notes", location="Office", repeat=["RRULE:FREQ=WEEKLY;COUNT=2"],
        extra={"colorId": "5", "eventType": "WORKING_LOCATION", "workingLocationProperties": {"type": "HOME_OFFICE"}},
        notify=NOTIFY_NONE)


def test_create_on_the_primary_sends_only_what_it_was_given(fake):
    out = json.loads(run(server.create_event, **OK_CALL["create_event"]))
    assert fake.writes[0].arguments == create_arguments(calendar_id=CAL.id, **OK_CALL["create_event"], extra={}, notify=NOTIFY_NONE)
    assert out["status"] == "done" and out["told"] == "nobody" and out["content_origin"] == server.CONTENT_ORIGIN
    assert "before" not in out and "whole_series" not in out and out["after"]["change_with"] == "update_event"


def test_create_on_a_calendar_not_owned_is_refused(fake):
    with pytest.raises(Refusal) as e: run(server.create_event, **OK_CALL["create_event"], calendarId=WRITER.id)
    assert str(e.value).startswith(f"That calendar is not yours ({WRITER.name})") and fake.writes == []


def test_update_sends_only_the_changes_given(fake):
    run(server.update_event, eventId=IDS["timed"], change_title="", change_start=LATER, with_visibility="private")
    assert fake.writes[0].arguments == update_arguments(calendar_id=CAL.id, event_id=IDS["timed"],
        changes={"title": "", "start": LATER}, extra={"visibility": "private"}, notify=NOTIFY_NONE)


def test_update_returns_the_entry_before_and_after(fake):
    out = json.loads(run(server.update_event, **OK_CALL["update_event"]))
    assert out["status"] == "done" and out["told"] == "nobody" and "whole_series" not in out
    assert out["before"]["change_with"] == out["after"]["change_with"] == "update_event"
    assert entry(out["before"], CAL, OP).title == TITLES["timed"] and entry(out["after"], CAL, OP).title == "Dentist"


@pytest.mark.parametrize("given", [{}, {"change_title": None, "change_start": "", "with_colorId": None}])
def test_nothing_to_change_is_refused_before_anything(fake, given):
    with pytest.raises(Refusal) as e: run(server.update_event, eventId=IDS["timed"], **given)
    assert str(e.value) == NOTHING and fake.calls == []


@pytest.mark.parametrize("tool", ["update_event", "delete_event"])
def test_update_or_delete_on_a_calendar_not_owned_is_refused(fake, tool):
    with pytest.raises(Refusal) as e: run(getattr(server, tool), **OK_CALL[tool], calendarId=WRITER.id)
    assert str(e.value).startswith("That calendar is not yours") and fake.writes == []


@pytest.mark.parametrize("tool", ["update_event", "delete_event"])
def test_somebody_elses_entry_is_refused_toward_respond(fake, tool):   # row 7 comes before row 8: the invitation has guests
    organiser = entry(EVENTS["invitation"], CAL, OP).organiser
    with pytest.raises(Refusal) as e: run(getattr(server, tool), **{**OK_CALL[tool], "eventId": IDS["invitation"]})
    assert str(e.value).startswith(f"Somebody else organises this entry ({organiser});") and fake.writes == []


# Test policy item 2, both sides: the meeting is stopped; the same entry without its guests goes through.
@pytest.mark.parametrize("kind", ["organised_with_guests", "out_of_office", "focus_time"])   # a meeting, and a block with one guest
@pytest.mark.parametrize("tool,instead", [("update_event", "change_meeting"), ("delete_event", "cancel_meeting")])
def test_entry_with_guests_is_refused_toward_the_meeting_tool(fake, monkeypatch, tool, instead, kind):
    read = server._read
    async def one_guest(calendar_id, event_id):
        now, calendar, event = await read(calendar_id, event_id)
        return dataclasses.replace(now, guests=now.guests or frozenset({"jo@example.org"})), calendar, event
    monkeypatch.setattr(server, "_read", one_guest)
    with pytest.raises(Refusal) as e: run(getattr(server, tool), **{**OK_CALL[tool], "eventId": IDS[kind]})
    assert str(e.value).startswith("This entry has guests (") and str(e.value).endswith(f"); use {instead}, which asks the user first.")
    assert fake.writes == []


@pytest.mark.parametrize("tool", ["update_event", "delete_event"])
def test_the_same_entry_without_guests_goes_through(fake, monkeypatch, tool):
    read = server._read
    async def guestless(calendar_id, event_id):
        now, calendar, event = await read(calendar_id, event_id)
        return dataclasses.replace(now, guests=frozenset()), calendar, event
    monkeypatch.setattr(server, "_read", guestless)
    out = json.loads(run(getattr(server, tool), **{**OK_CALL[tool], "eventId": IDS["organised_with_guests"]}))
    assert out["status"] == "done" and [(c.tool, c.confirm) for c in fake.writes] == [(tool, "once")]


# D6: a whole series goes through the tapped series actions, which name the dates changed separately and their guests.
@pytest.mark.parametrize("tool,how", [("update_event", f'use change_meeting with the action "{server.A_CHANGE_SERIES}"'),
                                      ("delete_event", f'use cancel_meeting with the action "{server.A_CANCEL_SERIES}"')])
def test_a_series_id_is_refused_toward_the_tapped_series_action(fake, tool, how):   # Review Focus 4
    with pytest.raises(Refusal) as e: run(getattr(server, tool), **{**OK_CALL[tool], "eventId": IDS["series"]})
    assert str(e.value) == f"That ID is the whole series. Give one occurrence's ID to act on that date only, or {how} for every date."
    assert fake.writes == []


# Test policy item 4, both sides: a block is not moved without a tap; changed without moving, it goes through.
@pytest.mark.parametrize("kind", ["focus_time", "out_of_office"])
@pytest.mark.parametrize("move", [{"change_start": LATER}, {"change_end": LATER},
                                  {"with_timeZone": "America/New_York"}, {"with_allDay": True}])
def test_moving_a_block_is_refused_toward_change_meeting(fake, kind, move):
    with pytest.raises(Refusal) as e: run(server.update_event, eventId=IDS[kind], **move)
    assert str(e.value).startswith("Moving an Out of office or Focus time entry") and fake.writes == []


def test_a_block_changed_without_moving_goes_through(fake):
    out = json.loads(run(server.update_event, eventId=IDS["focus_time"], change_title="Writing", with_allDay=False))
    assert out["status"] == "done" and fake.writes[0].arguments["allDay"] is False


def test_a_block_is_removed_without_a_tap(fake):
    out = json.loads(run(server.delete_event, eventId=IDS["out_of_office"]))
    assert out["status"] == "done" and [(c.tool, c.confirm) for c in fake.writes] == [("delete_event", "once")]


def test_delete_sends_the_entry_and_returns_it_as_read(fake):
    out = json.loads(run(server.delete_event, **OK_CALL["delete_event"]))
    assert fake.writes[0].arguments == delete_arguments(calendar_id=CAL.id, event_id=IDS["timed"], notify=NOTIFY_NONE)
    assert out["told"] == "nobody" and "after" not in out and entry(out["before"], CAL, OP).title == TITLES["timed"]
