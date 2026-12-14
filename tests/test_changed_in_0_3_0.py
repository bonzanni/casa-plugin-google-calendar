"""What 0.3.0 does differently from 0.2.0, as the agent reads it.

0.3.0 takes release 0.2.0 of the sign-in library. Its changes reach the
answers of this plugin's tools: which answers of Google's Calendar MCP
server leave a write unconfirmed, how a write is judged when Google's
confirmation prompt came framed in a way 0.2.0 could not read, and what an
error the agent reads holds and carries with it. Each test
calls a served tool, as the agent does, over the real sign-in code and the
library's real client for Google's MCP server. Google's Calendar MCP server
is a stand-in on this machine that answers at the HTTP level: the event
objects are the recorded ones (helpers.FakeGoogleMcp), every write is asked
for a confirmation first, as Google asks, and a test states what Google
answers once the confirmation was given. Each test says, in its docstring,
what 0.2.0 answered in the same situation.
"""
import dataclasses
import functools
import json
import socket
import threading
import time
import traceback

import anyio
import pytest
import uvicorn
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import HEADER_MISMATCH

import server
from google_shape import annotate_event
from helpers import CAL, EVENTS, OP, FakeGoogleMcp, load, run
from signin_config import CONFIG
from test_server import CALENDAR_CALLS

T = CONFIG.texts
UNCONFIRMED = "Google may have made the change, but its answer could not be read; read the entry before trying again."
CHECK = "Nothing confirms whether the change was made: read the entry before trying again."
TIMEOUT_S = 1.0                     # the client's wait for an answer, for the test that gets none

# Each served tool that writes, the Google tool it calls, and the recorded
# entry it reads first (None: it makes a new one).
WRITING = {
    "create_event": ("create_event", None),
    "send_invitation": ("create_event", None),
    "block_time": ("create_event", None),
    "update_event": ("update_event", "timed"),
    "change_meeting": ("update_event", "timed"),
    "delete_event": ("delete_event", "timed"),
    "cancel_meeting": ("delete_event", "timed"),
    "respond_to_event": ("respond_to_event", "invitation"),
}


# ── Google's Calendar MCP server, on this machine ────────────────────────────

class CalendarEndpoint:
    """Answers each POST of the client. A reading tool gets its recorded
    answer. A writing tool's first call gets a confirmation prompt (an event
    stream whose lines end in `prompt_eol`); the call that answers it gets
    the next of `then` (called with the call's bearer token), or, when none
    is left, the change made and its recorded answer. While `refused_reads`
    is above zero, a reading tool's call is refused for its token (HTTP 401),
    and the count goes down by one. `made_answer(rid, answer)` is the body
    of Google's answer to a write it made (a completed result by default).
    While `mismatched_lists` is above zero and a write was made, a tools/list
    is answered with a header-mismatch error, and the count goes down by one.
    `requests` lists every POST as (Mcp-Method, tool, whether it carried the
    answer to a prompt)."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.google = FakeGoogleMcp()
        self.prompt_eol = "\r\n"
        self.then = []
        self.refused_reads = 0
        self.made_answer = _completed
        self.mismatched_lists = 0
        self.requests = []
        self.made = []                  # the writes Google carried out

    def answered(self, tool: str) -> int:
        """How often a call of `tool` that answered the prompt reached Google."""
        return sum(1 for method, name, answers in self.requests
                   if method == "tools/call" and name == tool and answers)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                else:
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        payload = json.loads(body) if body else {}
        method, params, rid = headers.get("mcp-method"), payload.get("params") or {}, payload.get("id")
        tool, answers = params.get("name"), bool(params.get("inputResponses"))
        bearer = headers.get("authorization", "").removeprefix("Bearer ")
        self.requests.append((method, tool, answers))
        if method == "tools/list" and self.mismatched_lists and self.made:
            self.mismatched_lists -= 1
            return await _send(send, 400, _rpc(rid, error={
                "code": HEADER_MISMATCH, "message": "Mcp-Method header does not match the body"}))
        if method == "tools/list":
            return await _send(send, 200, _rpc(rid, result={
                "tools": load("tools_list")["tools"], "resultType": "complete", "ttlMs": 0, "cacheScope": "private"}))
        if method != "tools/call":
            return await _send(send, 200, _rpc(rid, result={}))
        if tool not in FakeGoogleMcp.WRITING:
            if self.refused_reads:
                self.refused_reads -= 1
                return await _send(send, 401, _rpc(rid, error={
                    "code": -32001, "message": "Request had invalid authentication credentials."}))
            return await _send(send, 200, _completed(rid, self._answer(tool, params)))
        if not answers:
            return await _send(send, 200, _sse(_prompt(rid), self.prompt_eol), "text/event-stream")
        if self.then:
            return await self.then.pop(0)(send, rid, bearer)
        self.made.append(tool)
        return await _send(send, 200, self.made_answer(rid, self._answer(tool, params)))

    def _answer(self, tool: str, params: dict) -> dict:
        return getattr(self.google, f"_{tool}")(params.get("arguments") or {})


def _rpc(rid, **member) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": rid, **member}).encode()


def _completed(rid, answer: dict) -> bytes:
    return _rpc(rid, result={"content": [{"type": "text", "text": json.dumps(answer)}],
                             "structuredContent": answer, "isError": False, "resultType": "complete"})


def _prompt(rid) -> dict:
    """Google's confirmation prompt before a write."""
    return {"jsonrpc": "2.0", "id": rid, "result": {
        "resultType": "input_required", "requestState": "state-1",
        "inputRequests": {"approval_choice": {"method": "elicitation/create", "params": {
            "mode": "form", "message": "Make this change?",
            "requestedSchema": {"type": "object", "required": ["approval_choice"], "properties": {
                "approval_choice": {"type": "string", "enum": ["ALLOW_ONCE", "DENY_ONCE"]}}}}}}}}


def _sse(message: dict, eol: str) -> bytes:
    return f"event: message{eol}data: {json.dumps(message)}{eol}{eol}".encode()


async def _send(send, status: int, body: bytes, content_type: str = "application/json") -> None:
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", content_type.encode()), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


def answer(status: int, **member):
    """What Google answers the call that gave the confirmation: `status`,
    with the JSON-RPC `member`s when given, else an empty object."""
    async def respond(send, rid, bearer):
        await _send(send, status, _rpc(rid, **member) if member else b"{}")
    return respond


def refusal_quoting_the_token(status: int):
    """Google refuses the confirmed call, and its reason quotes the bearer token it was sent."""
    async def respond(send, rid, bearer):
        await _send(send, status, _rpc(rid, error={"code": -32001, "message": f"Token {bearer} may not do this"}))
    return respond


async def no_answer(send, rid, bearer):
    """Google never answers the call that gave the confirmation."""
    await anyio.sleep(TIMEOUT_S * 3)
    try:
        await _send(send, 504, b"{}")
    except Exception:
        pass                            # the client gave up first


@pytest.fixture(scope="module")
def _endpoint():
    endpoint = CalendarEndpoint()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    uv = uvicorn.Server(uvicorn.Config(endpoint, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=uv.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not uv.started:
        assert time.monotonic() < deadline, "the stand-in for Google did not start"
        time.sleep(0.01)
    endpoint.url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
    yield endpoint
    uv.should_exit = True
    thread.join(5)


@pytest.fixture
def google(_endpoint, make_signin_world, monkeypatch):
    """The server in service on a stored sign-in, its client for Google's
    Calendar MCP server the library's own (`SignIn.google_mcp`), sent to the
    stand-in instead of Google. Returns the stand-in; `google.world` is the
    sign-in world."""
    _endpoint.reset()
    config = dataclasses.replace(CONFIG, mcp=dataclasses.replace(CONFIG.mcp, url=_endpoint.url))
    world = make_signin_world(config, on_activate=server._on_activate, on_leave=server._on_leave)
    signin = world.signin()
    monkeypatch.setattr(signin, "google_mcp", functools.partial(signin.google_mcp, timeout=TIMEOUT_S))
    monkeypatch.setattr(server, "_signin", signin)
    monkeypatch.setattr(server, "_google", None)
    monkeypatch.setattr(server, "_calendar_list", None)
    world.active("rt-1")
    signin.require()
    assert type(server._google).__name__ == "GoogleMcp"
    _endpoint.world = world
    return _endpoint


def agent_reads(google, tool: str) -> dict:
    """The served tool's answer to its call in CALENDAR_CALLS, as the agent
    reads it. It holds no token the sign-in world issued."""
    result = run(server.mcp.call_tool, name=tool, arguments=CALENDAR_CALLS[tool])
    google.world.leak_guard.check(result)
    assert not result.is_error
    [content] = result.content
    return json.loads(content.text)


def agent_is_told(google, tool: str) -> str:
    """The error the served tool raises for its call in CALENDAR_CALLS, as the
    agent reads it. Neither it nor what it was raised from holds a token the
    sign-in world issued."""
    with pytest.raises(ToolError) as told:
        run(server.mcp.call_tool, name=tool, arguments=CALENDAR_CALLS[tool])
    google.world.leak_guard.check(told.value)
    prefix = f"Error executing tool {tool}: "
    assert str(told.value).startswith(prefix)
    return str(told.value)[len(prefix):]


def unconfirmed(tool: str) -> dict:
    """The write's answer when nothing says whether Google made the change."""
    read = WRITING[tool][1]
    out = {"content_origin": server.CONTENT_ORIGIN, "status": "unconfirmed",
           "before": annotate_event(EVENTS[read], CAL, OP) if read else None, "message": UNCONFIRMED}
    return {key: value for key, value in out.items() if value is not None}


# ── A 2xx answer that settles nothing is an unconfirmed write ───────────────

SETTLES_NOTHING = {
    "a result that is no object": dict(result="done"),
    "a result of an unknown kind": dict(result={"resultType": "deferred", "content": []}),
    "an internal error": dict(error={"code": -32603, "message": "Internal error"}),
    "an error the server defines": dict(error={"code": -32000, "message": "Backend error"}),
    "an error beside a result that is not completed": dict(
        result={"resultType": "deferred"}, error={"code": -32602, "message": "Invalid params"}),
}


@pytest.mark.parametrize("said", sorted(SETTLES_NOTHING))
@pytest.mark.parametrize("tool", sorted(WRITING))
def test_a_write_whose_answer_settles_nothing_may_have_been_made(google, tool, said):
    """The user confirmed, and Google answered HTTP 200 with something that
    neither is a result nor says the request was not run. 0.2.0 told the
    agent that Google refused the call ("refused (HTTP 200)"), and an agent
    that tries a refused write again can make the change twice. Now the
    write may have been made: the agent is told to read the entry first."""
    google.then = [answer(200, **SETTLES_NOTHING[said])]
    assert agent_reads(google, tool) == unconfirmed(tool)
    assert google.answered(WRITING[tool][0]) == 1           # asked once, never again
    assert google.made == []


NOT_RUN = {-32700: "Parse error", -32600: "Invalid request", -32601: "Method not found",
           -32602: "Invalid params"}


@pytest.mark.parametrize("code", sorted(NOT_RUN))
def test_a_write_google_says_it_did_not_run_is_still_a_refusal(google, code):
    """A JSON-RPC error that says the request never reached the tool is a
    refusal, as in 0.2.0: nothing was made, and the agent reads Google's
    reason."""
    google.then = [answer(200, error={"code": code, "message": NOT_RUN[code]})]
    assert agent_is_told(google, "create_event") == T.mcp_tool_refused.format(
        tool="create_event", status=200, detail=NOT_RUN[code])
    assert google.answered("create_event") == 1


# ── A write is judged by Google's last answer ───────────────────────────────
#
# Google's prompt comes as an event stream whose lines end in a bare carriage
# return. The SDK reads it, and the user's confirmation is sent; 0.2.0's
# record of Google's answers could not read it, and took the write for one
# that may have been made whatever Google answered next.

@pytest.fixture
def bare_cr_prompt(google):
    google.prompt_eol = "\r"


@pytest.mark.usefixtures("bare_cr_prompt")
def test_a_write_refused_for_its_token_is_retried_with_a_new_one(google):
    """Google answered 401 to the confirmed call. 0.2.0 told the agent the
    change may have been made. The token is refreshed and the call made
    once more, and the agent reads the change made."""
    google.then = [answer(401, result={"content": [{"type": "text", "text": "Request had invalid authentication "
                                                    "credentials."}], "isError": True, "resultType": "complete"})]
    out = agent_reads(google, "create_event")
    assert out["status"] == "done" and (out["after"]["id"], out["after"]["summary"]) == ("made1", "Dentist")
    assert google.answered("create_event") == 2 and google.made == ["create_event"]
    assert len(google.world.google.refreshes) == 2           # the first token, and the one after the 401


@pytest.mark.usefixtures("bare_cr_prompt")
def test_a_write_over_googles_request_limit_says_so(google):
    """Google answered 429. 0.2.0 told the agent the change may have been
    made; the agent now reads that the request limit was reached."""
    google.then = [answer(429)]
    assert agent_is_told(google, "create_event") == T.mcp_quota
    assert google.answered("create_event") == 1


@pytest.mark.usefixtures("bare_cr_prompt")
def test_a_write_google_could_not_serve_says_what_to_check(google):
    """Google answered 503. 0.2.0 told the agent the change may have been
    made; the agent now reads that Google's server is unavailable, and that
    nothing confirms whether the change was made."""
    google.then = [answer(503)]
    assert agent_is_told(google, "create_event") == T.mcp_unavailable.format(status=503) + " " + CHECK
    assert google.answered("create_event") == 1


@pytest.mark.usefixtures("bare_cr_prompt")
def test_a_write_google_refused_is_a_refusal(google):
    """Google answered 403 with its reason. 0.2.0 told the agent the change
    may have been made; the agent now reads Google's refusal."""
    google.then = [answer(403, error={"code": -32001, "message": "The caller does not have permission"})]
    assert agent_is_told(google, "create_event") == T.mcp_tool_refused.format(
        tool="create_event", status=403, detail="The caller does not have permission")
    assert google.answered("create_event") == 1


@pytest.mark.usefixtures("bare_cr_prompt")
def test_a_write_google_never_answered_says_what_to_check(google):
    """Google never answered the confirmed call. 0.2.0 told the agent the
    change may have been made; the agent now reads that Google did not
    answer, and that nothing confirms whether the change was made."""
    google.then = [no_answer]
    told = agent_is_told(google, "create_event")
    opening, closing = T.mcp_no_answer.split("{detail}")
    assert told.startswith(opening) and told.endswith(closing + " " + CHECK)
    assert google.answered("create_event") == 1


@pytest.mark.usefixtures("bare_cr_prompt")
def test_a_write_google_made_after_such_a_prompt_is_done(google):
    """The change made, as in 0.2.0."""
    out = agent_reads(google, "create_event")
    assert out["status"] == "done" and (out["after"]["id"], out["after"]["summary"]) == ("made1", "Dentist")
    assert google.made == ["create_event"]


# ── The bearer token never reaches the agent ────────────────────────────────

def test_googles_refusal_that_quotes_the_token_reaches_the_agent_without_it(google):
    """Google's reason for a refusal quotes the access token of the call.
    0.2.0 passed it on to the agent as Google wrote it; the agent now reads
    the reason with the token replaced."""
    google.then = [refusal_quoting_the_token(403)]
    assert agent_is_told(google, "create_event") == T.mcp_tool_refused.format(
        tool="create_event", status=403, detail="Token <Google access token> may not do this")


# ── An error of the sign-in carries nothing with it ─────────────────────────

class _TokenAnswer:
    """An answer of Google's token endpoint, as google-auth's transport hands it over."""

    def __init__(self, status: int, payload: dict):
        self.status, self.data, self.headers = status, json.dumps(payload).encode(), {}


def test_a_refresh_google_auth_would_not_take_reaches_the_agent_alone(google, monkeypatch):
    """Google refused the access token of a read, and the token endpoint
    answered the refresh that followed with new tokens under HTTP 201, which
    google-auth does not take: its error holds that answer, the tokens
    included. 0.2.0 raised the sign-in's error from it, so a traceback of
    the error the agent reads printed the tokens. The agent reads that the
    sign-in could not be refreshed, as before; now the sign-in's error has
    no cause and no context, and nothing in the error or its traceback holds
    a token."""
    fresh = {"access_token": "at-not-taken", "refresh_token": "rt-not-taken"}
    for token in fresh.values():
        google.world.leak_guard.remember(token)
    monkeypatch.setattr(google.world.google, "_refresh", lambda body: _TokenAnswer(
        201, {**fresh, "expires_in": 3600, "token_type": "Bearer"}))
    google.refused_reads = 1
    with pytest.raises(ToolError) as told:
        run(server.mcp.call_tool, name="list_events", arguments=CALENDAR_CALLS["list_events"])
    assert str(told.value) == "Error executing tool list_events: " + T.mcp_refresh_later.format(
        detail="the token endpoint's answer (201) could not be taken as a refreshed grant (RefreshError)")
    raised = told.value.__cause__                   # what the plugin's tool raised, from the sign-in's error
    assert type(raised) is ToolError
    signin_error = raised.__cause__
    assert type(signin_error).__name__ == "GoogleUnavailable"
    assert signin_error.__cause__ is None and signin_error.__suppress_context__
    google.world.leak_guard.check(told.value, "".join(traceback.format_exception(told.value)))
    calls = [tool for method, tool, _ in google.requests if method == "tools/call"]
    assert len(calls) == 1 and google.refused_reads == 0    # refused once; nothing sent after the refresh
