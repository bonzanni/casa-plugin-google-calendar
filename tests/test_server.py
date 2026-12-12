"""The server's side of the sign-in: its four sign-in tools, the gate in
front of every Calendar tool, and the runtime it builds when a sign-in comes
into service and drops when it leaves.

The sign-in itself (the store, the order of a sign-in, the setup tool's
decision, the erase) is the shared library's and is tested there, in
`tests/signin/`. These tests run the real library under the server's own
wrappers and hooks (the `server_world` fixture), and check what the server
adds: nothing to a result, the gate on every tool, and the two hooks.
"""
import inspect
import json
import os
import subprocess
import sys
import time

import anyio
import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

import server
from casa_google_signin import NotConnected, SignIn
from casa_google_signin.testing import Owner, collect_lock
from helpers import IDS, LATER, OP, READ_CALLS, START, STARTS, TITLES, run
from signin_config import CONFIG

T = CONFIG.texts
JO = "jo@example.org"

# Each Calendar tool, with arguments the SDK lets through.
CALENDAR_CALLS = {
    **READ_CALLS,
    "create_event": dict(title="Dentist", start=START, end=LATER),
    "update_event": dict(eventId=IDS["timed"], change_title="Dentist"),
    "delete_event": dict(eventId=IDS["timed"]),
    "send_invitation": dict(action=server.A_SEND, title="Budget review", start=START, end=LATER, guests=[JO]),
    "change_meeting": dict(action=server.A_CHANGE, eventId=IDS["timed"], current_title=TITLES["timed"],
                           current_start=STARTS["timed"], current_guests=[], change_title="Dentist"),
    "cancel_meeting": dict(action=server.A_CANCEL, eventId=IDS["timed"], current_title=TITLES["timed"],
                           current_start=STARTS["timed"], current_guests=[]),
    "respond_to_event": dict(response="accept", eventId=IDS["invitation"], current_title=TITLES["invitation"],
                             current_start=STARTS["invitation"], current_organiser=JO),
    "block_time": dict(action=server.A_BLOCK, kind="Focus time", start=START, end=LATER),
}
SIGN_IN_TOOLS = {"setup_google_calendar", "google_calendar_auth_collect", "erase_google_calendar",
                 "erase_google_calendar_data"}


def _served() -> set[str]:
    return {tool.name for tool in run(server.mcp.list_tools)}


# ── One SignIn, built from the plugin's configuration ────────────────────────

def test_the_server_holds_one_sign_in_wired_to_its_two_hooks():
    signin = server._signin                     # the module's own: no test world replaces it here
    assert isinstance(signin, SignIn) and signin.config is CONFIG
    assert signin.auth.on_activate is server._on_activate
    assert signin.service.on_leave is server._on_leave
    assert signin.data_dir == server.PLUGIN_DATA and signin.plugin_root == server.PLUGIN_ROOT


# The server module, imported by a new process, says where its own sign-in
# found Casa's callback route.
_ROUTE_FOUND = """
import sys
sys.path.insert(0, sys.argv[1])
import server
print(server._signin.cb.resolve().redirect_uri)
"""


def test_the_servers_sign_in_finds_the_callback_route_casa_opened_for_the_plugins_directory(
        make_signin_world, tmp_path):
    """Casa opens the callback route under the directory the plugin is
    installed in, which it names in CLAUDE_PLUGIN_ROOT. A sign-in built on
    any other directory finds no route: every setup would answer that the
    route is not open, and no sign-in could ever be collected.

    The module builds its sign-in when it is imported, from the settings of
    that moment, so the question is put to a new process started the way
    Casa starts the server. That process has an empty data directory and no
    OAuth client: it holds no sign-in and asks Google nothing.
    """
    casa = make_signin_world(CONFIG).casa          # Casa, with the route open for casa.plugin_root
    data = tmp_path / "data"
    server_dir = os.path.dirname(os.path.abspath(server.__file__))
    asked = subprocess.run(
        [sys.executable, "-c", _ROUTE_FOUND, server_dir],
        env={"PATH": os.environ.get("PATH", ""),
             "PYTHONPATH": os.path.join(server_dir, "vendor"),
             "PYTHONDONTWRITEBYTECODE": "1",
             "CLAUDE_PLUGIN_ROOT": str(casa.plugin_root),
             "CLAUDE_PLUGIN_DATA": str(data),
             "CASA_CALLBACK_SPOOL_ROOT": str(casa.spool_root)},
        cwd=str(tmp_path), capture_output=True, text=True, timeout=60)
    assert asked.returncode == 0, asked.stderr
    assert asked.stdout.strip() == casa.redirect_uri
    assert not data.exists()                       # importing the server writes nothing


def test_every_served_tool_is_a_sign_in_tool_or_a_gated_calendar_tool():
    """A tool added without an entry here has no test that it is gated."""
    assert _served() == SIGN_IN_TOOLS | set(CALENDAR_CALLS)


def test_setup_is_the_only_tool_that_makes_a_link_and_takes_no_arguments():
    """Casa runs the setup tool itself, with no arguments; under its result
    contract no other tool can hand a link to the user."""
    assert inspect.signature(server.setup_google_calendar).parameters == {}
    assert not hasattr(server, "google_calendar_auth_start")


# ── The four sign-in tools add nothing to the library's answer ───────────────

def test_each_sign_in_tool_and_the_gate_pass_the_librarys_answer_through_unchanged(
        server_world, monkeypatch):
    """What the library answers is what the agent reads: a wrapper that
    reworded, dropped or added a key would be a second wording of the
    sign-in, and Casa reads `auth_url` and `erasure` from these results."""
    signin = server._signin
    answers = {"setup": {"auth_url": None, "status": "retry_later", "account": OP, "instructions": "x — y"},
               "collect": {"status": "ok", "messages": ["one", "two"], "promoted": True},
               "erase": {"erasure": "incomplete", "report": "left: oauth_token.json"}}
    erases = []
    monkeypatch.setattr(signin, "setup", lambda: answers["setup"])
    monkeypatch.setattr(signin, "collect", lambda: answers["collect"])
    monkeypatch.setattr(signin, "erase", lambda **kwargs: erases.append(kwargs) or answers["erase"])

    assert json.loads(server.setup_google_calendar()) == answers["setup"]
    assert json.loads(server.google_calendar_auth_collect()) == answers["collect"]
    assert json.loads(server.erase_google_calendar()) == answers["erase"]
    assert json.loads(server.erase_google_calendar_data()) == answers["erase"]
    assert erases == [{"keep_sign_in": False}, {"keep_sign_in": True}]     # which erase each tool is

    # The gate: the library's sentence is the tool's error, word for word,
    # also as the SDK hands it to the agent.
    def refuse():
        raise NotConnected("the library's own sentence")
    monkeypatch.setattr(signin, "require", refuse)
    with pytest.raises(NotConnected) as refused:
        run(server.list_events)
    assert str(refused.value) == "the library's own sentence"
    with pytest.raises(ToolError) as told:
        run(server.mcp.call_tool, name="list_events", arguments={})
    assert str(told.value) == "Error executing tool list_events: the library's own sentence"
    assert server_world.mcp.calls == []


@pytest.mark.parametrize("differs", ["address", "client"])
def test_another_sessions_sign_in_is_named_in_the_librarys_words_by_the_gate_and_by_setup(
        server_world, differs):
    world = server_world.world
    theirs = {"address": Owner("b@example.com", world.client), "client": Owner(OP, "client-other")}[differs]
    said = {"address": T.other_session_address.format(address="b@example.com", configured=OP),
            "client": T.other_session_client}[differs]
    world.active("rt-theirs", owner=theirs)

    with pytest.raises(NotConnected) as refused:
        run(server.list_events)
    assert str(refused.value) == said
    result = json.loads(server.setup_google_calendar())
    assert result["status"] == "reauthorization_needed"
    assert result["instructions"] == f"{said} {T.link_instructions}"
    assert world.google.refreshes == []                     # never asked about: it is not this session's
    assert world.raw("active")["refresh_token"] == "rt-theirs"


# ── The served call's id reaches the library ─────────────────────────────────

def test_the_link_is_handed_to_casa_under_the_id_of_the_setup_call_being_served(server_world):
    """Casa puts the link under the tool call that asked for it. The library
    names that call in what it hands to Casa, and it knows the call only
    while the tool runs inside `SignIn.serving`, which the server's tool
    wrapper enters. So the setup tool is called here as Claude Code calls
    it, through the server and with the call's id in the request, and the
    stand-in for Casa's broker records the id at the moment the link is
    handed over."""
    broker = server_world.world.casa.broker

    async def call():
        async with Client(server.mcp, mode="legacy") as client:
            return await client.call_tool("setup_google_calendar", {},
                                          meta={"claudecode/toolUseId": "toolu_test"})

    result = anyio.run(call)
    assert not result.is_error, result.content
    [content] = result.content
    assert json.loads(content.text)["auth_url"] == "casa-cap-%032x" % 1
    assert broker.call_ids == ["toolu_test"]
    server.setup_google_calendar()                 # called outside a served call: no call is named
    assert len(broker.deposits) == 2 and broker.call_ids[-1] is None


# ── The gate in front of every Calendar tool ─────────────────────────────────

@pytest.mark.parametrize("tool", list(CALENDAR_CALLS))
def test_every_calendar_tool_asks_the_gate_before_it_asks_google(server_world, tool, monkeypatch):
    """The gate is what stops a call on a sign-in that was erased or
    replaced. A tool that skipped it would go on serving the grant it has in
    memory."""
    server_world.warm()
    monkeypatch.setattr(server._signin, "require", lambda: (_ for _ in ()).throw(NotConnected("stop")))
    with pytest.raises(NotConnected, match="^stop$"):
        run(getattr(server, tool), **CALENDAR_CALLS[tool])
    assert server_world.mcp.calls == []


@pytest.mark.parametrize("tool", list(CALENDAR_CALLS))
def test_with_no_sign_in_every_calendar_tool_points_at_the_setup_tool(server_world, tool):
    with pytest.raises(NotConnected) as refused:
        run(getattr(server, tool), **CALENDAR_CALLS[tool])
    assert str(refused.value) == T.require_not_connected and "setup_google_calendar" in str(refused.value)
    assert server_world.mcp.calls == [] and server._google is None


@pytest.mark.parametrize("tool", list(CALENDAR_CALLS))
def test_no_calendar_tool_serves_a_sign_in_erased_in_another_process(server_world, tool):
    """The server is in service with its grant in memory; the user erases
    everything from another Casa session. The next call of any tool is
    refused, and Google is not asked."""
    server_world.warm()
    world = server_world.world
    assert world.erase(auth=server_world.other_process())["erasure"] == "complete"

    with pytest.raises(NotConnected) as refused:
        run(getattr(server, tool), **CALENDAR_CALLS[tool])
    assert str(refused.value) == T.require_not_connected
    assert server_world.mcp.calls == []
    assert not server_world.auth.in_service and server._google is None


# ── The runtime: built when a sign-in comes into service, dropped when it leaves ──

def test_the_google_client_is_built_once_when_the_sign_in_comes_into_service(server_world):
    assert server._google is None and server_world.mcp_builds == 0
    server_world.world.active("rt-1")
    run(server.list_events)
    run(server.list_events)
    assert server._google is server_world.mcp and server_world.mcp_builds == 1
    assert [refreshed for refreshed, _client in server_world.world.google.refreshes] == ["rt-1"]


def test_leaving_service_drops_the_google_client_and_the_calendar_list(server_world):
    """The roles read with a sign-in are that sign-in's. A server that kept
    them would answer the next sign-in's first calls from them."""
    server_world.warm()
    run(server.list_events)
    assert server._calendar_list is not None
    world = server_world.world
    assert world.erase(auth=server_world.other_process())["erasure"] == "complete"

    with pytest.raises(NotConnected):
        run(server.list_events)
    assert server_world.left == 1
    assert server._google is None and server._calendar_list is None


def test_an_activation_that_fails_after_the_client_was_built_drops_the_client_and_the_calendar_list(
        server_world):
    """The library runs the server's `_on_leave` after a failed activation
    too. Here the activation fails after the server's own hook built the
    Google client and a calendar list was read with it: neither may outlive
    the failure, or the next sign-in's first calls would be answered from
    them."""
    world = server_world.world
    world.active("rt-1")

    def built_then_failed():
        server._on_activate()
        server._calendar_list = (time.monotonic(), {"items": []}, {OP: "owner"})
        raise KeyError("half-way")
    server_world.restart(on_activate=built_then_failed)

    with pytest.raises(NotConnected):
        run(server.list_events)
    assert server_world.mcp_builds == 1 and server_world.left == 1
    assert server._google is None and server._calendar_list is None
    assert not server_world.auth.in_service and server_world.mcp.calls == []
    assert world.raw("active")["refresh_token"] == "rt-1"               # the sign-in itself is kept


def test_after_an_erase_and_a_new_sign_in_the_calendars_are_read_again(server_world):
    server_world.warm()
    run(server.list_events)
    world = server_world.world
    assert world.erase(auth=server_world.other_process())["erasure"] == "complete"
    world.active("rt-2")
    before = len(server_world.mcp.calls)

    run(server.list_events)
    assert [call.tool for call in server_world.mcp.calls[before:]] == ["list_calendars", "list_events", "list_events"]
    assert server_world.auth.active_refresh_token == "rt-2" and server_world.mcp_builds == 2


# ── A sign-in from the first setup to the erase, through the tools ───────────

def test_a_sign_in_from_setup_to_erase(server_world):
    world = server_world.world

    link = json.loads(server.setup_google_calendar())
    (slot, url, label, caption), = world.casa.broker.deposits
    assert (slot, label, caption) == ("auth_url", T.link_label, T.link_caption)
    assert url.startswith("https://accounts.google.com/") and "accounts.google.com" not in json.dumps(link)
    assert link == {"auth_url": "casa-cap-%032x" % 1, "redirect_uri": world.casa.redirect_uri,
                    "instructions": T.link_instructions}

    world.user_signs_in("rt-new")
    collected = json.loads(server.google_calendar_auth_collect())
    assert collected == {"status": "ok", "messages": [T.connected.format(account=OP)], "promoted": True}
    assert server._google is server_world.mcp

    assert "events" in json.loads(run(server.list_events))
    again = json.loads(server.setup_google_calendar())
    assert again == {"auth_url": None, "status": "already_connected", "account": OP,
                     "instructions": T.setup_already_connected.format(account=OP)}
    assert len(world.casa.mints) == 1

    kept = json.loads(server.erase_google_calendar_data())
    assert kept == {"erasure": "complete", "report": T.erase_data_done}
    assert server_world.auth.in_service and world.raw("active")["refresh_token"] == "rt-new"

    erased = json.loads(server.erase_google_calendar())
    assert erased == {"erasure": "complete", "report": T.erase_done}
    assert "rt-new" not in world.held() and world.google.works("rt-new")     # deleted here, not revoked at Google
    with pytest.raises(NotConnected, match="setup_google_calendar"):
        run(server.list_events)


# ── The two erase tools ──────────────────────────────────────────────────────

def test_the_full_erase_takes_the_server_out_of_service_before_it_deletes(server_world, fake):
    world = server_world.world
    server._calendar_list = (time.monotonic(), {}, {"kim@example.net": "owner"})    # read before the erase
    with world.writes() as written:
        assert json.loads(server.erase_google_calendar())["erasure"] == "complete"
    assert server_world.left == 1
    assert server._google is None and server._calendar_list is None
    assert not server_world.auth.in_service and server_world.auth.active_refresh_token is None
    assert [w.name for w in written][0] == "sign_in_epoch"          # the epoch first, then the files
    assert sorted(world.files()) == ["collect.lock", "sign_in_epoch"]


def test_the_full_erase_reports_without_reading_a_sign_in_file_it_cannot_read(server_world, fake):
    """An unreadable sign-in file must not turn the erase's own report into
    a read fault: deleting needs only the directory."""
    world = server_world.world
    with world.unreadable("active"):
        out = json.loads(server.erase_google_calendar())
    assert out == {"erasure": "complete", "report": T.erase_done}
    assert "oauth_token.json" not in world.files()


def test_a_full_erase_the_lock_refuses_changes_nothing_and_leaves_the_server_in_service(
        server_world, fake, monkeypatch):
    from casa_google_signin import erasure
    monkeypatch.setattr(erasure, "ERASE_LOCK_WAIT_S", 0.05)
    world = server_world.world
    files = world.files()
    with collect_lock(world.dir) as held:
        out = json.loads(server.erase_google_calendar())
    assert held and out == {"erasure": "incomplete", "report": T.erase_busy}
    assert world.files() == files and server_world.left == 0
    assert server._google is fake and server_world.auth.active_refresh_token == "rt-1"
    assert "events" in json.loads(run(server.list_events))


def test_the_data_only_erase_keeps_the_sign_in_and_the_server_in_service(server_world, fake):
    world = server_world.world
    (world.dir / "left-by-an-older-version.json").write_text("{}")
    out = json.loads(server.erase_google_calendar_data())
    assert out == {"erasure": "complete", "report": T.erase_data_done}
    assert sorted(world.files()) == ["collect.lock", "oauth_token.json"]
    assert server_world.left == 0 and server._google is fake and server_world.auth.in_service
    assert "events" in json.loads(run(server.list_events))
