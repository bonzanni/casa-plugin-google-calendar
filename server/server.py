import dataclasses
import functools
import inspect
import json
import os
import time
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, WrapValidator
from pydantic.fields import FieldInfo

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from casa_google_signin import GoogleMcp, GoogleWriteUnconfirmed, SignIn
from entries import Calendar, Entry, address, own_addresses
from google_args import ARGUMENTS as GOOGLE_ARGUMENTS
from google_shape import (BLOCK_TYPES, CONTENT_ORIGIN, NOTIFY_ALL, NOTIFY_NONE,
                          access_role, annotate, annotate_event, calendars, create_arguments,
                          delete_arguments, entry, events_in, omitted_guests, respond_arguments, update_arguments)
from rules import (Changed, Refusal, answerable, no_guests, operator_organises, own_calendar, same_entry,
                   series_scope, tapped_kind)
from signin_config import CONFIG

PLUGIN_DATA = os.environ.get("CLAUDE_PLUGIN_DATA", "/tmp/google-calendar-plugin-data")
PLUGIN_ROOT = os.environ.get("CLAUDE_PLUGIN_ROOT") or str(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

mcp = MCPServer("google-calendar")


def _tool(fn):
    """Serve `fn` as an MCP tool and return it unchanged.

    mcp 2.x would run a sync tool on a worker thread. The sign-in work (the
    store, the collect lock, the runtime rebuild) assumes one call at a time,
    so `fn` runs here directly on the event-loop thread: a second call starts
    only after the first returns, or, for an `async def` tool, while it waits
    on Google.

    2.x also shows the agent only "Error executing tool <name>" for any
    exception that is not a ToolError. Every failure keeps its text: the
    plugin's own errors carry the way out (setup_google_calendar,
    google_calendar_auth_collect, try again in a moment), and a refresh,
    transport or file error says what went wrong. So each is raised as the
    SDK's ToolError, whose text reaches the agent.

    The SDK hands the call's Context to a parameter annotated Context, here
    `ctx` (added to the served signature, never shown in the tool's schema);
    `SignIn.serving` names that call while `fn` runs, so a sign-in link is
    handed to Casa under the call that asked for it.

    Output stays unstructured, the text-only result Casa reads.

    A call with an argument `fn` does not declare is refused, and the served
    schema says so (`_refuse_undeclared`).
    """
    @functools.wraps(fn)
    async def call(ctx: Context, **kwargs):
        with _signin.serving(ctx):
            try:
                result = fn(**kwargs)
                if inspect.isawaitable(result):
                    result = await result
                return result
            except Exception as exc:
                raise ToolError(str(exc) or type(exc).__name__) from exc

    signature = inspect.signature(fn)
    call.__signature__ = signature.replace(parameters=[
        *signature.parameters.values(),
        inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, annotation=Context)])
    call.__annotations__ = {**fn.__annotations__, "ctx": Context}
    mcp.tool(structured_output=False)(call)
    _refuse_undeclared(mcp._tool_manager.get_tool(fn.__name__))
    return fn


def _refuse_undeclared(tool) -> None:
    """Make the registered `tool` refuse an argument its signature does not
    declare, and publish that in its input schema.

    The SDK's argument model ignores such an argument: the call passes, the
    tool never sees it, and nothing says so. Casa's tap card shows the call's
    arguments as they were sent, so the operator would approve a value that
    was then dropped (a `notificationLevel` of NONE on send_invitation, with
    Google told ALL).

    The SDK has no setting for this, and server/vendor is not edited: the
    tool's argument model is replaced by a subclass of itself with pydantic's
    `extra="forbid"` (the SDK reads `arg_model` on every call), and the schema
    is the subclass's, which carries `"additionalProperties": false`.
    """
    model = tool.fn_metadata.arg_model
    strict = type(model.__name__, (model,), {"model_config": ConfigDict(extra="forbid")})
    tool.fn_metadata.arg_model = strict
    tool.parameters = strict.model_json_schema(by_alias=True)


def _google_described(fn):
    """Give `fn`'s parameters Google's own descriptions (google_args.py) for
    the Google tool of the same name; a plugin-only parameter keeps none.
    Applied under @_tool, so the served schema carries them."""
    described = GOOGLE_ARGUMENTS[fn.__name__]
    signature = inspect.signature(fn)
    parameters = [
        p.replace(annotation=Annotated[p.annotation, Field(description=described[p.name])])
        if p.name in described else p
        for p in signature.parameters.values()]
    fn.__signature__ = signature.replace(parameters=parameters)
    fn.__annotations__ = {**fn.__annotations__,
                          **{p.name: p.annotation for p in parameters}}
    return fn


# ── The sign-in ────────────────────────────────────────────────────────────
#
# The Google sign-in is the shared library's (`casa_google_signin`, carried
# in this directory): the stored sign-in, the check before every call, the
# setup, the collect and the two erases. This module holds one `SignIn` and
# keeps only what it builds from a sign-in in service: the client for
# Google's Calendar MCP server, and the calendar list read through it.

_google: GoogleMcp | None = None


def _on_activate() -> None:
    """Build what this server derives from the sign-in. The library runs this
    inside every activation, with the grant in place, possibly under the
    sign-in lock; if it raises, the process is not in service, nothing is
    reported as connected, and `_on_leave` drops whatever was built.

    The Google client holds no grant: it asks the library for the one in
    service at every call. So it is built once and kept when a newer sign-in
    of the same session takes over in place. Building it calls nobody and
    waits for nothing.
    """
    global _google
    if _google is None:
        _google = _signin.google_mcp()


def _on_leave() -> None:
    """Drop what `_on_activate` built. The library runs this each time the
    process stops serving: the sign-in was erased, replaced by another
    session's, or is gone, and after a failed activation. The calendar list
    and the roles read with that sign-in go with the client. It only forgets
    them, so it waits for nothing."""
    global _google, _calendar_list
    _google = None
    _calendar_list = None


_signin = SignIn(CONFIG, data_dir=PLUGIN_DATA, plugin_root=PLUGIN_ROOT,
                 on_activate=_on_activate, on_leave=_on_leave)


def _ok(data) -> str:
    return json.dumps(data)


# The four sign-in tools answer with the library's result, unchanged.

@_tool
def setup_google_calendar() -> str:
    """Connect Google Calendar: hands an authorization link to Casa, which posts it in the user's chat (the result carries only Casa's reference, in auth_url), or reports why no link was needed, with auth_url null. Takes no arguments and is safe to run repeatedly."""
    return _ok(_signin.setup())


@_tool
def google_calendar_auth_collect() -> str:
    """Collect any waiting Google Calendar authorization result and finish setup. Call this when casa reports an authorization result is waiting. Safe to call repeatedly."""
    return _ok(_signin.collect())


# ── Reading ────────────────────────────────────────────────────────────────
#
# Every call to Google answers its confirmation prompt once (confirm="once"):
# Google asks before every write, with a tap or without, and Casa's tap on a
# protected tool is the user's consent. A prompt that offers no ALLOW_ONCE
# raises ConfirmationRequired, which no tool catches.

CALENDARS_TTL_S = 60
# When the calendar list was read, Google's answer, and the roles read since,
# by calendar ID. Google's list carries no role (C1).
_calendar_list: tuple[float, dict, dict[str, str]] | None = None


async def _calendars() -> dict:
    """Google's list_calendars answer, kept CALENDARS_TTL_S."""
    global _calendar_list
    if _calendar_list is not None and time.monotonic() - _calendar_list[0] <= CALENDARS_TTL_S:
        return _calendar_list[1]
    answer = await _google.call("list_calendars", {}, confirm="once")
    _calendar_list = (time.monotonic(), answer, {})
    return answer


async def _calendar(calendar_id: str) -> Calendar:
    """The calendar `calendar_id` names ("" or "primary" is the primary), with the user's
    role on it. A listed calendar's role is read once per calendar list from
    a list_events answer's accessRole (Google's defaults bound that read to
    the next seven days, pageSize to one event); any other ID is read-only."""
    listed = calendars(await _calendars(), _signin.account)
    if calendar_id and calendar_id != "primary":
        found = next((c for c in listed if c.id.lower() == calendar_id.lower()), None)   # addresses ignore case
        if found is None:
            return Calendar(id=calendar_id, name=calendar_id, primary=False, role="reader")
    else:
        found = next((c for c in listed if c.primary), None) or Calendar(
            id=_signin.account, name=_signin.account, primary=True, role=None)
    roles = _calendar_list[2]
    if found.id not in roles:
        roles[found.id] = access_role(await _google.call(
            "list_events", {"calendarId": found.id, "pageSize": 1}, confirm="once"))
    return dataclasses.replace(found, role=roles[found.id])


async def _read(calendar_id: str, event_id: str) -> tuple[Entry, Calendar, dict]:
    """The entry, its calendar and Google's event object."""
    calendar = await _calendar(calendar_id)
    answer = await _google.call("get_event", {"calendarId": calendar.id, "eventId": event_id}, confirm="once")
    event = events_in(answer)[0]
    return entry(event, calendar, _signin.account), calendar, event


@_tool
@_google_described
async def list_calendars(pageSize: int | None = None, pageToken: str = "") -> str:
    ("Returns the calendars this user owns or has subscribed to. These are the calendars that show up in the "
     "calendar list if the user opens Google Calendar. This tool returns a subset of all accessible calendars; "
     "other calendars shared with the user can be accessed directly by their `calendarId` (email identifier) "
     "without subscribing to them first. Use this tool to resolve calendar identifying data (for example, "
     "'my family calendar') into its corresponding `calendarId` (email identifier). "
     "It gives no roles: access on a list_events, search_events or get_event result says what the user's "
     "role on that calendar allows; this plugin writes only where it is yours or you manage it.")
    arguments = {k: v for k, v in locals().items() if v is not None and v != ""}
    _signin.require()
    result = await _google.call("list_calendars", arguments, confirm="once")
    return _ok({**result, "content_origin": CONTENT_ORIGIN})


@_tool
@_google_described
async def list_events(calendarId: str = "", endTime: str = "", eventType: list[str] | None = None,
                      eventTypeFilter: list[str] | None = None, fullText: str = "", orderBy: str = "",
                      pageSize: int | None = None, pageToken: str = "", startTime: str = "",
                      timeZone: str = "") -> str:
    ("Returns events on the given calendar matching all specified constraints. Time constraints should not "
     "be specified unless requested by the user. For open-ended keyword or topic-based searches on the "
     "primary calendar, the search_events tool must be used instead. "
     "Every event carries change_with: the tool that changes it, or null when it is the user's to change "
     "in Google Calendar.")
    arguments = {k: v for k, v in locals().items() if v is not None and v != ""}
    _signin.require()
    calendar = await _calendar(calendarId)
    result = await _google.call("list_events", {**arguments, "calendarId": calendar.id}, confirm="once")
    return _ok({**annotate(result, calendar, _signin.account), "content_origin": CONTENT_ORIGIN})


@_tool
@_google_described
async def search_events(query: str, pageSize: int | None = None, pageToken: str = "") -> str:
    ("Searches events on the user's primary calendar using semantic search. Requires a non-empty `query` "
     "string (max 10240 UTF-8 bytes). To list or filter events by time range without a search query, use "
     "`list_events` instead. "
     "Every event carries change_with: the tool that changes it, or null when it is the user's to change "
     "in Google Calendar.")
    arguments = {k: v for k, v in locals().items() if v is not None and v != ""}
    _signin.require()
    calendar = await _calendar("")
    result = await _google.call("search_events", arguments, confirm="once")
    return _ok({**annotate(result, calendar, _signin.account), "content_origin": CONTENT_ORIGIN})


@_tool
@_google_described
async def get_event(eventId: str, calendarId: str = "") -> str:
    ("Returns a single event on the given calendar. "
     "Every event carries change_with: the tool that changes it, or null when it is the user's to change "
     "in Google Calendar.")
    arguments = {k: v for k, v in locals().items() if v is not None and v != ""}
    _signin.require()
    calendar = await _calendar(calendarId)
    result = await _google.call("get_event", {**arguments, "calendarId": calendar.id}, confirm="once")
    return _ok({**annotate(result, calendar, _signin.account), "content_origin": CONTENT_ORIGIN})


@_tool
@_google_described
async def suggest_time(attendeeEmails: list[str], startTime: str, endTime: str,
                       durationMinutes: int | None = None, preferences: dict | None = None,
                       timeZone: str = "") -> str:
    ("Suggests time periods across one or more calendars. "
     "guests_not_checked names guests whose calendars Google could not read.")
    arguments = {k: v for k, v in locals().items() if v is not None and v != ""}
    _signin.require()
    result = await _google.call("suggest_time", arguments, confirm="once")
    out = {**result, "content_origin": CONTENT_ORIGIN}
    omitted = omitted_guests(result)
    if omitted:
        out["guests_not_checked"] = omitted
        out["note"] = "Availability is unknown for the addresses in guests_not_checked; the slots do not count them."
    return _ok(out)



# ── Writing ────────────────────────────────────────────────────────────────

def _entry_result(status: str, *, before: dict | None = None, after: dict | None = None, **more) -> str:
    """A write's result: content_origin, status, before, after, then `more`;
    every key whose value is None left out."""
    out = {"content_origin": CONTENT_ORIGIN, "status": status, "before": before, "after": after, **more}
    return _ok({key: value for key, value in out.items() if value is not None})


async def _written(tool: str, arguments: dict, *, calendar: Calendar, before: dict | None, told: str,
                   whole_series: bool = False) -> str:
    """Every write: Google's `tool` called once with `arguments`, its prompt
    answered once. `before` is the event object read before (None on a
    create); the entry after is taken from Google's answer, not read again.
    `told` says who hears of it; the caller decides it."""
    operator = _signin.account
    shown_before = annotate_event(before, calendar, operator) if before is not None else None
    unconfirmed = _entry_result("unconfirmed", before=shown_before, message=(
        "Google may have made the change, but its answer could not be read; read the entry before trying again."))
    try:
        answer = await _google.call(tool, arguments, confirm="once")        # ConfirmationRequired is not caught
    except GoogleWriteUnconfirmed:
        return unconfirmed
    after = None
    if tool != "delete_event":
        events = events_in(answer)
        if not events:                              # the write went through; its answer holds no event to read
            return unconfirmed
        after = annotate_event(events[0], calendar, operator)
    return _entry_result("done", before=shown_before, after=after, told=told,
                         whole_series=True if whole_series else None)


def _changed_result(exc: Changed, event: dict, calendar: Calendar) -> str:
    """The entry is not what was read: nothing written, the entry as it is now."""
    return _entry_result("changed", before=annotate_event(event, calendar, _signin.account),
                         message=str(exc) + " Ask again with what it is now; the user gets a new card.")



# ── The writing tools and the erase tools ─────────────────────────────────
#
# Each tool's served arguments, and the text describing them, are fixed by the
# constants below; its body enforces the rules (rules.py) before Google is asked.

# A string that may also be null: written as given, never parsed as JSON
# (the SDK parses a string argument whose annotation is not plain `str`).
OptText = Annotated[str, WrapValidator(lambda value, handler: None if value is None else handler(value),
                                       json_schema_input_type=str | None)]

A_SEND = "Send invitation"
A_CHANGE = "Change meeting"
A_CHANGE_SERIES = "Change whole series, including dates changed separately and their guests"
A_CANCEL = "Cancel meeting"
A_CANCEL_SERIES = "Cancel whole series, including dates changed separately and their guests"
A_BLOCK = "Block time: Google may decline meetings in this time"

D_CALENDAR = "The calendar's ID; leave empty for your primary calendar."
D_EVENT_ID = ("The entry's ID as list_events, search_events or get_event gave it; an occurrence of a series has "
              "its own ID.")
D_WHOLE_SERIES = ("True, with the series' own ID, to act on every date of a series; any current_ value is then the "
                  "series' own, as get_event on that ID gives it. Leave false for one occurrence.")
D_ACTION = "Write exactly the value named in this tool's description; it is what the approval card leads with."
D_ACTION_CHANGE = ("The first value for one meeting or one date. The whole-series value, with the series' own ID, "
                   "for every date of a series; any current_ value is then the series' own, as get_event on that "
                   "ID gives it.")
D_ACTION_CANCEL = D_ACTION_CHANGE
D_TITLE = "The title of the new entry."
D_START = ("When it starts: a local date and time with no UTC offset unless the user named one "
           "(2026-12-21T10:00:00). For a whole day, also set with_allDay true and start on the first day.")
D_END = "When it ends, written like the start. For a whole day, with with_allDay true: the day after the last day."
D_DESCRIPTION = "Notes for the entry; may be empty."
D_LOCATION = "Where it takes place; may be empty."
D_TITLE_READ = "The entry's title exactly as you read it; empty if it had none."
D_START_READ = "The entry's start exactly as you read it: a date for an all-day entry, else a date and time."
D_CHANGE_TITLE = "The new title; leave out to keep it, an empty string to clear it."
D_CHANGE_START = ("The new start; leave empty to keep it. Given without change_end, Google keeps the entry's length, "
                  "so its end moves too. For a whole series: the first date's new start.")
D_CHANGE_END = ("The new end; leave empty to keep it. When change_start is given too, an empty end is not kept: it moves "
                "with the start, so pass the current end to keep it fixed. For a whole series: the first date's new end.")
D_CHANGE_DESCRIPTION = "The new notes; leave out to keep them, an empty string to clear them."
D_CHANGE_LOCATION = "The new place; leave out to keep it, an empty string to clear it."
D_EVENT_TYPE = ("WORKING_LOCATION, together with with_workingLocationProperties, for a Working location entry; "
                "leave out for an ordinary entry. Out of office and Focus time are made with block_time, on the "
                "primary calendar only.")
D_REPEAT = GOOGLE_ARGUMENTS["create_event"]["recurrenceData"]
D_GUESTS = ("The guests' addresses: for a new meeting those to invite, for an existing one the list exactly as "
            "you read it.")
D_GUESTS_READ = "The guests' addresses exactly as you read them; an empty list if it had none."
D_ADD_GUESTS = "Addresses to invite to this meeting; they get an invitation."
D_DROP_GUESTS = "Addresses to take off this meeting; they get a cancellation."
D_ORGANISER_READ = "The entry's `answer_to` address exactly as you read it; the answer goes to them."
D_RESPONSE = "Your answer: accept, decline or maybe."
D_NOTE = ("A short note to the organiser with your answer; may be empty, which keeps the note of an earlier "
          "answer.")
D_QUIET = "True to send no mail about this; the people on the entry still see the change in their calendars."
D_KIND = "Out of office or Focus time."
D_BLOCK_TITLE = "The block's title; leave empty for the kind's name."

def _described(annotation) -> bool:
    """True when `annotation` already carries a Field with a description."""
    return any(isinstance(m, FieldInfo) and m.description for m in getattr(annotation, "__metadata__", ()))


def _with_described(google_tool: str):
    """`_google_described` for the `with_...` parameters only: each gets the
    description Google gives its own argument of `google_tool` (the name
    without `with_`), unless it already carries one."""
    described = GOOGLE_ARGUMENTS[google_tool]

    def decorate(fn):
        signature = inspect.signature(fn)
        parameters = [
            p.replace(annotation=Annotated[p.annotation, Field(description=described[p.name.removeprefix("with_")])])
            if (p.name.startswith("with_") and p.name.removeprefix("with_") in described
                and not _described(p.annotation)) else p
            for p in signature.parameters.values()]
        fn.__signature__ = signature.replace(parameters=parameters)
        fn.__annotations__ = {**fn.__annotations__, **{p.name: p.annotation for p in parameters}}
        return fn
    return decorate


def _extra(arguments: dict) -> dict:
    """Every `with_` argument given (not None), under Google's name: the prefix taken off, the value unchanged."""
    return {name.removeprefix("with_"): value for name, value in arguments.items()
            if name.startswith("with_") and value is not None}


@_tool
@_with_described("create_event")
async def create_event(
        title: Annotated[str, Field(description=D_TITLE)],
        start: Annotated[str, Field(description=D_START)],
        end: Annotated[str, Field(description=D_END)],
        calendarId: Annotated[str, Field(description=D_CALENDAR)] = "",
        description: Annotated[str, Field(description=D_DESCRIPTION)] = "",
        location: Annotated[str, Field(description=D_LOCATION)] = "",
        repeat: Annotated[list[str] | None, Field(description=D_REPEAT)] = None,
        with_addGoogleMeetUrl: bool | None = None,
        with_allDay: bool | None = None,
        with_attachments: list[dict] | None = None,
        with_availability: OptText = None,
        with_colorId: OptText = None,
        with_googleMeetUrl: OptText = None,
        with_guestPermissions: dict | None = None,
        with_overrideReminders: list[dict] | None = None,
        with_timeZone: OptText = None,
        with_useDefaultReminders: bool | None = None,
        with_visibility: OptText = None,
        with_eventType: Annotated[Literal["DEFAULT", "WORKING_LOCATION"] | None, Field(description=D_EVENT_TYPE)] = None,
        with_workingLocationProperties: dict | None = None) -> str:
    """Make an entry without guests on a calendar the user owns or manages; nobody is told. An entry with guests is send_invitation."""
    extra = _extra(locals())
    _signin.require()
    calendar = await _calendar(calendarId)
    own_calendar(calendar)
    return await _written("create_event", create_arguments(
        calendar_id=calendar.id, title=title, start=start, end=end, description=description, location=location,
        repeat=repeat, extra=extra, notify=NOTIFY_NONE), calendar=calendar, before=None, told="nobody")


@_tool
@_with_described("update_event")
async def update_event(
        eventId: Annotated[str, Field(description=D_EVENT_ID)],
        calendarId: Annotated[str, Field(description=D_CALENDAR)] = "",
        change_title: Annotated[OptText, Field(description=D_CHANGE_TITLE)] = None,
        change_start: Annotated[str, Field(description=D_CHANGE_START)] = "",
        change_end: Annotated[str, Field(description=D_CHANGE_END)] = "",
        change_description: Annotated[OptText, Field(description=D_CHANGE_DESCRIPTION)] = None,
        change_location: Annotated[OptText, Field(description=D_CHANGE_LOCATION)] = None,
        with_addGoogleMeetUrl: bool | None = None,
        with_addedAttachments: list[dict] | None = None,
        with_allDay: bool | None = None,
        with_availability: OptText = None,
        with_colorId: OptText = None,
        with_googleMeetUrl: OptText = None,
        with_guestPermissions: dict | None = None,
        with_overrideReminders: list[dict] | None = None,
        with_removedAttachmentFileUrls: list[str] | None = None,
        with_timeZone: OptText = None,
        with_useDefaultReminders: bool | None = None,
        with_visibility: OptText = None) -> str:
    ("Change an entry without guests on a calendar the user owns or manages; nobody is told."
     " One date of a series is given by that occurrence's ID. An entry with guests, adding a first guest to an "
     "own entry, and a whole series are change_meeting; removing a meeting or a whole series is cancel_meeting.")
    extra = _extra(locals())
    changes = {key: value for key, value in (("title", change_title), ("description", change_description),
                                             ("location", change_location)) if value is not None}
    changes |= {key: value for key, value in (("start", change_start), ("end", change_end)) if value != ""}
    changes_time = bool(change_start or change_end) or with_timeZone is not None or with_allDay is True
    if not changes and not extra:
        raise Refusal("Nothing to change: give a change_ value or a with_ option.")
    _signin.require()
    now, calendar, event = await _read(calendarId, eventId)
    own_calendar(calendar)
    operator_organises(now)
    series_scope(now, whole_series=False, how=f'use change_meeting with the action "{A_CHANGE_SERIES}"')
    no_guests(now, instead="change_meeting")
    tapped_kind(now.kind, changes_time=changes_time)
    return await _written("update_event", update_arguments(
        calendar_id=calendar.id, event_id=eventId, changes=changes, extra=extra, notify=NOTIFY_NONE),
        calendar=calendar, before=event, told="nobody")


@_tool
async def delete_event(
        eventId: Annotated[str, Field(description=D_EVENT_ID)],
        calendarId: Annotated[str, Field(description=D_CALENDAR)] = "") -> str:
    ("Remove an entry without guests from a calendar the user owns or manages; nobody is told."
     " One date of a series is given by that occurrence's ID. An entry with guests, adding a first guest to an "
     "own entry, and a whole series are change_meeting; removing a meeting or a whole series is cancel_meeting.")
    _signin.require()
    now, calendar, event = await _read(calendarId, eventId)
    own_calendar(calendar)
    operator_organises(now)
    series_scope(now, whole_series=False, how=f'use cancel_meeting with the action "{A_CANCEL_SERIES}"')
    no_guests(now, instead="cancel_meeting")
    return await _written("delete_event", delete_arguments(calendar_id=calendar.id, event_id=eventId, notify=NOTIFY_NONE),
                          calendar=calendar, before=event, told="nobody")


@_tool
@_with_described("create_event")
async def send_invitation(
        action: Annotated[Literal["Send invitation"], Field(description=D_ACTION)],
        title: Annotated[str, Field(description=D_TITLE)],
        start: Annotated[str, Field(description=D_START)],
        end: Annotated[str, Field(description=D_END)],
        guests: Annotated[list[str], Field(description=D_GUESTS)],
        calendarId: Annotated[str, Field(description=D_CALENDAR)] = "",
        description: Annotated[str, Field(description=D_DESCRIPTION)] = "",
        location: Annotated[str, Field(description=D_LOCATION)] = "",
        repeat: Annotated[list[str] | None, Field(description=D_REPEAT)] = None,
        quiet: Annotated[bool, Field(description=D_QUIET)] = False,
        with_addGoogleMeetUrl: bool | None = None,
        with_allDay: bool | None = None,
        with_attachments: list[dict] | None = None,
        with_availability: OptText = None,
        with_colorId: OptText = None,
        with_googleMeetUrl: OptText = None,
        with_guestPermissions: dict | None = None,
        with_overrideReminders: list[dict] | None = None,
        with_timeZone: OptText = None,
        with_useDefaultReminders: bool | None = None,
        with_visibility: OptText = None) -> str:
    ("Make an entry with guests; Google sends them its invitation unless quiet is set. Google adds a Google Meet "
     'link to it. action: write exactly "Send invitation". Protected: the user approves each call with a tap.')
    extra = _extra(locals())
    _signin.require()
    operator = _signin.account
    calendar = await _calendar(calendarId)
    own_calendar(calendar)
    invited = [address(g) for g in guests]
    others = bool(set(invited) - own_addresses(operator, calendar))
    notify = NOTIFY_NONE if quiet or not others else NOTIFY_ALL
    told = "nobody" if not others else "nobody by mail" if quiet else "guests"
    return await _written("create_event", create_arguments(
        calendar_id=calendar.id, title=title, start=start, end=end, description=description, location=location,
        guests=invited, repeat=repeat, extra=extra, notify=notify), calendar=calendar, before=None, told=told)


@_tool
@_with_described("update_event")
async def change_meeting(
        action: Annotated[Literal["Change meeting",
                                  "Change whole series, including dates changed separately and their guests"],
                          Field(description=D_ACTION_CHANGE)],
        eventId: Annotated[str, Field(description=D_EVENT_ID)],
        current_title: Annotated[str, Field(description=D_TITLE_READ)],
        current_start: Annotated[str, Field(description=D_START_READ)],
        current_guests: Annotated[list[str], Field(description=D_GUESTS_READ)],
        calendarId: Annotated[str, Field(description=D_CALENDAR)] = "",
        change_title: Annotated[OptText, Field(description=D_CHANGE_TITLE)] = None,
        change_start: Annotated[str, Field(description=D_CHANGE_START)] = "",
        change_end: Annotated[str, Field(description=D_CHANGE_END)] = "",
        change_description: Annotated[OptText, Field(description=D_CHANGE_DESCRIPTION)] = None,
        change_location: Annotated[OptText, Field(description=D_CHANGE_LOCATION)] = None,
        add_guests: Annotated[list[str] | None, Field(description=D_ADD_GUESTS)] = None,
        drop_guests: Annotated[list[str] | None, Field(description=D_DROP_GUESTS)] = None,
        quiet: Annotated[bool, Field(description=D_QUIET)] = False,
        with_addGoogleMeetUrl: bool | None = None,
        with_addedAttachments: list[dict] | None = None,
        with_allDay: bool | None = None,
        with_availability: OptText = None,
        with_colorId: OptText = None,
        with_googleMeetUrl: OptText = None,
        with_guestPermissions: dict | None = None,
        with_overrideReminders: list[dict] | None = None,
        with_removedAttachmentFileUrls: list[str] | None = None,
        with_timeZone: OptText = None,
        with_useDefaultReminders: bool | None = None,
        with_visibility: OptText = None) -> str:
    ("Change an entry with guests, add a first guest to an own entry, move an Out of office or Focus time entry, "
     'or change a whole series. action: "Change meeting" for one meeting or one date; "Change whole series, '
     'including dates changed separately and their guests", with the series\' own ID, for every date of a '
     "series. Before moving an Out of office or Focus time entry, name the meetings in its new time to the user "
     "and say Google may decline them. Out of office takes no notes or place. Protected: the user approves each "
     "call with a tap.")
    extra = _extra(locals())
    changes = ({k: v for k, v in (("title", change_title), ("description", change_description),
                                  ("location", change_location)) if v is not None}
               | {k: v for k, v in (("start", change_start), ("end", change_end)) if v})
    if not changes and not add_guests and not drop_guests and not extra:
        raise Refusal("Nothing to change: give a change_ value, a guest to add or drop, or a with_ option.")
    _signin.require()
    operator = _signin.account
    now, calendar, event = await _read(calendarId, eventId)
    own_calendar(calendar)
    operator_organises(now)
    series_scope(now, whole_series=action == A_CHANGE_SERIES, how=f'use the action "{A_CHANGE_SERIES}"')
    added = [address(a) for a in add_guests or []]
    dropped = [address(d) for d in drop_guests or []]
    own = own_addresses(operator, calendar)
    try:
        same_entry(now, start=current_start, title=current_title, guests=current_guests, own=own)
    except Changed as exc:
        return _changed_result(exc, event, calendar)
    # a whole-series action reaches dates changed separately, whose guests were not read (C4): mail unless quiet
    others = bool(now.guests or (set(added) - own) or now.is_series)
    notify = NOTIFY_NONE if quiet or not others else NOTIFY_ALL
    moves = bool(change_start or change_end) or with_timeZone is not None or with_allDay is True
    if not others and moves and now.kind in ("out_of_office", "focus_time"):
        told = "nobody by mail; Google may decline meetings in this time"
    else:
        told = "nobody" if not others else "nobody by mail" if quiet else "guests"
    return await _written("update_event", update_arguments(
        calendar_id=calendar.id, event_id=now.event_id, changes=changes, add_guests=added, drop_guests=dropped,
        extra=extra, notify=notify), calendar=calendar, before=event, told=told, whole_series=now.is_series)


@_tool
async def cancel_meeting(
        action: Annotated[Literal["Cancel meeting",
                                  "Cancel whole series, including dates changed separately and their guests"],
                          Field(description=D_ACTION_CANCEL)],
        eventId: Annotated[str, Field(description=D_EVENT_ID)],
        current_title: Annotated[str, Field(description=D_TITLE_READ)],
        current_start: Annotated[str, Field(description=D_START_READ)],
        current_guests: Annotated[list[str], Field(description=D_GUESTS_READ)],
        calendarId: Annotated[str, Field(description=D_CALENDAR)] = "",
        quiet: Annotated[bool, Field(description=D_QUIET)] = False) -> str:
    ("Cancel an entry with guests, remove an Out of office or Focus time entry that has guests, or remove a whole "
     'series. action: "Cancel meeting" for one meeting or one date; "Cancel whole series, including dates '
     'changed separately and their guests", with the series\' own ID, for every date of a series. Protected: '
     "the user approves each call with a tap.")
    _signin.require()
    operator = _signin.account
    now, calendar, event = await _read(calendarId, eventId)
    own_calendar(calendar)
    operator_organises(now)
    series_scope(now, whole_series=action == A_CANCEL_SERIES, how=f'use the action "{A_CANCEL_SERIES}"')
    try:
        same_entry(now, start=current_start, title=current_title, guests=current_guests,
                   own=own_addresses(operator, calendar))
    except Changed as exc:
        return _changed_result(exc, event, calendar)
    # a whole-series action reaches dates changed separately, whose guests were not read (C4): mail unless quiet
    others = bool(now.guests or now.is_series)
    notify = NOTIFY_NONE if quiet or not others else NOTIFY_ALL
    told = "nobody" if not others else "nobody by mail" if quiet else "guests"
    return await _written("delete_event", delete_arguments(calendar_id=calendar.id, event_id=now.event_id, notify=notify),
                          calendar=calendar, before=event, told=told, whole_series=now.is_series)


@_tool
async def respond_to_event(
        response: Annotated[Literal["accept", "decline", "maybe"], Field(description=D_RESPONSE)],
        eventId: Annotated[str, Field(description=D_EVENT_ID)],
        current_title: Annotated[str, Field(description=D_TITLE_READ)],
        current_start: Annotated[str, Field(description=D_START_READ)],
        current_organiser: Annotated[str, Field(description=D_ORGANISER_READ)],
        calendarId: Annotated[str, Field(description=D_CALENDAR)] = "",
        note: Annotated[str, Field(description=D_NOTE)] = "",
        whole_series: Annotated[bool, Field(description=D_WHOLE_SERIES)] = False,
        quiet: Annotated[bool, Field(description=D_QUIET)] = False) -> str:
    ("Answer an invitation somebody else organises: accept, decline or maybe; a note goes to the organiser with "
     "the answer. Protected: the user approves each call with a tap.")
    _signin.require()
    now, calendar, event = await _read(calendarId, eventId)
    own_calendar(calendar)
    series_scope(now, whole_series=whole_series)
    answerable(now)
    try:
        same_entry(now, start=current_start, title=current_title, organiser=current_organiser)
    except Changed as exc:
        return _changed_result(exc, event, calendar)
    return await _written("respond_to_event", respond_arguments(
        calendar_id=calendar.id, event_id=now.event_id, response=response, note=note,
        notify=NOTIFY_NONE if quiet else None),
        calendar=calendar, before=event, told="nobody by mail" if quiet else "organiser", whole_series=now.is_series)


@_tool
@_with_described("create_event")
async def block_time(
        action: Annotated[Literal["Block time: Google may decline meetings in this time"], Field(description=D_ACTION)],
        kind: Annotated[Literal["Out of office", "Focus time"], Field(description=D_KIND)],
        start: str,
        end: str,
        title: Annotated[str, Field(description=D_BLOCK_TITLE)] = "",
        description: Annotated[str, Field(description=D_DESCRIPTION)] = "",
        location: Annotated[str, Field(description=D_LOCATION)] = "",
        with_timeZone: OptText = None) -> str:
    ('Make an Out of office or Focus time entry. action: write exactly "Block time: Google may decline meetings '
     'in this time". Out of office and Focus time exist on the primary calendar only, and Google may decline '
     "meetings in their time: name the meetings in that time to the user before the call. A whole day is "
     "midnight to midnight. A repeating block is made in Google Calendar; an existing block is moved with "
     "change_meeting. Google shows Out of office as declining new and existing meetings, yet in a test an "
     "existing meeting inside the block was not declined, and these tools can neither set nor read that mode. "
     "Out of office takes no notes or place. Protected: the user approves each call with a tap.")
    _signin.require()
    calendar = await _calendar("")
    own_calendar(calendar)
    extra = {"eventType": BLOCK_TYPES[kind]}
    if with_timeZone is not None:
        extra["timeZone"] = with_timeZone
    return await _written("create_event", create_arguments(
        calendar_id=calendar.id, title=title or kind, start=start, end=end, description=description,
        location=location, extra=extra, notify=NOTIFY_NONE),
        calendar=calendar, before=None, told="nobody by mail; Google may decline meetings in this time")


@_tool
def erase_google_calendar() -> str:
    ("Erase everything this plugin holds: deletes the stored sign-in. It does not withdraw Google Calendar's "
     "access at Google; its report says how. Run by Casa at uninstall; takes no arguments.")
    return _ok(_signin.erase(keep_sign_in=False))


@_tool
def erase_google_calendar_data() -> str:
    ("Erase this plugin's data but keep the Google Calendar sign-in files. Run by Casa at uninstall; takes no "
     "arguments.")
    return _ok(_signin.erase(keep_sign_in=True))


if __name__ == "__main__":
    # Settings only: the stored sign-in comes into service when a tool first
    # needs it, so listing the tools never waits on Google or on a lock.
    _signin.startup()
    mcp.run()
