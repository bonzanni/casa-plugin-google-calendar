"""The seventeen tools as they are served: names, the schema of their fixed
values, and the arguments the SDK lets through."""
import json

import pytest
from pydantic import ValidationError

import server
from google_args import ARGUMENTS as GOOGLE_ARGUMENTS
from google_shape import BLOCK_TYPES, RESPONSES, WITH_CREATE, WITH_UPDATE
from helpers import LATER, START, run, served_schema, validated

SEVENTEEN = {"setup_google_calendar", "google_calendar_auth_collect", "erase_google_calendar", "erase_google_calendar_data",
             "list_calendars", "list_events", "search_events", "get_event", "suggest_time", "create_event", "update_event",
             "delete_event", "send_invitation", "change_meeting", "cancel_meeting", "respond_to_event", "block_time"}


def test_seventeen_tools_are_served():
    assert {t.name for t in run(server.mcp.list_tools)} == SEVENTEEN


def test_optional_text_arrives_as_written():
    meeting = dict(action=server.A_CHANGE, eventId="e1", current_title="Budget review", current_start=START,
                   current_guests=["jo@example.org"])
    sent = validated("change_meeting", **meeting, change_description='{"minutes":30}', change_location="null",
                     change_title=None)
    assert sent["change_description"] == '{"minutes":30}' and sent["change_location"] == "null" and sent["change_title"] is None
    answer = validated("respond_to_event", response="accept", eventId="e1", current_title="Budget review",
                       current_start=START, current_organiser="jo@example.org", note='{"minutes":30}')
    assert answer["note"] == '{"minutes":30}'
    title, quiet = served_schema("change_meeting")["properties"]["change_title"], served_schema("change_meeting")["properties"]["quiet"]
    assert {"type": "null"} in title["anyOf"] and title["default"] is None and "null" not in json.dumps(quiet)


def test_fixed_values_are_in_the_served_schema():
    def prop(tool, name):
        return served_schema(tool)["properties"][name]
    assert prop("send_invitation", "action")["const"] == server.A_SEND and prop("block_time", "action")["const"] == server.A_BLOCK
    assert prop("change_meeting", "action")["enum"] == [server.A_CHANGE, server.A_CHANGE_SERIES]
    assert prop("cancel_meeting", "action")["enum"] == [server.A_CANCEL, server.A_CANCEL_SERIES]
    assert prop("block_time", "kind")["enum"] == list(BLOCK_TYPES) and prop("respond_to_event", "response")["enum"] == list(RESPONSES)
    [text] = [branch for branch in prop("create_event", "with_eventType")["anyOf"] if branch.get("type") == "string"]
    assert text["enum"] == ["DEFAULT", "WORKING_LOCATION"]


def test_create_event_takes_a_working_location_and_no_block_type():    # test policy item 4, both sides
    new = dict(title="Office day", start=START, end=LATER)
    assert validated("create_event", **new, with_eventType="WORKING_LOCATION")["with_eventType"] == "WORKING_LOCATION"
    for block in ("OUT_OF_OFFICE", "FOCUS_TIME"):
        with pytest.raises(ValidationError):
            validated("create_event", **new, with_eventType=block)


@pytest.mark.parametrize("tool,google_tool,names", [
    ("create_event", "create_event", (*WITH_CREATE, "eventType", "workingLocationProperties")),
    ("send_invitation", "create_event", WITH_CREATE), ("update_event", "update_event", WITH_UPDATE),
    ("change_meeting", "update_event", WITH_UPDATE), ("block_time", "create_event", ("timeZone",))])
def test_with_options_are_googles(tool, google_tool, names):
    props = served_schema(tool)["properties"]
    described = {**GOOGLE_ARGUMENTS[google_tool], **({"eventType": server.D_EVENT_TYPE} if tool == "create_event" else {})}
    assert {name for name in props if name.startswith("with_")} == {f"with_{n}" for n in names}
    assert all(props[f"with_{n}"]["default"] is None and props[f"with_{n}"].get("description") == described.get(n) for n in names)
