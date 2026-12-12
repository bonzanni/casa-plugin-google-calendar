"""A second Google Calendar server process holding collect.lock must not
leave this one signed out; and a process in service leaves it once its
sign-in is no longer the stored one.

Casa starts this server more than once at the same moment: a session's own
server, and a short-lived one that only lists the tools. If the loser of that
race skipped credential loading at start-up and nothing ever retried, every
Google Calendar tool would say "not authenticated" for the life of the process
while a good credential sat on disk.

The lock here is held by a REAL second process (fcntl.flock is per open file
description, and the defect is between processes), the store is the real
TokenStore, and the auth is a real CalendarAuth with only the calls that would
reach Google replaced (the `server_world` fixture).

Copied from Gmail's tests/test_busy_startup.py (7b1f1d2), adapted.
"""
import json
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

import server
from auth import SCOPES
from google_shape import annotate
from helpers import CAL, GOOGLE_URL, IDS, LATER, OP, READ_CALLS, START, STARTS, TITLES, load, run
from token_store import ACTIVE_NAME, READ_FAULT_TEXT, STAGED_NAME, SignInUnreadable

SUBJECT = OP
# What list_events returns: Google's answer, annotated.
FOUND = {**annotate(load("list_events"), CAL, OP), "content_origin": server.CONTENT_ORIGIN}
FLOW = "a" * 64
# A stage carrying every scope the plugin asks for, so reconcile_stage reaches
# its verification instead of settling the stage as a partial consent.
ALL_SCOPES = tuple(SCOPES)

_HOLDER = r"""
import fcntl, os, sys
fd = os.open(os.path.join(sys.argv[1], "collect.lock"), os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
print("held", flush=True)
sys.stdin.readline()
"""


@contextmanager
def lock_held_by_another_process(directory):
    """Yields a `release()`; the lock is held from entry until it is called
    (or the block ends)."""
    child = subprocess.Popen([sys.executable, "-c", _HOLDER, str(directory)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True)
    assert child.stdout.readline().strip() == "held"

    def release():
        if child.poll() is None:
            child.stdin.write("\n")
            child.stdin.flush()
            child.wait(timeout=10)

    try:
        yield release
    finally:
        release()


@pytest.fixture
def world(server_world):
    """A fresh server module state over a real store (conftest's `server_world`)."""
    return server_world


def _active(world, scopes=ALL_SCOPES):
    """An active credential on disk. `scopes=()` is a grant that records no
    scopes."""
    world.active(token="rt-active", scopes=scopes)


def test_a_busy_lock_at_start_up_no_longer_leaves_the_process_signed_out(world):
    """THE reproduction: another process holds the lock while this one starts,
    then lets go. The first Google Calendar call must work."""
    _active(world)
    with lock_held_by_another_process(world.dir) as release:
        world.server._startup()
        release()

    assert json.loads(run(world.server.list_events)) == FOUND
    assert world.server._authenticated is True
    assert world.refresh.calls == 1


def test_start_up_does_no_credential_work(world):
    """Casa starts a server just to list its tools; that start must not wait on
    Google, and must not take the lock a real session's server needs."""
    _active(world)
    world.server._startup()

    assert world.refresh.calls == 0
    assert world.server._authenticated is False
    # collect_lock creates its file on first use: start-up never touched it.
    assert not (world.dir / "collect.lock").exists()


def test_start_up_still_refuses_a_missing_setting(world, monkeypatch):
    monkeypatch.delenv("GOOGLE_CALENDAR_CLIENT_ID")
    with pytest.raises(SystemExit):
        world.server._startup()


def test_a_call_while_the_lock_stays_held_says_google_calendar_is_starting(world, monkeypatch):
    """Past the bounded wait the call fails, but it must not send the agent to
    sign in again, and the next call after the holder lets go must work."""
    _active(world)
    monkeypatch.setattr(world.server, "RECOVERY_WAIT_S", 0.3)
    with lock_held_by_another_process(world.dir):
        world.server._startup()
        with pytest.raises(ValueError) as caught:
            run(world.server.list_events)
    assert "still starting up" in str(caught.value)
    assert "setup_google_calendar" not in str(caught.value)

    assert json.loads(run(world.server.list_events)) == FOUND


def test_a_call_waits_for_the_other_process_to_let_go(world):
    """The holder is another process's recovery: a refresh or two. The call
    that needs the credential waits it out instead of failing."""
    import threading
    _active(world)
    with lock_held_by_another_process(world.dir) as release:
        world.server._startup()
        threading.Timer(0.3, release).start()
        assert json.loads(run(world.server.list_events)) == FOUND


def test_one_transient_refresh_failure_heals_at_the_next_call(world):
    from auth import RefreshRetryable
    _active(world)
    world.refresh.failures.append(RefreshRetryable("temporarily_unavailable"))
    world.server._startup()

    with pytest.raises(ValueError) as caught:
        run(world.server.list_events)
    assert "authorization link" not in str(caught.value)
    assert world.auth.store.load_active() is not None          # kept

    assert json.loads(run(world.server.list_events)) == FOUND
    assert world.refresh.calls == 2


def test_recovery_stops_once_the_process_is_in_service(world, monkeypatch):
    """Once in service, a call does no lock or token work: a second
    activation would swap the live client for nothing. (It reads the stored
    sign-in, the per-call check below.)"""
    _active(world)
    world.server._startup()
    run(world.server.list_events)
    calls = []
    real = world.server._flow_recover
    monkeypatch.setattr(world.server, "_flow_recover",
                        lambda *a, **k: calls.append(1) or real(*a, **k))

    run(world.server.list_events)
    run(world.server.list_events)

    assert calls == []
    assert world.refresh.calls == 1
    assert world.google_builds == 1


def test_setup_mints_nothing_while_another_process_holds_a_pending_stage(world, monkeypatch):
    """A completed sign-in waits in the staged slot and another process holds
    the lock. Nothing shows that a new sign-in is needed."""
    world.auth.store.stage("rt-staged", FLOW, time.time(), ALL_SCOPES)
    monkeypatch.setattr(world.server, "RECOVERY_WAIT_S", 0.3)
    with lock_held_by_another_process(world.dir):
        world.server._startup()
        result = json.loads(world.server.setup_google_calendar())

    assert world.mints == []
    assert result["status"] == "retry_later"
    assert result["auth_url"] is None


def test_setup_mints_nothing_when_a_pending_stage_cannot_be_verified_yet(world, monkeypatch):
    from auth import RefreshRetryable
    world.auth.store.stage("rt-staged", FLOW, time.time(), ALL_SCOPES)

    def unverifiable(refresh_token):
        raise RefreshRetryable("temporarily_unavailable")
    monkeypatch.setattr(world.auth, "refresh_and_verify", unverifiable)
    world.server._startup()

    result = json.loads(world.server.setup_google_calendar())

    assert world.mints == []
    assert result["status"] == "retry_later"
    assert world.auth.store.load_staged() is not None          # kept


def test_setup_after_a_busy_start_reports_the_credential_on_disk(world):
    _active(world)
    with lock_held_by_another_process(world.dir) as release:
        world.server._startup()
        release()

    result = json.loads(world.server.setup_google_calendar())

    assert result["status"] == "already_connected"
    assert world.mints == []
    assert world.server._authenticated is True


def test_setup_after_a_busy_start_asks_a_legacy_grant_for_the_new_permission(
        world, monkeypatch):
    """The same start with a credential that records no scopes: it is brought
    into service, and setup_google_calendar hands over one re-consent link for
    the permissions it lacks. The credential on disk is not touched."""
    deposits = []
    monkeypatch.setattr(world.server, "_deposit_link",
                        lambda slot, url, **kw: deposits.append(url) or "casa-cap-1")
    _active(world, scopes=())
    with lock_held_by_another_process(world.dir) as release:
        world.server._startup()
        release()

    result = json.loads(world.server.setup_google_calendar())

    assert result["status"] == "permissions_update_needed"
    assert result["missing_permissions"] == server._permission_names(SCOPES)
    assert world.mints == [1]
    assert deposits == [GOOGLE_URL]
    assert world.server._authenticated is True
    kept = world.auth.store.load_active()
    assert kept.refresh_token == "rt-active" and kept.scopes == ()


def test_a_crash_left_sign_in_collected_first_is_kept_as_a_notice(world, monkeypatch):
    """A previous process staged a good sign-in and died. If this process's
    first call is google_calendar_auth_collect, the outcome must be written down before
    Casa's attempt is acknowledged, as start-up recovery did, so a crash
    before the reply cannot lose it."""
    world.auth.store.stage("rt-staged", FLOW, time.time(), ALL_SCOPES)
    monkeypatch.setattr(world.auth, "refresh_and_verify", lambda rt: SUBJECT)
    world.server._startup()

    out = json.loads(world.server.google_calendar_auth_collect())

    connected = [m for m in out["messages"] if m.startswith("Google Calendar connected as")]
    assert connected == [f"Google Calendar connected as {SUBJECT}."]
    assert world.auth.store.peek_notices() == [f"Google Calendar connected as {SUBJECT}."]
    world.cb.ack.assert_called_once_with(FLOW)
    assert world.server._authenticated is True


def test_the_lock_is_taken_once_the_other_process_lets_go_within_the_wait(tmp_path):
    import threading
    from auth_flow import collect_lock
    with lock_held_by_another_process(tmp_path) as release:
        threading.Timer(0.3, release).start()
        started = time.monotonic()
        with collect_lock(tmp_path, wait=5.0) as acquired:
            waited = time.monotonic() - started
    assert acquired is True
    assert 0.25 <= waited < 5.0


def test_without_a_wait_the_lock_is_tried_once(tmp_path):
    from auth_flow import collect_lock
    with lock_held_by_another_process(tmp_path):
        started = time.monotonic()
        with collect_lock(tmp_path) as acquired:
            waited = time.monotonic() - started
    assert acquired is False
    assert waited < 0.1


def test_a_wait_gives_up_while_the_other_process_still_holds_the_lock(tmp_path):
    from auth_flow import collect_lock
    with lock_held_by_another_process(tmp_path):
        started = time.monotonic()
        with collect_lock(tmp_path, wait=0.3) as acquired:
            waited = time.monotonic() - started
    assert acquired is False
    assert 0.3 <= waited < 1.0


def test_setup_mints_nothing_while_a_newer_sign_in_waits_behind_a_revoked_one(world, monkeypatch):
    """Recovery brings the old credential into service, but the completed
    sign-in waiting in the staged slot cannot be confirmed yet. The old one
    then turns out to be revoked. The waiting sign-in may well be good, so
    nothing shows that another is needed."""
    from auth import RefreshRetryable, RefreshTerminal
    _active(world)
    world.auth.store.stage("rt-staged", "b" * 64, time.time(), ALL_SCOPES)

    def unverifiable(refresh_token):
        raise RefreshRetryable("temporarily_unavailable")

    def revoked(refresh_token, scopes=()):
        raise RefreshTerminal("invalid_grant")
    monkeypatch.setattr(world.auth, "refresh_and_verify", unverifiable)
    monkeypatch.setattr(world.auth, "probe_refresh", revoked)
    world.server._startup()

    first = json.loads(world.server.setup_google_calendar())
    # The process is in service now, so a retry runs no recovery at all: the
    # waiting sign-in must still hold minting back.
    second = json.loads(world.server.setup_google_calendar())

    assert world.server._authenticated is True
    assert world.mints == []
    assert [first["status"], second["status"]] == ["retry_later", "retry_later"]
    assert "google_calendar_auth_collect" in second["instructions"]
    assert world.auth.store.load_staged() is not None          # kept


def test_a_tool_call_first_then_setup_still_mints_nothing_behind_a_waiting_sign_in(
        world, monkeypatch):
    from auth import RefreshRetryable, RefreshTerminal
    _active(world)
    world.auth.store.stage("rt-staged", "b" * 64, time.time(), ALL_SCOPES)

    def unverifiable(refresh_token):
        raise RefreshRetryable("temporarily_unavailable")

    def revoked(refresh_token, scopes=()):
        raise RefreshTerminal("invalid_grant")
    monkeypatch.setattr(world.auth, "refresh_and_verify", unverifiable)
    monkeypatch.setattr(world.auth, "probe_refresh", revoked)
    world.server._startup()

    run(world.server.list_events)
    result = json.loads(world.server.setup_google_calendar())

    assert world.mints == []
    assert result["status"] == "retry_later"


@pytest.mark.parametrize("owner", [{"address": "jo@example.org", "client": "client-id"},
                                   {"address": OP, "client": "client-old"}], ids=["address", "client"])
def test_setup_mints_while_only_another_sessions_sign_in_waits(world, monkeypatch, owner):
    """A sign-in staged by another session (an old one, after the address or
    the OAuth client changed, or the old one's after a rotation) is that
    session's to settle: this one neither verifies it nor waits for it."""
    from auth import RefreshRetryable
    world.auth.store.stage("rt-jo", "b" * 64, time.time(), ALL_SCOPES)
    path = world.dir / STAGED_NAME
    path.write_text(json.dumps(dict(json.loads(path.read_text()), owner=owner)))
    verified = []

    def unverifiable(refresh_token):
        verified.append(refresh_token)
        raise RefreshRetryable("temporarily_unavailable")
    monkeypatch.setattr(world.auth, "refresh_and_verify", unverifiable)
    world.server._startup()

    result = json.loads(world.server.setup_google_calendar())

    assert world.mints == [1] and verified == [] and result.get("status") != "retry_later"
    assert world.auth.store.load_staged().refresh_token == "rt-jo"          # left for its own process


def test_setup_leaves_a_sign_in_from_another_client_alone_and_says_why(world, monkeypatch):
    """A session started before the OAuth client changed: the stored sign-in
    was made with the new client, which this session does not have."""
    _active(world)
    path = world.dir / ACTIVE_NAME
    path.write_text(json.dumps(dict(json.loads(path.read_text()), owner={"address": OP, "client": "client-new"})))
    before = path.read_text()
    world.server._startup()

    result = json.loads(world.server.setup_google_calendar())

    assert world.refresh.calls == 0 and path.read_text() == before          # not refreshed, not touched
    assert "belongs to a session with a different" in result["instructions"] and world.mints == [1]
    with pytest.raises(ValueError, match="belongs to a session with a different"):
        run(world.server.list_events)


def test_a_tool_call_behind_an_unconfirmed_sign_in_does_not_ask_for_a_new_one(
        world, monkeypatch):
    from auth import RefreshRetryable
    world.auth.store.stage("rt-staged", FLOW, time.time(), ALL_SCOPES)

    def unverifiable(refresh_token):
        raise RefreshRetryable("temporarily_unavailable")
    monkeypatch.setattr(world.auth, "refresh_and_verify", unverifiable)
    world.server._startup()

    with pytest.raises(ValueError) as caught:
        run(world.server.list_events)

    assert "authorization link" not in str(caught.value)
    assert "waiting to be confirmed" in str(caught.value)
    world.cb.ack.assert_not_called()
    assert world.auth.store.load_staged() is not None


def test_setup_mints_nothing_when_recovery_fails_before_it_can_tell(world, monkeypatch):
    def broken(auth, cb, wait=0.0):
        raise OSError("read-only file system")
    monkeypatch.setattr(world.server, "_flow_recover", broken)
    world.server._startup()

    result = json.loads(world.server.setup_google_calendar())

    assert world.mints == []
    assert result["status"] == "retry_later"


def test_a_settled_stage_left_beside_its_own_credential_blocks_nothing(world, monkeypatch):
    """A stage whose flow is already the active credential's was promoted;
    only its file is left. It is not a sign-in waiting for anything."""
    from token_store import Credential
    world.auth.store.stage("rt-active", FLOW, time.time(), ALL_SCOPES)
    world.auth.store.write_active(Credential(
        refresh_token="rt-active", flow=FLOW, generation=1.0, account=SUBJECT,
        scopes=ALL_SCOPES, epoch=world.auth.store.epoch()))
    monkeypatch.setattr(world.server, "_flow_recover", lambda a, c, wait=0.0: "none")
    monkeypatch.setattr(world.auth, "probe_refresh", lambda rt, scopes=(): None)
    world.server._startup()

    result = json.loads(world.server.setup_google_calendar())

    assert result["status"] == "already_connected"
    assert world.mints == []


def test_setup_mints_nothing_while_another_process_may_be_finishing_a_sign_in(
        world, monkeypatch):
    """Nothing on disk yet, but another process holds the lock: it may be
    exchanging a code it collected and about to promote it. A link minted
    now could be a second sign-in for the operator to complete."""
    monkeypatch.setattr(world.server, "RECOVERY_WAIT_S", 0.3)
    with lock_held_by_another_process(world.dir):
        world.server._startup()
        result = json.loads(world.server.setup_google_calendar())

    assert world.mints == []
    assert result["status"] == "retry_later"
    assert "another Google Calendar process" in result["instructions"]


# ── The per-call check: a process in service follows the stored sign-in ────

PER_CALL = {**READ_CALLS,       # each tool that reaches Google, with valid arguments
    "create_event": dict(title="Dentist", start=START, end=LATER), "update_event": dict(eventId=IDS["timed"], change_title="Dentist"),
    "delete_event": dict(eventId=IDS["timed"]),
    "send_invitation": dict(action=server.A_SEND, title="Budget review", start=START, end=LATER, guests=["jo@example.org"]),
    "change_meeting": dict(action=server.A_CHANGE, eventId=IDS["timed"], current_title=TITLES["timed"], current_start=STARTS["timed"],
                           current_guests=[], change_title="Dentist"),
    "cancel_meeting": dict(action=server.A_CANCEL, eventId=IDS["timed"], current_title=TITLES["timed"], current_start=STARTS["timed"],
                           current_guests=[]),
    "respond_to_event": dict(response="accept", eventId=IDS["invitation"], current_title=TITLES["invitation"],
                             current_start=STARTS["invitation"], current_organiser="jo@example.org"),
    "block_time": dict(action=server.A_BLOCK, kind="Focus time", start=START, end=LATER)}


@pytest.mark.parametrize("tool", list(PER_CALL))
def test_a_server_leaves_service_once_its_sign_in_is_no_longer_stored(server_world, tool):
    server_world.warm()
    server_world.auth.store.bump_epoch()
    with pytest.raises(ValueError, match="Run setup_google_calendar"):
        run(getattr(server, tool), **PER_CALL[tool])
    assert server_world.google.calls == [] and server._authenticated is False and server._google is None


def test_a_server_moves_to_the_sign_in_that_replaced_its_own(server_world):
    server_world.warm()
    server._calendar_list = (time.monotonic(), {}, {"shared@example.org": "owner"})
    server_world.active(token="rt-2")
    run(server.list_events)
    assert server._authenticated and server._auth.active_token == "rt-2"
    assert server._calendar_list is None or "shared@example.org" not in server._calendar_list[2]   # the old account's role is gone


def test_the_per_call_check_stops_on_an_unreadable_sign_in_file(server_world, monkeypatch):
    server_world.warm()
    monkeypatch.setattr(server_world.auth.store, "load_active", Mock(side_effect=SignInUnreadable(READ_FAULT_TEXT)))
    with pytest.raises(SignInUnreadable):
        run(server.list_events)
    assert server_world.google.calls == []


def test_a_tool_says_try_again_when_recovery_failed(server_world, monkeypatch):
    monkeypatch.setattr(server, "_flow_recover", lambda *a, **k: "error")
    with pytest.raises(ValueError, match="could not check its stored sign-in"):
        run(server.list_events)


def test_setup_and_collect_stop_on_an_unreadable_sign_in_file(server_world, monkeypatch):   # Review Focus 2
    server_world.active()
    real = Path.read_text

    def refuse(self, *a, **k):
        if self.name == ACTIVE_NAME:
            raise PermissionError(13, "Permission denied")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", refuse)
    for tool in (server.setup_google_calendar, server.google_calendar_auth_collect):
        with pytest.raises(SignInUnreadable) as info:
            tool()
        assert str(info.value) == READ_FAULT_TEXT
    assert server_world.mints == [] and not server_world.cb.ack.called
