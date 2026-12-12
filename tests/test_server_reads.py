"""The five reading tools, and the calendar and entry reads every write starts from."""
import json

import pytest

import server
from casa_google_signin import ConfirmationRequired
from entries import Calendar
from google_shape import annotate, entry, events_in
from helpers import (CAL, EVENTS, IDS, OP, READ_CALLS, SCHEMA, SECONDARY, WRITER, Call, load,
                     run, served_properties, validated)
from signin_config import CONFIG

SUGGEST = READ_CALLS["suggest_time"]


@pytest.mark.parametrize("tool", ["list_calendars", "list_events", "search_events", "get_event", "suggest_time"])
def test_read_tool_arguments_are_googles(tool):
    assert served_properties(tool) == set(SCHEMA[tool]["properties"])


@pytest.mark.parametrize("tool", list(READ_CALLS))
def test_read_tool_arguments_pass_the_sdks_check(tool):        # an eventId served as int fails here
    sent = validated(tool, **READ_CALLS[tool])
    assert {name: sent[name] for name in READ_CALLS[tool]} == READ_CALLS[tool]


def test_list_events_returns_googles_result_annotated(fake):
    out = json.loads(run(server.list_events))
    assert out == {**annotate(load("list_events"), CAL, OP), "content_origin": server.CONTENT_ORIGIN}
    assert out["access"] == "yours or you manage it"


def test_get_event_on_an_unlisted_calendar_is_read_as_read_only(fake):
    out = json.loads(run(server.get_event, eventId=IDS["timed"], calendarId="other@example.org"))
    assert out["access"] == "read-only with details" and events_in(out)[0]["change_with"] is None
    assert (fake.calls[-1].tool, fake.calls[-1].arguments["calendarId"]) == ("get_event", "other@example.org")


def test_list_calendars_returns_googles_list_without_access(fake):
    out = json.loads(run(server.list_calendars))
    assert out == {**load("list_calendars_more"), "content_origin": server.CONTENT_ORIGIN}
    assert [c.tool for c in fake.calls] == ["list_calendars"]


def test_suggest_time_names_the_guests_it_could_not_check(fake):
    out = json.loads(run(server.suggest_time, **SUGGEST))
    assert out["guests_not_checked"] == ["jo@example.org"] and "access" not in out
    assert out["note"] == "Availability is unknown for the addresses in guests_not_checked; the slots do not count them."
    assert out["content_origin"] == server.CONTENT_ORIGIN


def test_reads_answer_googles_prompts_once(fake):
    run(server.list_events)
    run(server.get_event, eventId=IDS["timed"])
    assert {c.confirm for c in fake.calls} == {"once"}


def test_a_prompt_on_a_read_is_not_caught(fake):
    fake.fail_next(ConfirmationRequired("list_events", {}, [], CONFIG.texts.confirmation), tool="list_events")
    with pytest.raises(ConfirmationRequired):
        run(server.list_events)


def test_calendar_resolves_the_primary_a_listed_id_and_an_unlisted_one_reading_each_role_once(fake):
    assert run(server._calendar, calendar_id="") == CAL and run(server._calendar, calendar_id=SECONDARY.id) == SECONDARY
    assert run(server._calendar, calendar_id=WRITER.id) == WRITER and run(server._calendar, calendar_id=CAL.id) == CAL
    assert run(server._calendar, calendar_id="other@example.org") == Calendar(
        id="other@example.org", name="other@example.org", primary=False, role="reader")
    assert fake.calls == [Call("list_calendars", {}, "once")] + [
        Call("list_events", {"calendarId": c.id, "pageSize": 1}, "once") for c in (CAL, SECONDARY, WRITER)]


def test_a_listed_calendar_is_found_whatever_the_case_of_its_id(fake):     # addresses ignore case
    assert run(server._calendar, calendar_id=WRITER.id.upper()) == WRITER
    assert fake.calls[-1] == Call("list_events", {"calendarId": WRITER.id, "pageSize": 1}, "once")


def test_primary_names_the_primary_calendar(fake):
    assert run(server._calendar, calendar_id="primary") == run(server._calendar, calendar_id="") == CAL
    assert CAL.primary and CAL.id == OP and CAL.role == "owner"


def test_list_events_on_primary_reads_the_operators_own_calendar(fake):
    out = json.loads(run(server.list_events, calendarId="primary"))
    assert fake.calls[-1] == Call("list_events", {"calendarId": CAL.id}, "once")
    assert out == {**annotate(load("list_events"), CAL, OP), "content_origin": server.CONTENT_ORIGIN}
    assert out["access"] == json.loads(run(server.list_events))["access"] == "yours or you manage it"


def test_the_calendar_list_and_its_roles_are_asked_again_after_a_minute(fake):
    run(server._calendar, calendar_id="")
    stamp, answer, roles = server._calendar_list
    server._calendar_list = (stamp - server.CALENDARS_TTL_S - 1, answer, roles)
    run(server._calendar, calendar_id="")
    assert [c.tool for c in fake.calls] == ["list_calendars", "list_events", "list_calendars", "list_events"]


def test_read_returns_the_entry_its_calendar_and_googles_event(fake):
    assert run(server._read, calendar_id="", event_id=IDS["timed"]) == (entry(EVENTS["timed"], CAL, OP), CAL, EVENTS["timed"])
    assert fake.calls[-1] == Call("get_event", {"calendarId": CAL.id, "eventId": IDS["timed"]}, "once")
