import dataclasses
import functools
import inspect
import json
import os
import sys
import time
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, WrapValidator
from pydantic.fields import FieldInfo

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from auth import (OTHER_CLIENT_TEXT, CalendarAuth, RefreshConfigError, RefreshRetryable,
                  RefreshScopeError, RefreshTerminal, SCOPES, from_another_client, missing_scopes)
from auth_flow import collect_pass as _flow_collect
from auth_flow import start as _flow_start
from auth_flow import recover as _flow_recover
from auth_flow import for_another_address
from casa_callback import CallbackUnavailable, CasaCallback
from entries import Calendar, Entry, address, own_addresses
from google_args import ARGUMENTS as GOOGLE_ARGUMENTS
from google_mcp import GoogleMcp, GoogleWriteUnconfirmed
from google_shape import (BLOCK_TYPES, CONTENT_ORIGIN, NOTIFY_ALL, NOTIFY_NONE,
                          access_role, annotate, annotate_event, calendars, create_arguments,
                          delete_arguments, entry, events_in, omitted_guests, respond_arguments, update_arguments)
from rules import (Changed, Refusal, answerable, no_guests, operator_organises, own_calendar, same_entry,
                   series_scope, tapped_kind)
from token_store import SignInUnreadable
import casa_broker
import erasure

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
    casa_broker reads the call's id from it while `fn` runs.

    Output stays unstructured, the text-only result Casa reads.

    A call with an argument `fn` does not declare is refused, and the served
    schema says so (`_refuse_undeclared`).
    """
    @functools.wraps(fn)
    async def call(ctx: Context, **kwargs):
        with casa_broker.serving(ctx):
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

_auth = CalendarAuth(PLUGIN_DATA)
_google: GoogleMcp | None = None
_authenticated = False

_cb = CasaCallback(PLUGIN_ROOT)


def _rebuild_runtime() -> None:
    """Bring the runtime derived from the credential into service.

    This is _auth.on_activate (wired just below), so it runs INSIDE
    CalendarAuth.activate(): a failure here fails the activation itself
    rather than being discovered after the flow was acked.

    The Google client holds no credential, only _auth.google_grant, which
    reads the live one on every call; so it is built once. That matters
    because one recovery can activate twice (an active credential and a
    pending stage both on disk), and google_grant itself can activate a newer
    grant in the middle of a Google call.
    """
    global _google, _authenticated
    if _google is None:
        _google = GoogleMcp(grant=_auth.google_grant)
    _authenticated = True


_auth.on_activate = _rebuild_runtime


# How long a tool that needs the credential waits for another Google Calendar
# process to finish its own recovery or collect pass (a token refresh or two).
RECOVERY_WAIT_S = 20.0


def _startup():
    """Settings only. No store, no lock, no Google.

    Casa starts this server to list its tools as well as to use them, often at
    the same moment as a session's own server. Credential work here would
    delay the MCP handshake by a token refresh, and the loser of the lock race
    would stay signed out for its whole life. It happens in `_recover()`, when
    a tool first needs the credential. A missing setting still exits here.
    """
    os.makedirs(PLUGIN_DATA, exist_ok=True)
    _auth.read_env()


def _recover() -> str | None:
    """Bring the stored credential into service if this process has not yet.

    A process in service first checks that its credential is still the
    stored one: an erase, a sign-in finished by another process, or a newer
    epoch replaces or removes it, and this process then leaves service (its
    Google client, its calendar roles and its live credential go with it) and
    recovers like a fresh one. A sign-in file that cannot be read stops the
    call with SignInUnreadable.

    None when the process is in service; otherwise the outcome of
    auth_flow.recover, which holds collect.lock across active-token loading
    AND staged recovery — both can mutate the store, so they are one unit. Do
    NOT call _auth.validate_and_init() separately. The runtime rebuild needs
    no call here either: activate() runs it.

    Runs again on every call that needs the credential until one succeeds, so
    a busy lock, a Google 5xx or a stage that could not be verified yet heals
    at a later call instead of lasting for the life of the process.
    """
    global _google, _authenticated, _calendar_list
    if _authenticated:
        stored = _auth.store.load_active()          # SignInUnreadable goes through: the call stops with READ_FAULT_TEXT
        if stored is None or stored.refresh_token != _auth.active_token:
            _google = None; _authenticated = False; _calendar_list = None; _auth.deactivate()   # roles were the old account's
    if _authenticated:
        return None
    try:
        outcome = _flow_recover(_auth, _cb, wait=RECOVERY_WAIT_S)
    except SignInUnreadable:
        raise
    except Exception as exc:
        outcome = "error"
        print(f"Google Calendar plugin: credential recovery incomplete ({exc}).",
              file=sys.stderr)
    # Log the outcome: silent recovery is how a whole class of lost-outcome
    # bugs goes unnoticed. Any user-facing detail is durably queued by
    # auth_flow.recover and relayed by the next google_calendar_auth_collect;
    # this line is the operator's copy.
    print(f"Google Calendar plugin: credential recovery — {outcome}.", file=sys.stderr)
    return outcome


_BUSY_TEXT = "another Google Calendar process is finishing a sign-in or an erase right now"
_WAITING_TEXT = ("a completed Google Calendar authorization is waiting to be confirmed, "
                 "and Google could not confirm it just now")


def _sign_in_waiting() -> bool:
    """True while a completed authorization sits in the staged slot.

    Read from the store, not from what this call's recovery returned: a
    process already in service runs no recovery, and the credential it is
    using may be the revoked one the waiting sign-in replaces. Until the stage
    is settled (recovery, or google_calendar_auth_collect, verifies it and
    promotes or discards it) nothing shows that another sign-in is needed, so
    nothing may mint one or ask for one. Post-promote residue (the stage is
    the active flow) is already settled and does not count, and neither does
    a stage bound to another configured address: another process settles it.
    """
    staged = _auth.store.load_staged()
    if staged is None or not staged.flow or for_another_address(_auth, staged.bound):
        return False
    active = _auth.store.load_active()
    return active is None or active.flow != staged.flow


def _require_auth() -> None:
    outcome = _recover()
    if _authenticated:
        return
    if outcome == "busy":
        raise ValueError(
            f"Google Calendar is still starting up: {_BUSY_TEXT}. Try again in a moment."
        )
    if outcome == "error":
        raise ValueError(
            "Google Calendar could not check its stored sign-in just now (see the plugin log). "
            "Try again in a moment."
        )
    if _sign_in_waiting():
        raise ValueError(
            f"Google Calendar is not connected yet: {_WAITING_TEXT}. Try again in a moment; "
            "google_calendar_auth_collect finishes it."
        )
    stored = _stored_credential()
    if stored is not None and from_another_client(_auth, stored):
        raise ValueError(OTHER_CLIENT_TEXT)
    if stored is not None:
        raise ValueError(
            f"Google Calendar's stored sign-in for {stored.account} is kept, but Google did not "
            "confirm it just now. Try again in a moment; if it persists, run setup_google_calendar, "
            "which says why."
        )
    raise ValueError(
        "Google Calendar is not authenticated. Run setup_google_calendar: it hands over a sign-in "
        "link, or says what is in the way. After access is granted I'll be notified and will finish "
        "with google_calendar_auth_collect."
    )


def _ok(data) -> str:
    return json.dumps(data)


# The sign-in link is handed to Casa's broker, never returned: the result
# carries Casa's reference in `auth_url` (null when no link was made), and
# Casa posts the link in the user's chat, labelled and captioned as below.

AUTH_SLOT = "auth_url"
LINK_LABEL = "Sign in with Google"
LINK_CAPTION = ("Open in a real browser, not the chat app's — Google refuses "
                "sign-in there. Casa is told when you finish.")
_deposit_link = casa_broker.deposit_link     # test seam


def _no_link(**fields) -> str:
    """A `setup_google_calendar` result that made no link this time."""
    return _ok({AUTH_SLOT: None, **fields})


# ── OAuth setup ────────────────────────────────────────────────────────────

def _stored_credential():
    """The DURABLE credential for the configured subject, or None.

    Deliberately does NOT consult `_authenticated`: that records whether this
    process happened to bring a credential into service, which is a fact
    about this process, not about the credential. The two diverge exactly
    when it matters — `load_active` RETAINS the token and returns False on a
    rejected client, a transient refresh failure, or a failed runtime rebuild
    (auth.py `load_active`), so a perfectly good credential sits on disk with
    `_authenticated` false. Deciding from the runtime there would skip every
    check below and mint a link that could not complete. The store is the
    only thing that knows what is actually true.

    A credential for a different account, or one recording no account at
    all, returns None — neither can read as connected, and setup_google_calendar
    hands over a sign-in link for both.
    """
    active = _auth.store.load_active()
    if active is None or not active.account:
        return None
    subject = _auth.subject_email
    if not subject or active.account.lower() != subject.lower():
        return None
    return active


def _bring_into_service(cred) -> str | None:
    """Make a proven-live credential usable by the Google Calendar tools. None
    on success, else the failure detail.

    Reached only when the probe has just shown that `cred` refreshes and is
    the configured account's. If the runtime is already up on this same
    credential there is nothing to do — re-activating would drop the live
    access token, which then has to be fetched again, for no gain. If it is up
    on another (an older generation, which another process has since
    replaced), `cred` is the one the probe just verified, so it goes into
    service: "connected" must be true of the credential the tools use.

    Why repair rather than merely report: on the restart path the credential
    is good and `_authenticated` is false, so "already connected" would be
    true of the store and false of the tools — every Google Calendar call
    would still raise "not authenticated". `activate()` exists for exactly
    this, its `on_activate` hook rebuilds the runtime, and both are
    idempotent (see `_rebuild_runtime`). It writes no credential and removes
    none: activation is a runtime operation, and the store is untouched —
    which is also why it needs no collect lock, since that lock exists to
    serialize the single staged SLOT (auth_flow.collect_lock) and nothing here
    goes near it.

    Activation is allowed to fail (the hook may raise), and then the answer is
    NOT "connected". It is not a Google problem either, so it is not
    `retry_later`: it is the same shape as a closed callback route — automatic
    setup did not complete, nothing was authorized, and it is worth retrying
    once the local cause is fixed. That is `unavailable`.
    """
    if _authenticated and _auth.active_generation == cred.generation:
        return None
    try:
        _auth.activate(cred)
    except Exception as exc:
        return str(exc)
    return None


def _stored_credential_failure(cred) -> tuple[str, str] | None:
    """None when the stored credential still refreshes, else (kind, detail)
    with kind in {"terminal", "retryable", "configuration", "scope"}.

    "scope" (`invalid_scope`) is the grant lacking a permission the refresh
    asked for. The grant is not dead and the client is fine, so unlike
    "configuration" a re-consent does fix it.

    "configuration" is not a dead credential and must not be treated as one:
    the token endpoint refused the CLIENT (a rotated
    `GOOGLE_CALENDAR_CLIENT_SECRET` answers `invalid_client`), so the refresh
    token is still good and a fresh authorization would fail at the code
    exchange for the same reason.

    Nothing else can supply this verdict. The on-disk record keeps looking
    healthy after a revocation, and `_authenticated` keeps saying "yes" too,
    so without this probe a credential revoked AFTER activation would report
    `already_connected` and mint nothing, at the exact moment Google Calendar
    calls are failing and the operator needs a recovery link. It is equally
    the only verdict available BEFORE any activation: `load_active` retains
    the credential and returns False on a rejected client or a transient
    failure, so on that path the probe is what distinguishes a live credential
    from a dead one and a broken client.

    Performs NO writes and never removes the credential: reaping a dead token
    is `load_active`'s job on its own next pass, and a transient Google 5xx
    must never be able to destroy a working refresh token from here.
    """
    try:
        _auth.probe_refresh(cred.refresh_token, cred.scopes)
    except RefreshTerminal as exc:
        return "terminal", str(exc)
    except RefreshRetryable as exc:
        return "retryable", str(exc)
    except RefreshScopeError as exc:            # before its base class
        return "scope", str(exc)
    except RefreshConfigError as exc:
        return "configuration", str(exc)
    except Exception as exc:
        # Unclassified ⇒ retryable, the same policy load_active applies to an
        # ambiguous failure. Minting on "don't know" would hand the operator a
        # re-authorization they probably do not need.
        return "retryable", str(exc)
    return None


def _permission_names(scopes) -> list[str]:
    """Short names (`calendar.events`), as the partial-consent message uses."""
    return [scope.rsplit("/", 1)[-1] for scope in scopes]


@_tool
def setup_google_calendar() -> str:
    """Connect Google Calendar: hands an authorization link to Casa, which posts it in the user's chat (the result carries only Casa's reference, in auth_url), or reports why no link was needed, with auth_url null. Takes no arguments and is safe to run repeatedly."""
    # Casa auto-runs this once the plugin's trigger-consent episode settles with
    # an approval, dispatching it to the agent with no arguments. Three
    # consequences shape the body:
    #
    #  * Every decision is taken from the DURABLE store, never from
    #    `_authenticated`. If a credential exists on disk it is probed and the
    #    answer branches on the probe's verdict, whether or not this process
    #    managed to activate it — because the cases where it did NOT are
    #    exactly the cases this tool is dispatched to explain, and
    #    `load_active` deliberately retains the credential in most of them.
    #    See _stored_credential.
    #  * It must be idempotent — casa may re-dispatch, so an existing, matching
    #    and still-LIVE connection returns a statement of fact and mints
    #    nothing. Re-minting would invalidate a working setup's in-flight links
    #    for no reason. Liveness is checked, not assumed: see
    #    _stored_credential_failure.
    #  * It must not raise when the callback route is closed. Nobody asked for
    #    this call, so an exception surfaces to the operator as a bare tool
    #    error explaining nothing. This is also the only tool that mints a
    #    link (under casa's result contract a non-setup tool cannot hand a
    #    link to the operator), so a closed route must be reported as a result
    #    the operator can act on.
    outcome = _recover()
    # Nothing shows that a new authorization is needed while the lock holder
    # may be promoting a good one right now, while recovery failed before it
    # could tell, or while a completed one waits in the staged slot. A link
    # minted then would be a second live sign-in for the operator to complete.
    if outcome in ("busy", "error") or _sign_in_waiting():
        reason = {"busy": _BUSY_TEXT,
                  "error": "I could not check the stored Google Calendar authorization "
                           "just now (see the plugin log)"}.get(outcome, _WAITING_TEXT)
        return _no_link(**{
            "status": "retry_later",
            "instructions": (
                f"No authorization link was created: {reason}. "
                "Run setup_google_calendar again in a moment"
                + ("; google_calendar_auth_collect finishes the waiting authorization."
                   if reason == _WAITING_TEXT else ".")
            ),
        })
    dead_credential = None
    # Set when the stored grant works but lacks a permission the plugin asks
    # for: one re-consent link is issued below.
    missing_permissions = None
    failure = None
    other_client = False
    stored = _stored_credential()
    if stored is not None and from_another_client(_auth, stored):
        # Not probed: this client's answer says nothing about it. Not
        # connected here, so a link is made; signing in replaces it.
        other_client, stored = True, None
    if stored is not None:
        failure = _stored_credential_failure(stored)
        if failure is None:
            # Live and for the right account. If this process left it
            # inactive, put it into service before saying so — otherwise
            # "already connected" would be true of the store and false of
            # every Google Calendar tool.
            blocked = _bring_into_service(stored)
            if blocked is not None:
                return _no_link(**{
                    "status": "unavailable",
                    "account": stored.account,
                    "instructions": (
                        f"Google Calendar's stored authorization for {stored.account} is "
                        f"valid, but I could not bring it into service "
                        f"({blocked}), so the Google Calendar tools will still fail. "
                        "No sign-in link has been created. Run setup_google_calendar "
                        "again, or restart the plugin, once that is resolved."
                    ),
                })
            missing = missing_scopes(stored.scopes)
            if not missing:
                return _no_link(**{
                    "status": "already_connected",
                    "account": stored.account,
                    "instructions": (
                        f"Google Calendar is already connected as {stored.account} — "
                        "nothing to do. This is not a new authorization; do not "
                        "report it as one. An update, reload or restart does not "
                        "change this authorization: the credential is kept in the "
                        "plugin's data directory, not in the plugin artifact. If "
                        "something reported that the integration would not be "
                        "live until setup ran, this result is the answer to it."
                    ),
                })
            # Live, but granted without every permission the plugin needs:
            # fall through and issue one re-consent link. The credential is
            # not touched.
            missing_permissions = _permission_names(missing)
    if failure is not None:
        kind, detail = failure
        if kind == "retryable":
            # Transient: the credential is presumed good and is untouched.
            # Minting here would start a re-authorization nobody needs.
            return _no_link(**{
                "status": "retry_later",
                "account": stored.account,
                "instructions": (
                    f"Google Calendar's stored authorization for {stored.account} is in "
                    f"place, but I could not confirm it just now ({detail}). "
                    "Nothing has changed; do not start a new sign-in now. Run "
                    "setup_google_calendar again shortly: it says whether anything is needed."
                ),
            })
        if kind == "configuration":
            # The client was refused, not the grant. Minting here would be
            # doubly wrong: the stored credential does not need replacing, and
            # the new flow could not complete anyway — its code exchange uses
            # the same rejected client. Name the problem instead.
            return _no_link(**{
                "status": "configuration_error",
                "account": stored.account,
                "instructions": (
                    f"Google Calendar's stored authorization for {stored.account} is "
                    f"intact and does not need replacing, but Google rejected this "
                    f"plugin's OAuth client credentials ({detail}). This is a "
                    "configuration problem, not a revoked connection: check "
                    "that GOOGLE_CALENDAR_CLIENT_ID and GOOGLE_CALENDAR_CLIENT_SECRET in casa's "
                    "plugin environment still match the Google OAuth client. "
                    "No authorization link has been created — a new one could "
                    "not complete either, because it would use the same "
                    "rejected credentials. Do not start one. Correcting those "
                    "values is not enough on its own: I read them once when "
                    "this session started, so setup_google_calendar will keep reporting "
                    "this until a new session (or a plugin restart) picks up "
                    "the corrected values."
                ),
            })
        if kind == "scope":
            # Google refused a scope this grant does not carry: a re-consent
            # fixes that. What it lacks is read from the recorded grant (all
            # of them if it records every one: Google did not say which).
            missing_permissions = _permission_names(
                missing_scopes(stored.scopes) or SCOPES)
        else:
            # Terminal (revoked / invalid_grant): the connection is genuinely
            # broken, so fall through and mint a recovery link. The credential
            # is deliberately NOT removed here.
            dead_credential = detail

    stored_now = _auth.store.load_active()
    try:
        result = _flow_start(_auth, _cb)
    except CallbackUnavailable as exc:
        return _no_link(**{
            "status": "unavailable",
            "instructions": (
                f"Google Calendar could not be connected yet: {exc} No sign-in link was "
                "created. Once that is resolved, run setup_google_calendar again."
            ),
        })
    try:
        reference = _deposit_link(AUTH_SLOT, result[AUTH_SLOT],
                                  label=LINK_LABEL, caption=LINK_CAPTION)
    except casa_broker.DepositFailed as exc:
        return _no_link(
            status="link_not_handed_over",
            redirect_uri=result["redirect_uri"],
            instructions=(
                "A sign-in link for Google Calendar was created, but Casa did not accept it "
                f"({exc.code}), so no link reached the user. Run setup_google_calendar again "
                "for a fresh one." + (
                    f" The stored Google Calendar connection is no longer valid "
                    f"({dead_credential}), so it does need authorizing again."
                    if dead_credential is not None else "") + (
                    " The stored sign-in is kept, but Google says it does not carry every "
                    "permission the plugin needs, and the calendar tools will not work without "
                    f"them (needed: {', '.join(missing_permissions)})."
                    if missing_permissions else "")),
        )
    result[AUTH_SLOT] = reference
    if missing_permissions is not None:
        result["status"] = "permissions_update_needed"
        result["missing_permissions"] = missing_permissions
        result["instructions"] = (
            "Google Calendar's sign-in is kept, but Google says it does not carry every "
            "permission the plugin needs, and the calendar tools will not work without them "
            f"(needed: {', '.join(missing_permissions)}). The link handed to Casa asks for them "
            "once; the user should open it and leave every permission ticked. "
            f"{result['instructions']}"
        )
    if other_client:
        result["status"] = "reauthorization_needed"
        result["instructions"] = f"{OTHER_CLIENT_TEXT} {result['instructions']}"
    if dead_credential is not None:
        result["status"] = "reauthorization_needed"
        result["instructions"] = (
            f"The stored Google Calendar connection is no longer valid "
            f"({dead_credential}), so it must be authorized again — the link "
            f"handed to Casa does that. {result['instructions']}"
        )
    if (stored_now is not None and stored_now.account
            and stored_now.account.lower() != _auth.subject_email.lower()):
        result["replaces_account"] = stored_now.account
        result["instructions"] += f" Signing in replaces the current connection of {stored_now.account}."
    return _ok(result)


@_tool
def google_calendar_auth_collect() -> str:
    """Collect any waiting Google Calendar authorization result and finish setup. Call this when casa reports an authorization result is waiting. Safe to call repeatedly."""
    # No rebuild here: activate() ran _rebuild_runtime before the flow was
    # acked. Recovery first: a stage left by a crashed process is then
    # settled with its outcome written down before the ack, and the pass
    # below relays that notice.
    _recover()
    return _ok(_flow_collect(_auth, _cb))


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
    listed = calendars(await _calendars(), _auth.subject_email)
    if calendar_id and calendar_id != "primary":
        found = next((c for c in listed if c.id.lower() == calendar_id.lower()), None)   # addresses ignore case
        if found is None:
            return Calendar(id=calendar_id, name=calendar_id, primary=False, role="reader")
    else:
        found = next((c for c in listed if c.primary), None) or Calendar(
            id=_auth.subject_email, name=_auth.subject_email, primary=True, role=None)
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
    return entry(event, calendar, _auth.subject_email), calendar, event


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
    _require_auth()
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
    _require_auth()
    calendar = await _calendar(calendarId)
    result = await _google.call("list_events", {**arguments, "calendarId": calendar.id}, confirm="once")
    return _ok({**annotate(result, calendar, _auth.subject_email), "content_origin": CONTENT_ORIGIN})


@_tool
@_google_described
async def search_events(query: str, pageSize: int | None = None, pageToken: str = "") -> str:
    ("Searches events on the user's primary calendar using semantic search. Requires a non-empty `query` "
     "string (max 10240 UTF-8 bytes). To list or filter events by time range without a search query, use "
     "`list_events` instead. "
     "Every event carries change_with: the tool that changes it, or null when it is the user's to change "
     "in Google Calendar.")
    arguments = {k: v for k, v in locals().items() if v is not None and v != ""}
    _require_auth()
    calendar = await _calendar("")
    result = await _google.call("search_events", arguments, confirm="once")
    return _ok({**annotate(result, calendar, _auth.subject_email), "content_origin": CONTENT_ORIGIN})


@_tool
@_google_described
async def get_event(eventId: str, calendarId: str = "") -> str:
    ("Returns a single event on the given calendar. "
     "Every event carries change_with: the tool that changes it, or null when it is the user's to change "
     "in Google Calendar.")
    arguments = {k: v for k, v in locals().items() if v is not None and v != ""}
    _require_auth()
    calendar = await _calendar(calendarId)
    result = await _google.call("get_event", {**arguments, "calendarId": calendar.id}, confirm="once")
    return _ok({**annotate(result, calendar, _auth.subject_email), "content_origin": CONTENT_ORIGIN})


@_tool
@_google_described
async def suggest_time(attendeeEmails: list[str], startTime: str, endTime: str,
                       durationMinutes: int | None = None, preferences: dict | None = None,
                       timeZone: str = "") -> str:
    ("Suggests time periods across one or more calendars. "
     "guests_not_checked names guests whose calendars Google could not read.")
    arguments = {k: v for k, v in locals().items() if v is not None and v != ""}
    _require_auth()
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
    operator = _auth.subject_email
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
    return _entry_result("changed", before=annotate_event(event, calendar, _auth.subject_email),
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
    _require_auth()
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
    _require_auth()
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
    _require_auth()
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
    _require_auth()
    operator = _auth.subject_email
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
    _require_auth()
    operator = _auth.subject_email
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
    _require_auth()
    operator = _auth.subject_email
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
    _require_auth()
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
    _require_auth()
    calendar = await _calendar("")
    own_calendar(calendar)
    extra = {"eventType": BLOCK_TYPES[kind]}
    if with_timeZone is not None:
        extra["timeZone"] = with_timeZone
    return await _written("create_event", create_arguments(
        calendar_id=calendar.id, title=title or kind, start=start, end=end, description=description,
        location=location, extra=extra, notify=NOTIFY_NONE),
        calendar=calendar, before=None, told="nobody by mail; Google may decline meetings in this time")


def _leave_service() -> None:
    """Out of service, in memory only: the Google client, the live credential
    and the calendar list read with it. The full erase runs this once the
    epoch is raised and just before it deletes the files. An erase that stops
    before that does not run it: a busy lock changed nothing, and an epoch
    written before its error takes the server out of service at the next
    call's per-call check (`_recover`)."""
    global _google, _authenticated, _calendar_list
    _google = None
    _authenticated = False
    _calendar_list = None
    _auth.deactivate()


@_tool
def erase_google_calendar() -> str:
    ("Erase everything this plugin holds: deletes the stored sign-in. It does not withdraw Google Calendar's "
     "access at Google; its report says how. Run by Casa at uninstall; takes no arguments.")
    # Nothing is read from the store after the erase: an unreadable sign-in
    # file would turn the erase's own report into a read fault.
    return _ok(erasure.erase(_auth.store, keep_sign_in=False, before_delete=_leave_service))


@_tool
def erase_google_calendar_data() -> str:
    ("Erase this plugin's data but keep the Google Calendar sign-in files. Run by Casa at uninstall; takes no "
     "arguments.")
    return _ok(erasure.erase(_auth.store, keep_sign_in=True))


if __name__ == "__main__":
    _startup()
    mcp.run()
