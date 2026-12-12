"""What 0.2.0 does differently from 0.1.1, one test for each change.

0.2.0 takes its sign-in from the shared library. Most of it works as
before; these are the places where the user or the agent sees something
else. Each test runs the server's own tools over the real sign-in code and
says, in its docstring, what 0.1.1 did in the same situation.
"""
import json

import pytest

import server
from casa_google_signin import NotConnected, SignInUnreadable
from casa_google_signin import service as signin_service
from casa_google_signin.testing import Owner, collect_lock
from helpers import OP, run
from signin_config import CONFIG
from test_server import CALENDAR_CALLS

T = CONFIG.texts
JO = "jo@example.org"
OTHER = "b@example.com"
LOCK_WAIT_S = signin_service.RECOVERY_WAIT_S          # read before any test shortens it
CHECK_WITH_SETUP = "Run setup_google_calendar to check the connection: it says whether another sign-in is needed."


@pytest.fixture
def world(server_world):
    """The sign-in world the server runs in (see conftest's `ServerWorld`)."""
    return server_world.world


@pytest.fixture
def short_wait(monkeypatch):
    """A lock held elsewhere is given up on at once, not after 20 seconds."""
    monkeypatch.setattr(signin_service, "RECOVERY_WAIT_S", 0.05)


def _setup() -> dict:
    return json.loads(server.setup_google_calendar())


def _collect() -> dict:
    return json.loads(server.google_calendar_auth_collect())


def _nothing_made(world) -> bool:
    """No link was made at Casa, and none reached the user's chat."""
    return world.casa.mints == [] and world.casa.broker.deposits == []


def _refreshed(world) -> list[str]:
    return [token for token, _client in world.google.refreshes]


# ── Setup decides once more under the lock before it makes a link ────────────

def test_setup_makes_no_link_over_a_sign_in_another_session_completed_meanwhile(server_world, world):
    """Setup reads that nothing is stored and decides on a link. Before it
    has the lock, another session completes a sign-in. 0.1.1 made the link
    all the same: a second sign-in for the user to complete, over a working
    one. Now setup reads again under the lock and answers for what is there."""
    server_world.other_process()                    # from here on `world.connect` is its doing
    # The server's second try for the lock is the one before the link (the
    # first is its check's recovery).
    with world.interleave("lock", lambda: world.connect("rt-theirs"), nth=2):
        result = _setup()

    assert result == {"auth_url": None, "status": "already_connected", "account": OP,
                      "instructions": T.setup_already_connected.format(account=OP)}
    assert _nothing_made(world)
    assert server_world.auth.active_refresh_token == "rt-theirs"
    assert "events" in json.loads(run(server.list_events))


def test_setup_answers_retry_later_while_another_session_holds_the_lock_before_the_link(
        server_world, world, short_wait):
    """The stored sign-in is dead, so a link is due, and another session
    holds the sign-in lock for the whole wait (20 seconds). 0.1.1 made the
    link without the lock; now nothing is made and the answer says to try
    again."""
    assert LOCK_WAIT_S == 20.0
    server_world.warm()
    world.google.kill("rt-1")
    with collect_lock(world.dir) as held:
        result = _setup()

    assert held and result == {"auth_url": None, "status": "retry_later", "instructions": T.busy}
    assert _nothing_made(world)


def test_setup_does_not_say_connected_for_a_sign_in_erased_while_google_was_asked(server_world, world):
    """Setup reads the stored sign-in and asks Google about it; before the
    answer, the user erases everything from another session. Google still
    honours the erased grant, so 0.1.1 answered `already_connected` for a
    sign-in that was gone. Now the answer is the one for an empty store: a
    link, of the new epoch."""
    server_world.warm()
    other = server_world.other_process()

    def the_erase():
        assert world.erase(auth=other)["erasure"] == "complete"
    with world.interleave("refresh", the_erase):
        result = _setup()

    assert result == {"auth_url": "casa-cap-%032x" % 1, "redirect_uri": world.casa.redirect_uri,
                      "instructions": T.link_instructions}
    (_state, meta), = world.casa.mints
    assert meta["epoch"] == 1 and "rt-1" not in world.held()
    with pytest.raises(NotConnected):                       # and no call is served by the erased grant
        run(server.list_events)
    assert server_world.mcp.calls == [] and not server_world.auth.in_service


def test_a_refresh_google_refuses_for_its_scopes_names_only_what_the_grant_lacks(server_world, world):
    """Google answers `invalid_scope` to the refresh of a sign-in that
    records every permission. It does not say which one it refused. 0.1.1
    then listed all six as missing and left Google's answer out; now nothing
    is named that the recorded grant does not lack, and Google's answer is
    quoted."""
    server_world.warm()
    world.google.grants["rt-1"].scopes = CONFIG.scopes[:-1]         # what Google holds for it now

    result = _setup()

    detail = "the token endpoint answered 400: invalid_scope — Bad Request"
    assert result["status"] == "permissions_update_needed" and result["missing_permissions"] == []
    assert result["instructions"] == (
        f"{T.setup_scope_refused.format(detail=detail, named='')} {T.link_instructions}")
    assert "invalid_scope" in result["instructions"] and "calendar.events" not in result["instructions"]
    assert len(world.casa.broker.deposits) == 1
    assert world.raw("active")["refresh_token"] == "rt-1"           # kept


def test_a_recorded_grant_that_lacks_a_permission_has_it_named(server_world, world):
    world.active("rt-1", scopes=CONFIG.scopes[:-1])
    world.google.grants["rt-1"].scopes = CONFIG.scopes[:-2]
    result = _setup()
    assert result["status"] == "permissions_update_needed"
    assert result["missing_permissions"] == ["userinfo.email"]
    assert "re-consent is needed to renew access (userinfo.email)." in result["instructions"]


# ── Another session's sign-in ────────────────────────────────────────────────

@pytest.mark.parametrize("tool", list(CALENDAR_CALLS))
def test_every_calendar_tool_names_a_sign_in_made_for_another_address(server_world, world, tool):
    """The stored sign-in was made by a session configured for another
    address. 0.1.1 said "not authenticated" and sent the agent to sign in;
    now every tool says whose sign-in it is and what to do."""
    world.active("rt-theirs", owner=Owner(OTHER, world.client))
    with pytest.raises(NotConnected) as refused:
        run(getattr(server, tool), **CALENDAR_CALLS[tool])
    assert str(refused.value) == T.other_session_address.format(address=OTHER, configured=OP)
    assert OTHER in str(refused.value) and "not authenticated" not in str(refused.value)
    assert server_world.mcp.calls == [] and _refreshed(world) == []


def test_a_sign_in_made_with_another_oauth_client_is_named_by_its_client(server_world, world):
    world.active("rt-theirs", owner=Owner(OP, "client-other"))
    with pytest.raises(NotConnected) as refused:
        run(server.list_events)
    assert str(refused.value) == T.other_session_client
    assert "GOOGLE_CALENDAR_CLIENT_ID" in str(refused.value) and OP not in str(refused.value)


def test_setup_names_another_addresss_sign_in_and_no_longer_says_which_account_it_replaces(
        server_world, world):
    """0.1.1 handed over a link with a `replaces_account` key and the
    sentence "Signing in replaces the current connection of ...". The key
    and the sentence are gone: the answer names the other session's sign-in
    in the same words the tools use."""
    world.active("rt-theirs", owner=Owner(OTHER, world.client))
    result = _setup()
    said = T.other_session_address.format(address=OTHER, configured=OP)
    assert result == {"auth_url": "casa-cap-%032x" % 1, "redirect_uri": world.casa.redirect_uri,
                      "status": "reauthorization_needed",
                      "instructions": f"{said} {T.link_instructions}"}
    assert "replaces_account" not in result and "replaces the current connection" not in result["instructions"]
    assert _refreshed(world) == []


# ── A new consent made in another session ────────────────────────────────────

def test_a_new_consent_made_in_another_session_is_taken_over_in_place(server_world, world):
    """The server is serving; the user signs in again from another session
    of the same configuration. 0.1.1 left service at the next call and
    recovered like a fresh process (the Google client built again); now the
    server moves to the new sign-in where it stands."""
    server_world.warm()
    server_world.other_process()
    assert world.connect("rt-2")["promoted"]

    assert "events" in json.loads(run(server.list_events))
    assert server_world.auth.active_refresh_token == "rt-2"
    assert server_world.left == 0 and server_world.mcp_builds == 1


@pytest.mark.parametrize("in_the_way", ["the lock is busy", "Google cannot be reached"])
def test_the_old_grant_keeps_serving_while_the_new_one_cannot_be_taken_over(server_world, world, in_the_way):
    """The same new consent, at a moment the server cannot take it over:
    another process holds the sign-in lock, or Google cannot be reached for
    the new grant. 0.1.1 dropped its grant first and then failed the call
    ("still starting up", or "Google did not confirm it just now"). Now the
    call is served on the grant in service, which is of the same epoch, and
    a later call takes the new one over."""
    server_world.warm()
    server_world.other_process()
    assert world.connect("rt-2")["promoted"]

    if in_the_way == "the lock is busy":
        with collect_lock(world.dir) as held:
            assert "events" in json.loads(run(server.list_events))
        assert held
    else:
        world.google.unreachable("rt-2")
        assert "events" in json.loads(run(server.list_events))
        world.google.unreachable("rt-2", down=False)
    assert server_world.auth.active_refresh_token == "rt-1" and server_world.left == 0

    run(server.list_events)
    assert server_world.auth.active_refresh_token == "rt-2" and server_world.left == 0


# ── A sign-in file that cannot be read for a moment ──────────────────────────

def test_a_read_fault_on_the_stored_sign_in_does_not_stop_a_server_in_service(server_world, world):
    """0.1.1 stopped every call with the read-fault sentence while
    `oauth_token.json` could not be read. A server in service has just seen
    that its epoch is the stored one, so it goes on serving."""
    server_world.warm()
    with world.unreadable("active"):
        assert "events" in json.loads(run(server.list_events))
    assert server_world.left == 0 and _refreshed(world) == ["rt-1"]


def test_a_read_fault_on_the_epoch_fails_that_call_only(server_world, world):
    """The epoch is what an erase raises, so a call that cannot read it is
    not served: it could be on an erased grant. The grant stays in memory,
    and the next call, which can read the epoch, is served without a new
    sign-in or a refresh."""
    server_world.warm()
    with world.unreadable("epoch"):
        with pytest.raises(SignInUnreadable) as fault:
            run(server.list_events)
    assert str(fault.value) == T.read_fault and server_world.mcp.calls == []
    assert server_world.auth.in_service and server_world.left == 0

    assert "events" in json.loads(run(server.list_events))
    assert _refreshed(world) == ["rt-1"] and world.casa.mints == []


# ── What a collect says ──────────────────────────────────────────────────────

def test_a_rejected_sign_in_says_why_and_points_at_setup_to_check_the_connection(server_world, world):
    """The user signed in with another Google account. 0.1.1 ended its
    sentence "Run setup_google_calendar and sign in with the configured
    account", also when an earlier sign-in was still working. Now it says
    why this attempt was not connected and sends the agent to setup, which
    says whether another sign-in is needed at all."""
    server_world.warm()
    world.attempt("rt-jo", account=JO)

    out = _collect()

    assert out == {"status": "ok", "promoted": False,
                   "messages": [T.wrong_account.format(account=JO, configured=OP)]}
    assert out["messages"][0] == (
        f"That sign-in was made by {JO}, but this plugin was configured for {OP} when it was "
        f"checked, so it was not connected. {CHECK_WITH_SETUP}")
    assert "rt-jo" not in world.held() and world.google.works("rt-jo")      # deleted here, not revoked
    assert "events" in json.loads(run(server.list_events))                  # the earlier sign-in still serves
    assert server_world.auth.active_refresh_token == "rt-1"


def test_a_link_casa_has_no_mint_time_for_is_not_connected(server_world, world):
    """0.1.1 stored such a sign-in as the oldest there could be (generation
    0.0), so any older link looked newer and could replace it. Now it is
    never stored: the link is settled at Casa and the collect says why.
    (Casa gives every link a plugin made its mint time.)"""
    h = world.attempt("rt-undated", minted_ts=None)

    out = _collect()

    assert out == {"status": "ok", "promoted": False, "messages": [T.no_mint_time]}
    assert T.no_mint_time == ("That Google Calendar sign-in could not be completed: Casa did not record "
                              f"when its link was made. {CHECK_WITH_SETUP}")
    assert world.casa.acked == [h] and world.google.exchanges == []
    assert "rt-undated" not in world.held() and not server_world.auth.in_service


@pytest.mark.parametrize("then", ["Google ended the sign-in", "another session replaced it"])
def test_a_connected_notice_is_not_relayed_once_its_sign_in_is_no_longer_the_stored_one(
        server_world, world, then):
    """A sign-in a stopped process left half done is finished by the next
    call's recovery, which queues "connected as ..." for the next collect.
    Before that collect the sign-in stops being the stored one. 0.1.1
    relayed the notice all the same: "connected", with nothing connected."""
    world.stage("rt-staged")
    run(server.list_events)                                 # the recovery connects it and queues the notice
    assert server_world.auth.active_refresh_token == "rt-staged"
    assert T.connected.format(account=OP) in json.dumps(world.raw("notices"))

    if then == "Google ended the sign-in":
        world.google.kill("rt-staged")
        server_world.restart()                              # its recovery removes the dead sign-in
        with pytest.raises(NotConnected):
            run(server.list_events)
        assert "rt-staged" not in world.held()
    else:
        server_world.other_process(address=OTHER)
        assert world.connect("rt-theirs")["promoted"]

    out = _collect()
    assert T.connected.format(account=OP) not in out["messages"]
    assert not any("connected as" in message for message in out["messages"])


def test_a_connected_notice_is_relayed_while_its_sign_in_is_the_stored_one(server_world, world):
    """The other side of the test above: the notice is still relayed."""
    world.stage("rt-staged")
    run(server.list_events)
    assert _collect()["messages"] == [T.connected.format(account=OP)]


# ── The runtime could not be built ───────────────────────────────────────────

def test_a_sign_in_whose_runtime_cannot_be_built_is_not_left_in_memory(server_world, world, monkeypatch):
    """The Google client cannot be built when the stored sign-in comes into
    service. 0.1.1 answered the same, but kept the grant in memory as the
    one in use. Now the process is out of service with no grant, the
    server's own hook to leave service has run, it says so, and it serves
    again once the client can be built."""
    world.active("rt-1")

    def broken(**kwargs):
        raise RuntimeError("runtime not built")
    monkeypatch.setattr(server._signin, "google_mcp", broken)

    with pytest.raises(NotConnected) as refused:
        run(server.list_events)
    assert str(refused.value) == T.require_kept.format(account=OP)
    auth = server_world.auth
    assert not auth.in_service and auth.active_refresh_token is None and auth.credentials is None
    assert server._google is None and server._calendar_list is None
    assert server_world.left == 1                   # the failed activation was followed by the server's _on_leave
    result = _setup()
    assert result == {"auth_url": None, "status": "unavailable", "account": OP,
                      "instructions": T.setup_not_in_service.format(
                          account=OP, detail="the on_activate hook raised RuntimeError")}
    assert not auth.in_service and auth.active_refresh_token is None and _nothing_made(world)
    assert world.raw("active")["refresh_token"] == "rt-1"               # the sign-in itself is kept

    monkeypatch.setattr(server._signin, "google_mcp", server_world._build)
    assert "events" in json.loads(run(server.list_events))
    assert auth.in_service and auth.active_refresh_token == "rt-1"


# ── An erase where there is nothing ──────────────────────────────────────────

@pytest.mark.parametrize("tool", ["erase_google_calendar", "erase_google_calendar_data"])
def test_erasing_a_data_directory_that_does_not_exist_is_complete_and_creates_nothing(
        server_world, world, tool):
    """0.1.1 made the directory and its lock file in order to erase it."""
    assert not world.dir.exists()
    out = json.loads(getattr(server, tool)())
    assert out == {"erasure": "complete", "report": T.nothing_held}
    assert T.nothing_held == "Google Calendar held no data here."
    assert not world.dir.exists()
