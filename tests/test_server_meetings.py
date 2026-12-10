"""The five tools with a tap: send_invitation, change_meeting, cancel_meeting, respond_to_event, block_time."""
import json
from datetime import datetime, timezone

import pytest

import server
from entries import address
from google_shape import (BLOCK_TYPES, NOTIFY_ALL, NOTIFY_NONE, annotate_event, create_arguments, delete_arguments,
                          entry, respond_arguments, update_arguments)
from helpers import (CAL, EVENTS, ID, ID_ARG, IDS, LATER, OP, START, STARTS, TITLES, WRITER, note_of, response_of,
                     run)

BLOCK_TOLD = "nobody by mail; Google may decline meetings in this time"
NOT_YOURS = f"That calendar is not yours ({WRITER.name}); I only write on calendars you own or manage. This is yours to change in Google Calendar."

def as_read(kind):        # what Ellen copies from get_event for a meeting tool
    return {"eventId": IDS[kind], "current_title": TITLES[kind], "current_start": STARTS[kind],
            "current_guests": sorted(entry(EVENTS[kind], CAL, OP).guests)}
def answer_as_read(kind):
    return {"eventId": IDS[kind], "current_title": TITLES[kind], "current_start": STARTS[kind],
            "current_organiser": entry(EVENTS[kind], CAL, OP).organiser}
def everyday(tool):       # one successful call of each writing tool
    return {"send_invitation": dict(action=server.A_SEND, title="Budget review", start=START, end=LATER, guests=["jo@example.org"]),
            "change_meeting": dict(action=server.A_CHANGE, **as_read("organised_with_guests"), change_start=LATER),
            "cancel_meeting": dict(action=server.A_CANCEL, **as_read("organised_with_guests")),
            "respond_to_event": dict(response="accept", **answer_as_read("invitation")),
            "block_time": dict(action=server.A_BLOCK, kind="Focus time", start=START, end=LATER)}[tool]
def call(tool, **kw): return json.loads(run(getattr(server, tool), **kw))
def refused(tool, **kw):
    with pytest.raises(ValueError) as info: run(getattr(server, tool), **kw)
    return str(info.value)
def the_write(fake):
    assert len(fake.writes) == 1; c = fake.writes[0]; return (c.tool, c.arguments, c.confirm)
ANSWERED = {"accept": "accepted", "decline": "declined", "maybe": "tentative"}     # as Google spells them, written out
def assert_answered(out, event_id, response, note):   # what came back in `after`, not what was sent
    assert out["after"][ID] == event_id and response_of(out["after"], OP) == ANSWERED[response]
    assert note_of(out["after"], OP) == note

@pytest.mark.parametrize("guests,quiet,notify,told", [
    (["Jo <Jo@Example.org>"], False, NOTIFY_ALL, "guests"), (["jo@example.org"], True, NOTIFY_NONE, "nobody by mail"),
    ([OP], False, NOTIFY_NONE, "nobody"), ([], False, NOTIFY_NONE, "nobody")])
def test_send_invitation_level_and_told(fake, guests, quiet, notify, told):
    out = call("send_invitation", action=server.A_SEND, title="Budget review", start=START, end=LATER, guests=guests, quiet=quiet)
    assert the_write(fake) == ("create_event", create_arguments(calendar_id=CAL.id, title="Budget review", start=START, end=LATER,
                               guests=[address(g) for g in guests], extra={}, notify=notify), "once")
    assert out["status"] == "done" and out["told"] == told and "after" in out and "before" not in out and "whole_series" not in out
def test_send_invitation_passes_what_it_is_given(fake):
    call("send_invitation", action=server.A_SEND, title="Budget review", start=START, end=LATER, guests=["jo@example.org"], description="Agenda",
         location="Room 4", repeat=["RRULE:FREQ=WEEKLY;COUNT=6"], with_addGoogleMeetUrl=True, with_visibility="private")
    assert the_write(fake)[1] == create_arguments(calendar_id=CAL.id, title="Budget review", start=START, end=LATER, description="Agenda",
        location="Room 4", guests=["jo@example.org"], repeat=["RRULE:FREQ=WEEKLY;COUNT=6"],
        extra={"addGoogleMeetUrl": True, "visibility": "private"}, notify=NOTIFY_ALL)
def test_send_invitation_guest_must_be_an_address(fake):
    assert refused("send_invitation", **{**everyday("send_invitation"), "guests": ["jo@example.org", "Jo"]}) == "Not an email address: Jo."
    assert fake.writes == []
@pytest.mark.parametrize("tool", ["send_invitation", "change_meeting", "cancel_meeting", "respond_to_event"])
def test_a_calendar_that_is_not_owned_is_refused(fake, tool):
    assert refused(tool, **everyday(tool), calendarId=WRITER.id) == NOT_YOURS and fake.writes == []

def test_change_meeting_with_nothing_to_change_is_refused_first(fake):
    assert refused("change_meeting", action=server.A_CHANGE, **as_read("organised_with_guests")) == \
        "Nothing to change: give a change_ value, a guest to add or drop, or a with_ option."
    assert fake.calls == []
@pytest.mark.parametrize("add,drop,quiet,notify,told", [
    (["Kim <Kim@Example.net>"], ["sam@example.org"], False, NOTIFY_ALL, "guests"), (None, None, True, NOTIFY_NONE, "nobody by mail")])
def test_change_meeting_level_and_told(fake, add, drop, quiet, notify, told):
    out = call("change_meeting", action=server.A_CHANGE, **as_read("organised_with_guests"), change_title="Budget and hiring review",
               change_start=LATER, add_guests=add, drop_guests=drop, quiet=quiet)
    assert the_write(fake) == ("update_event", update_arguments(calendar_id=CAL.id, event_id=IDS["organised_with_guests"],
        changes={"title": "Budget and hiring review", "start": LATER}, add_guests=[address(a) for a in add or []],
        drop_guests=[address(d) for d in drop or []], extra={}, notify=notify), "once")
    assert out["status"] == "done" and out["told"] == told and "before" in out and "after" in out and "whole_series" not in out
def test_adding_a_first_guest_to_an_own_entry_invites_them(fake):
    out = call("change_meeting", action=server.A_CHANGE, **as_read("timed"), add_guests=["jo@example.org"])
    assert the_write(fake) == ("update_event", update_arguments(calendar_id=CAL.id, event_id=IDS["timed"], changes={},
                               add_guests=["jo@example.org"], drop_guests=[], extra={}, notify=NOTIFY_ALL), "once")
    assert out["told"] == "guests"
def test_change_meeting_on_an_entry_without_guests_writes_and_tells_nobody(fake):
    out = call("change_meeting", action=server.A_CHANGE, **as_read("timed"), change_title="Dentist")
    assert the_write(fake)[1] == update_arguments(calendar_id=CAL.id, event_id=IDS["timed"], changes={"title": "Dentist"},
                                                  add_guests=[], drop_guests=[], extra={}, notify=NOTIFY_NONE)
    assert out["status"] == "done" and out["told"] == "nobody"
@pytest.mark.parametrize("kind", ["out_of_office", "focus_time"])
@pytest.mark.parametrize("change,told", [({"change_start": LATER}, BLOCK_TOLD), ({"change_end": LATER}, BLOCK_TOLD),
    ({"with_timeZone": "America/New_York"}, BLOCK_TOLD), ({"with_allDay": True}, BLOCK_TOLD),
    ({"change_start": LATER, "add_guests": ["Operator <Operator@Example.com>"]}, BLOCK_TOLD),   # the user adds only themselves
    ({"change_title": "Away"}, "nobody"), ({"with_allDay": False}, "nobody")])
def test_change_meeting_moving_a_block_says_google_may_decline(fake, kind, change, told):
    out = call("change_meeting", action=server.A_CHANGE, **as_read(kind), **change)
    changes = {k.removeprefix("change_"): v for k, v in change.items() if k.startswith("change_")}
    extra = {k.removeprefix("with_"): v for k, v in change.items() if k.startswith("with_")}
    assert the_write(fake) == ("update_event", update_arguments(calendar_id=CAL.id, event_id=IDS[kind], changes=changes,
                               add_guests=[address(a) for a in change.get("add_guests", [])], drop_guests=[], extra=extra,
                               notify=NOTIFY_NONE), "once")
    assert out["told"] == told
def test_a_guest_to_add_must_be_an_address(fake):
    assert refused("change_meeting", action=server.A_CHANGE, **as_read("organised_with_guests"), add_guests=["Kim"]) == "Not an email address: Kim."
    assert fake.writes == []

@pytest.mark.parametrize("kind,quiet,notify,told", [("organised_with_guests", False, NOTIFY_ALL, "guests"),
    ("organised_with_guests", True, NOTIFY_NONE, "nobody by mail"), ("timed", False, NOTIFY_NONE, "nobody"),
    ("out_of_office", False, NOTIFY_NONE, "nobody")])
def test_cancel_meeting_level_and_told(fake, kind, quiet, notify, told):
    out = call("cancel_meeting", action=server.A_CANCEL, **as_read(kind), quiet=quiet)
    assert the_write(fake) == ("delete_event", delete_arguments(calendar_id=CAL.id, event_id=IDS[kind], notify=notify), "once")
    assert out["status"] == "done" and out["told"] == told and "before" in out and "after" not in out
def test_the_guests_as_read_may_include_the_user_in_googles_spelling(fake):
    read = as_read("organised_with_guests"); read["current_guests"] += ["Operator <Operator@Example.com>"]
    assert call("cancel_meeting", action=server.A_CANCEL, **read)["status"] == "done"
def test_the_entry_as_read_in_another_spelling_is_the_same_entry(fake):         # Review Focus 1
    def utc(start): return datetime.fromisoformat(start).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    read = as_read("organised_with_guests")
    read.update(current_title=f"  {read['current_title']} ", current_start=utc(read["current_start"]),
                current_guests=[f"Guest <{g.upper()}>" for g in read["current_guests"]])
    assert call("cancel_meeting", action=server.A_CANCEL, **read)["status"] == "done"
    answer = answer_as_read("invitation")
    answer.update(current_start=utc(answer["current_start"]), current_organiser=f"Organiser <{answer['current_organiser'].upper()}>")
    assert call("respond_to_event", response="accept", **answer)["status"] == "done"
    assert [c.tool for c in fake.writes] == ["delete_event", "respond_to_event"]
def test_an_all_day_or_untitled_entry_goes_through_a_meeting_tool(fake):        # Review Focus 3
    midnight = {**as_read("all_day"), "current_start": STARTS["all_day"] + "T00:00:00"}
    out = call("cancel_meeting", action=server.A_CANCEL, **midnight)         # a date equals only that date
    assert out["status"] == "changed" and out["message"].startswith("This entry is not what you read: start changed.")
    assert as_read("untitled")["current_title"] == ""
    assert call("change_meeting", action=server.A_CHANGE, **as_read("untitled"), change_title="Dentist")["status"] == "done"
    assert call("cancel_meeting", action=server.A_CANCEL, **as_read("all_day"))["status"] == "done"
    assert [c.tool for c in fake.writes] == ["update_event", "delete_event"]
@pytest.mark.parametrize("tool", ["change_meeting", "cancel_meeting"])
def test_quiet_on_an_entry_nobody_else_is_on_tells_nobody(fake, tool):          # Review Focus 5
    action, more = (server.A_CHANGE, {"change_title": "Dentist"}) if tool == "change_meeting" else (server.A_CANCEL, {})
    out = call(tool, action=action, **as_read("timed"), quiet=True, **more)
    assert out["told"] == "nobody" and the_write(fake)[1]["notificationLevel"] == NOTIFY_NONE

@pytest.mark.parametrize("tool,one,whole", [("change_meeting", "A_CHANGE", "A_CHANGE_SERIES"), ("cancel_meeting", "A_CANCEL", "A_CANCEL_SERIES")])
def test_the_series_action_decides_the_series_rule(fake, tool, one, whole):
    one, whole = getattr(server, one), getattr(server, whole); more = {"change_title": "Rehearsal"} if tool == "change_meeting" else {}
    how = f'use the action "{whole}"'; series_id = entry(EVENTS["occurrence"], CAL, OP).series_id
    assert refused(tool, action=one, **as_read("series"), **more) == \
        f"That ID is the whole series. Give one occurrence's ID to act on that date only, or {how} for every date."
    assert refused(tool, action=whole, **as_read("occurrence"), **more) == \
        f"That ID is one occurrence. For the whole series give the series' ID, {series_id}, and {how}."
    assert fake.writes == []
    out = call(tool, action=whole, **as_read("series"), **more)
    assert the_write(fake)[1][ID_ARG] == IDS["series"] and out["whole_series"] is True and out["told"] == "guests"
    assert the_write(fake)[1]["notificationLevel"] == NOTIFY_ALL          # dates changed separately may have guests (C4)

@pytest.mark.parametrize("tool,whole", [("change_meeting", "A_CHANGE_SERIES"), ("cancel_meeting", "A_CANCEL_SERIES")])
def test_a_quiet_whole_series_action_mails_nobody(fake, tool, whole):
    more = {"change_title": "Rehearsal"} if tool == "change_meeting" else {}
    out = call(tool, action=getattr(server, whole), **as_read("series"), quiet=True, **more)
    assert out["told"] == "nobody by mail" and the_write(fake)[1]["notificationLevel"] == NOTIFY_NONE
@pytest.mark.parametrize("tool", ["change_meeting", "cancel_meeting"])
def test_somebody_elses_meeting_points_to_respond(fake, tool):
    organiser = entry(EVENTS["invitation"], CAL, OP).organiser
    action = server.A_CHANGE if tool == "change_meeting" else server.A_CANCEL; more = {"change_title": "x"} if tool == "change_meeting" else {}
    assert refused(tool, action=action, **as_read("invitation"), **more) == \
        f"Somebody else organises this entry ({organiser}); changing it is theirs, and respond_to_event answers it if you are among its guests."
    assert fake.writes == []

@pytest.mark.parametrize("tool,stale", [(t, s) for t in ("change_meeting", "cancel_meeting") for s in (
    {"current_title": "Something else"}, {"current_start": "2000-01-01T00:00:00Z"}, {"current_guests": ["kim@example.net"]})]
    + [("respond_to_event", s) for s in ({"current_title": "Something else"}, {"current_start": "2000-01-01T00:00:00Z"},
                                         {"current_organiser": "kim@example.net"})])
def test_an_entry_that_changed_since_it_was_read_comes_back_unwritten(fake, tool, stale):
    kind = "invitation" if tool == "respond_to_event" else "organised_with_guests"
    out = call(tool, **{**everyday(tool), **stale})
    assert out["status"] == "changed" and fake.writes == [] and "told" not in out and "after" not in out
    assert out["before"] == annotate_event(EVENTS[kind], CAL, OP)
    assert out["message"].endswith(" Ask again with what it is now; the user gets a new card.")

@pytest.mark.parametrize("response", ["accept", "decline", "maybe"])
@pytest.mark.parametrize("quiet,notify,told", [(False, None, "organiser"), (True, NOTIFY_NONE, "nobody by mail")])
def test_respond_sends_the_answer_with_the_level(fake, response, quiet, notify, told):
    out = call("respond_to_event", response=response, **answer_as_read("invitation"), note="Travelling that day", quiet=quiet)
    assert the_write(fake) == ("respond_to_event", respond_arguments(calendar_id=CAL.id, event_id=IDS["invitation"], response=response,
                               note="Travelling that day", notify=notify), "once")
    assert out["status"] == "done" and out["told"] == told and "whole_series" not in out
    assert_answered(out, IDS["invitation"], response, "Travelling that day")
def test_an_answer_to_a_series_needs_whole_series(fake):
    assert refused("respond_to_event", response="accept", **answer_as_read("invitation_series")) == \
        "That ID is the whole series. Give one occurrence's ID to act on that date only, or set whole_series=true for every date."
    assert fake.writes == []
    out = call("respond_to_event", response="decline", **answer_as_read("invitation_series"), note="Away those four weeks", whole_series=True)
    assert the_write(fake)[1] == respond_arguments(calendar_id=CAL.id, event_id=IDS["invitation_series"], response="decline",
                                                   note="Away those four weeks", notify=None)
    assert out["whole_series"] is True
    assert_answered(out, IDS["invitation_series"], "decline", "Away those four weeks")
@pytest.mark.parametrize("kind", ["timed", "no_organiser"])
def test_an_own_entry_or_one_without_organiser_is_not_answered(fake, kind):
    assert refused("respond_to_event", response="accept", eventId=IDS[kind], current_title=TITLES[kind], current_start=STARTS[kind],
                   current_organiser=OP) == "You organise this entry, it names no organiser, or you are not among its guests, so there is nothing to answer."
    assert fake.writes == []

# Guard 3 for block_time: notifications off; its let-through side is send_invitation's ALL above.
@pytest.mark.parametrize("kind", ["Out of office", "Focus time"])
def test_block_time_makes_the_block_on_the_primary_calendar_without_mail(fake, kind):
    out = call("block_time", action=server.A_BLOCK, kind=kind, start=START, end=LATER)
    assert the_write(fake) == ("create_event", create_arguments(calendar_id=CAL.id, title=kind, start=START, end=LATER,
                               extra={"eventType": BLOCK_TYPES[kind]}, notify=NOTIFY_NONE), "once")
    assert fake.writes[0].arguments.get("notificationLevel") == "NONE"
    assert out["status"] == "done" and out["told"] == BLOCK_TOLD and "before" not in out and "whole_series" not in out
def test_block_time_is_refused_when_the_primary_calendar_is_not_owned(fake):
    run(server._calendar, calendar_id=""); stamp, answer, roles = server._calendar_list
    server._calendar_list = (stamp, answer, {**roles, CAL.id: "reader"})
    out = refused("block_time", action=server.A_BLOCK, kind="Focus time", start=START, end=LATER)
    assert out.startswith("That calendar is not yours") and fake.writes == []

def test_block_time_passes_its_title_notes_place_and_time_zone(fake):
    call("block_time", action=server.A_BLOCK, kind="Focus time", start=START, end=LATER, title="Writing",
         description="Chapter 3, no calls", location="Library", with_timeZone="America/New_York")
    assert the_write(fake)[1] == create_arguments(calendar_id=CAL.id, title="Writing", start=START, end=LATER,
        description="Chapter 3, no calls", location="Library", extra={"eventType": "FOCUS_TIME", "timeZone": "America/New_York"}, notify=NOTIFY_NONE)
