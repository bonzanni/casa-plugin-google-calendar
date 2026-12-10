"""What Casa's approval card shows for each tool with a tap, read off the served schema."""
import json

import pytest

import server
from helpers import served_schema, validated

def casa_card(args: dict) -> list[str]:
    def leaves(path, value):
        if isinstance(value, dict):
            if not value: yield path, "{}"; return
            for key in sorted(value): yield from leaves(path + (key,), value[key])
        elif isinstance(value, list):
            if not value: yield path, "[]"; return
            if not any(isinstance(v, (dict, list)) for v in value):
                yield path, ", ".join(v if isinstance(v, str) else json.dumps(v) for v in value); return
            for i, v in enumerate(value): yield from leaves(path + (str(i + 1),), v)
        else:
            yield path, value if isinstance(value, str) else json.dumps(value)
    lines, left = [], 0
    for path, text in leaves((), args):
        if len(lines) == 12: left += 1; continue
        if len(text) > 160: text = f"{text[:120]}… ({len(text)} characters)"
        lines.append(" › ".join(p.replace("_", " ").capitalize() for p in path) + ": " + text)
    return lines + ([f"…and {left} more"] if left else [])
def accepted(tool, args):   # the call fits the served schema: every argument is served and every required one given,
    schema = served_schema(tool)          # and the SDK's own check takes it (types, fixed values)
    validated(tool, **args)
    return set(args) <= set(schema["properties"]) and set(schema.get("required", [])) <= set(args)

AGENDA = ("Agenda: 1. budget for next year, 2. the hiring plan for the spring, 3. who covers the support rota over the holidays. "
          "Please read the accompanying material and bring your own suggestions.")
AGENDA_LINE = AGENDA[:120] + "… (187 characters)"
CARDS = {
  "send_invitation fullest": ("send_invitation", {"action": "Send invitation", "title": "Budget review", "start": "2026-12-10T14:00:00",
      "end": "2026-12-10T15:00:00", "guests": ["jo@example.org", "sam@example.org", "kim@example.net"],
      "calendarId": "team-cal@group.calendar.google.com", "description": AGENDA, "location": "Room 4, Main Street 1", "quiet": True,
      "repeat": ["RRULE:FREQ=WEEKLY;COUNT=6"], "with_addGoogleMeetUrl": True,
      "with_attachments": [{"fileUrl": "https://drive.example.com/file/d/abc", "title": "Agenda"},
                           {"fileUrl": "https://drive.example.com/file/d/def", "title": "Budget"}],
      "with_guestPermissions": {"inviteOthers": True, "modify": False}, "with_visibility": "PRIVATE"},
    ["Action: Send invitation", "Calendarid: team-cal@group.calendar.google.com", "Description: " + AGENDA_LINE,
     "End: 2026-12-10T15:00:00", "Guests: jo@example.org, sam@example.org, kim@example.net", "Location: Room 4, Main Street 1",
     "Quiet: true", "Repeat: RRULE:FREQ=WEEKLY;COUNT=6", "Start: 2026-12-10T14:00:00", "Title: Budget review",
     "With addgooglemeeturl: true", "With attachments › 1 › Fileurl: https://drive.example.com/file/d/abc", "…and 6 more"]),
  "send_invitation without guests": ("send_invitation", {"action": "Send invitation", "title": "Budget review",
      "start": "2026-12-10T14:00:00", "end": "2026-12-10T15:00:00", "guests": []},
    ["Action: Send invitation", "End: 2026-12-10T15:00:00", "Guests: []", "Start: 2026-12-10T14:00:00", "Title: Budget review"]),
  "change_meeting fullest": ("change_meeting", {"action": "Change whole series, including dates changed separately and their guests",
      "eventId": "ev001", "current_title": "Budget review", "current_start": "2026-12-10T14:00:00+01:00",
      "current_guests": ["jo@example.org", "sam@example.org"], "change_start": "2026-12-11T10:00:00", "change_end": "2026-12-11T11:30:00",
      "calendarId": "team-cal@group.calendar.google.com", "change_title": "Budget and hiring review", "change_description": AGENDA,
      "change_location": "Room 4, Main Street 1", "add_guests": ["kim@example.net"], "drop_guests": ["sam@example.org"], "quiet": True,
      "with_addedAttachments": [{"fileUrl": "https://drive.example.com/file/d/abc", "title": "Agenda"}], "with_addGoogleMeetUrl": True},
    ["Action: Change whole series, including dates changed separately and their guests", "Add guests: kim@example.net",
     "Calendarid: team-cal@group.calendar.google.com", "Change description: " + AGENDA_LINE, "Change end: 2026-12-11T11:30:00",
     "Change location: Room 4, Main Street 1", "Change start: 2026-12-11T10:00:00", "Change title: Budget and hiring review",
     "Current guests: jo@example.org, sam@example.org", "Current start: 2026-12-10T14:00:00+01:00", "Current title: Budget review",
     "Drop guests: sam@example.org", "…and 5 more"]),
  "change_meeting moving an Out of office entry": ("change_meeting", {"action": "Change meeting", "eventId": "ev900",
      "current_title": "Out of office", "current_start": "2026-12-17T00:00:00+01:00", "current_guests": [],
      "change_start": "2026-12-21T00:00:00", "change_end": "2026-12-23T00:00:00"},
    ["Action: Change meeting", "Change end: 2026-12-23T00:00:00", "Change start: 2026-12-21T00:00:00", "Current guests: []",
     "Current start: 2026-12-17T00:00:00+01:00", "Current title: Out of office", "Eventid: ev900"]),
  "cancel_meeting fullest": ("cancel_meeting", {"action": "Cancel whole series, including dates changed separately and their guests",
      "eventId": "ev001", "current_title": "Budget review", "current_start": "2026-12-10T14:00:00+01:00",
      "current_guests": ["jo@example.org", "sam@example.org"], "quiet": True, "calendarId": "team-cal@group.calendar.google.com"},
    ["Action: Cancel whole series, including dates changed separately and their guests", "Calendarid: team-cal@group.calendar.google.com",
     "Current guests: jo@example.org, sam@example.org", "Current start: 2026-12-10T14:00:00+01:00", "Current title: Budget review",
     "Eventid: ev001", "Quiet: true"]),
  "respond_to_event fullest": ("respond_to_event", {"response": "decline", "eventId": "ev001", "current_title": "Budget review",
      "current_start": "2026-12-10T14:00:00+01:00", "current_organiser": "jo@example.org", "note": "Travelling", "whole_series": True,
      "quiet": True, "calendarId": "team-cal@group.calendar.google.com"},
    ["Calendarid: team-cal@group.calendar.google.com", "Current organiser: jo@example.org", "Current start: 2026-12-10T14:00:00+01:00",
     "Current title: Budget review", "Eventid: ev001", "Note: Travelling", "Quiet: true", "Response: decline", "Whole series: true"]),
  "block_time fullest": ("block_time", {"action": "Block time: Google may decline meetings in this time", "kind": "Focus time",
      "start": "2026-12-11T09:00:00", "end": "2026-12-11T12:00:00", "title": "Writing", "description": "Chapter 3, no calls",
      "location": "Library", "with_timeZone": "America/New_York"},
    ["Action: Block time: Google may decline meetings in this time", "Description: Chapter 3, no calls", "End: 2026-12-11T12:00:00",
     "Kind: Focus time", "Location: Library", "Start: 2026-12-11T09:00:00", "Title: Writing", "With timezone: America/New_York"]),
}
@pytest.mark.parametrize("name", CARDS)
def test_casas_card_shows_these_lines(name):
    tool, args, lines = CARDS[name]
    assert accepted(tool, args) and casa_card(args) == lines
def test_a_long_guest_list_is_cut_on_the_card():   # a known gap, pinned so that a change shows; not wanted behaviour
    guests = ["alexandra.vandermeulen-hoffmann@planning-department.example.org",
              "christopher.oyelaran-whitfield@regional-health-authority.example.org",
              "martina.steinberg-williamson@international-planning-office.example.org",
              "sebastian.van-den-broek@international-operations-unit.example.org"]
    args = {"action": "Cancel meeting", "eventId": "ev001", "current_title": "Budget review",
            "current_start": "2026-12-10T14:00:00+01:00", "current_guests": guests}
    assert accepted("cancel_meeting", args)
    assert casa_card(args)[1] == ("Current guests: alexandra.vandermeulen-hoffmann@planning-department.example.org, "
                                  "christopher.oyelaran-whitfield@regional-health-authorit… (272 characters)")
