"""The sign-in tools and the process state they decide from: recovery,
setup_google_calendar's answers and google_calendar_auth_collect, with the
process state each test sets up. Copied from Gmail's tests/test_server.py
(7b1f1d2), adapted."""
import inspect
import json
import time
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

import erasure
from auth import SCOPES
from auth_flow import collect_lock
from helpers import GOOGLE_URL, REDIRECT_URI, _assert_handed_over, _Broker, run
from token_store import ACTIVE_NAME, READ_FAULT_TEXT, SignInUnreadable


@pytest.fixture(autouse=True)
def no_credential_recovery(monkeypatch):
    """These tests drive the tools and setup_google_calendar's decisions with the
    process state each one sets up; credential recovery itself, which runs
    first when the process is not in service, and the staged-slot check that
    holds minting back are exercised against a real store and a real second
    process in test_busy_startup.py."""
    import server
    monkeypatch.setattr(server, "_flow_recover", lambda auth, cb, wait=0.0: "none")
    monkeypatch.setattr(server, "_sign_in_waiting", lambda: False)


@pytest.fixture(autouse=True)
def broker(monkeypatch):
    import server
    b = _Broker()
    monkeypatch.setattr(server, "_deposit_link", b)
    return b


def test_unauthenticated_tools_raise(monkeypatch):
    import server
    monkeypatch.setattr(server, "_authenticated", False)

    with pytest.raises(ValueError, match="not authenticated"):
        run(server.list_events)


def test_setup_google_calendar_is_the_only_minter():
    """Under casa's result contract a non-setup tool has no way to hand a
    sign-in link to the operator, so there is no direct-request minter and
    connect/reconnect goes through setup_google_calendar."""
    import server
    assert not hasattr(server, "google_calendar_auth_start")
    with pytest.raises(ValueError, match="Run setup_google_calendar"):
        server._require_auth()


def test_google_calendar_auth_collect_reports_and_rebuilds_clients(monkeypatch, tmp_path):
    """The rebuild is wired to activate(), so it must have happened by the time
    the tool returns — and it must be driven by the activation, not bolted on
    afterwards (which would build the Google client twice)."""
    import server
    from auth import CalendarAuth
    from token_store import Credential

    auth = CalendarAuth(str(tmp_path))           # a fresh one: the activation below stays in this test
    auth.on_activate = server._rebuild_runtime
    monkeypatch.setattr(server, "_auth", auth)
    monkeypatch.setattr(server, "GoogleMcp", MagicMock())
    monkeypatch.setattr(server, "_google", None)
    monkeypatch.setattr(server, "_authenticated", False)

    def fake_collect(auth, cb):
        # What a real promotion does, and the only thing that does it.
        auth.activate(Credential(refresh_token="rt", flow="a" * 64,
                                 generation=1.0, account="a@b.c"))
        return {"status": "ok", "promoted": True,
                "messages": ["Google Calendar connected as a@b.c."]}
    monkeypatch.setattr(server, "_flow_collect", fake_collect)

    result = json.loads(server.google_calendar_auth_collect())

    assert result["status"] == "ok"
    assert result["messages"] == ["Google Calendar connected as a@b.c."]
    assert server._authenticated is True
    assert server._google is not None
    assert server.GoogleMcp.call_count == 1          # built exactly once


def test_recovery_logs_its_outcome(monkeypatch, capsys):
    """Silent recovery is how the lost-outcome bug went unnoticed."""
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    monkeypatch.setattr(server, "_flow_recover", lambda auth, cb, wait=0.0: "settled")

    assert server._recover() == "settled"

    assert "settled" in capsys.readouterr().err


def test_a_recovery_that_raises_is_logged_and_reported_as_an_error(monkeypatch, capsys):
    import server
    monkeypatch.setattr(server, "_authenticated", False)

    def broken(auth, cb, wait=0.0):
        raise OSError("read-only file system")
    monkeypatch.setattr(server, "_flow_recover", broken)

    assert server._recover() == "error"
    assert "read-only file system" in capsys.readouterr().err


def test_the_runtime_rebuild_is_wired_to_activation(monkeypatch):
    """auth.py must not learn what the Google client is; server.py must not
    rebuild after the fact. The hook is the seam."""
    import server
    assert server._auth.on_activate is server._rebuild_runtime


def test_a_minted_link_is_deposited_with_the_label_and_caption(monkeypatch, broker):
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch)
    monkeypatch.setattr(server, "_flow_start", _minting_start([]))
    result = json.loads(server.setup_google_calendar())
    assert broker.deposits == [("auth_url", GOOGLE_URL, server.LINK_LABEL,
                                server.LINK_CAPTION)]
    _assert_handed_over(result)
    assert sorted(result) == ["auth_url", "instructions", "redirect_uri"]


def test_a_refused_deposit_is_a_no_link_result_that_says_so(monkeypatch, broker):
    """No reference, so `auth_url` is null (Casa >= 0.319.0 passes that on);
    the state stays outstanding in Casa's spool, and the instructions say the
    link never left rather than pointing at an earlier message."""
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch)
    monkeypatch.setattr(server, "_flow_start", _minting_start([]))
    broker.refuse = "bad_link"
    result = json.loads(server.setup_google_calendar())
    assert result["auth_url"] is None
    assert result["status"] == "link_not_handed_over"
    assert "bad_link" in result["instructions"]
    assert "Casa did not accept it (bad_link)" in result["instructions"]
    assert result["redirect_uri"].endswith("/callback/plg-google-calendar--oauth")
    assert "accounts.google.com" not in json.dumps(result)


def test_a_refused_deposit_on_a_revoked_connection_still_says_it_needs_authorizing(
        monkeypatch, broker):
    import server
    from auth import RefreshTerminal
    _connected_auth(monkeypatch, RefreshTerminal("invalid_grant: revoked"))
    _spool(monkeypatch)
    monkeypatch.setattr(server, "_flow_start", _minting_start([]))
    broker.refuse = "no_identity"
    result = json.loads(server.setup_google_calendar())
    assert result["auth_url"] is None
    assert result["status"] == "link_not_handed_over"
    assert "invalid_grant" in result["instructions"]
    assert "no_identity" in result["instructions"]


@pytest.mark.parametrize("scenario", ["mint", "reauthorize"])
def test_the_link_text_never_claims_the_link_arrived(monkeypatch, scenario):
    """Casa's receipt (`casa_delivery`) is the only claim that a link reached
    the user; setup_google_calendar cannot know, so its words claim nothing."""
    import server
    from auth import RefreshTerminal
    if scenario == "reauthorize":
        _connected_auth(monkeypatch, RefreshTerminal("invalid_grant: revoked"))
    else:
        monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch)
    monkeypatch.setattr(server, "_flow_start", lambda auth, cb: {
        "auth_url": GOOGLE_URL,
        "redirect_uri": REDIRECT_URI,
        "instructions": _REAL_START_INSTRUCTIONS()})
    text = json.loads(server.setup_google_calendar())["instructions"].lower()
    assert "handed to casa" in text
    for claim in ("was sent", "been sent", "sent to", "was delivered",
                  "been delivered", "in your chat", "posted", "below",
                  "earlier message", "here is"):
        assert claim not in text, (scenario, claim)


def _REAL_START_INSTRUCTIONS():
    """The instructions `auth_flow.start` really produces."""
    import auth_flow
    cb = MagicMock()
    cb.resolve.return_value = MagicMock(redirect_uri="https://casa.example.com/cb")
    auth = MagicMock()
    auth.build_auth_url.return_value = GOOGLE_URL
    return auth_flow.start(auth, cb)["instructions"]


def test_the_setup_tool_exists_and_is_argument_free():
    """Casa's composed instruction says "Call it with no arguments"
    (plugin_setup_episodes._compose), so a required parameter would strand it."""
    import server
    assert inspect.signature(server.setup_google_calendar).parameters == {}


def _spool(monkeypatch, *attempts):
    """Install a stub casa spool exposing `attempts`.

    Every setup_google_calendar test that may mint needs one: the real `_cb`
    points at /data/callbacks and would raise CallbackUnavailable.
    """
    import server
    cb = MagicMock()
    cb.attempts.return_value = list(attempts)
    cb.resolve.return_value = MagicMock(redirect_uri=REDIRECT_URI)
    monkeypatch.setattr(server, "_cb", cb)
    return cb


def _awaiting(minted_ts, state_hash="b" * 64):
    """An `awaiting_redirect` attempt record, shaped as casa's
    callback_attempts.new_attempt builds one."""
    return {"v": 1, "state_hash": state_hash, "minted_ts": minted_ts,
            "status": "awaiting_redirect", "outcome": None, "claimed": False,
            "meta": {"kind": "google-calendar-oauth", "v": 1, "epoch": 0}}


def _minting_start(calls):
    def fake_start(auth, cb):
        calls.append((auth, cb))
        return {"auth_url": GOOGLE_URL,
                "redirect_uri": REDIRECT_URI,
                "instructions": "open it"}
    return fake_start


def test_setup_google_calendar_mints_a_flow_when_not_connected(monkeypatch):
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_google_calendar())

    assert len(calls) == 1                      # the flow really was minted
    _assert_handed_over(result)
    assert result["redirect_uri"].endswith("/callback/plg-google-calendar--oauth")


def test_setup_google_calendar_is_idempotent_when_already_connected(monkeypatch):
    """Casa's authoring doctrine requires idempotence and casa may re-dispatch.
    A second run must not mint a second flow or re-authorize."""
    import server
    from token_store import Credential

    mock_auth = MagicMock()
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_token = "rt"           # the stored credential's: the per-call check keeps it in service
    mock_auth.store.load_active.return_value = Credential(
        refresh_token="rt", flow="a" * 64, generation=1.0,
        account="user@example.com", scopes=tuple(SCOPES))
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    _spool(monkeypatch)

    def must_not_mint(auth, cb):
        raise AssertionError("setup_google_calendar minted a flow while already connected")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "already_connected"
    assert result["auth_url"] is None           # no link: Casa passes it unchanged
    assert result["account"] == "user@example.com"
    # The claim is checked, not assumed: a live connection is one that refreshes.
    mock_auth.probe_refresh.assert_called_once_with("rt", tuple(SCOPES))
    # A runtime already in service is left alone. Re-activating would drop the
    # live access token, which then has to be fetched again, and would run the
    # on_activate hook a second time, for nothing.
    mock_auth.activate.assert_not_called()


# ── Fix 3: "already connected" must mean the credential still works ────────

def _connected_auth(monkeypatch, probe_error=None):
    import server
    from token_store import Credential
    mock_auth = MagicMock()
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_token = "rt"           # the stored credential's: the per-call check keeps it in service
    mock_auth.store.load_active.return_value = Credential(
        refresh_token="rt", flow="a" * 64, generation=1.0,
        account="user@example.com", scopes=tuple(SCOPES))
    if probe_error is not None:
        mock_auth.probe_refresh.side_effect = probe_error
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    return mock_auth


def test_setup_google_calendar_mints_a_recovery_link_when_the_stored_token_is_revoked(monkeypatch):
    """A revocation leaves the stored credential, its account and its token as
    they were, so `_authenticated` stays true and the per-call check keeps the
    process in service — deciding from that would report `already_connected`
    and mint nothing at the exact moment Google Calendar is failing and the
    operator (who did not ask for this call) needs a link."""
    import server
    from auth import RefreshTerminal

    mock_auth = _connected_auth(
        monkeypatch, RefreshTerminal("invalid_grant: Token has been expired or revoked."))
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_google_calendar())

    assert result.get("status") != "already_connected"
    assert len(calls) == 1, "a revoked credential produced no recovery link"
    _assert_handed_over(result)
    assert result["status"] == "reauthorization_needed"
    assert "invalid_grant" in result["instructions"]
    # Never destroy a credential here — reaping is load_active's job.
    mock_auth.store.remove_active.assert_not_called()


# ── Re-consent: a grant that lacks a permission the plugin asks for ───────

def test_setup_with_live_legacy_grant_issues_link(monkeypatch):
    """A credential that records no scopes still refreshes, but every
    permission has to be granted once: setup_google_calendar hands over a
    re-consent link and leaves the working credential exactly where it is."""
    import server
    from token_store import Credential

    legacy = Credential(refresh_token="rt", flow="a" * 64, generation=1.0,
                        account="user@example.com")
    mock_auth = MagicMock()
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_token = "rt"           # the stored credential's: the per-call check keeps it in service
    mock_auth.store.load_active.return_value = legacy
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "permissions_update_needed"
    assert len(calls) == 1, "a legacy grant produced no re-consent link"
    _assert_handed_over(result)
    assert result["redirect_uri"].endswith("/callback/plg-google-calendar--oauth")
    assert result["missing_permissions"] == server._permission_names(SCOPES)
    assert "will not work without" in result["instructions"]
    assert mock_auth.probe_refresh.call_count == 1
    # The working credential is untouched: not removed, not replaced, and the
    # runtime already in service is left alone.
    mock_auth.store.remove_active.assert_not_called()
    mock_auth.store.write_active.assert_not_called()
    mock_auth.activate.assert_not_called()


def test_setup_with_live_partial_grant_names_only_what_is_missing(monkeypatch):
    import server
    from token_store import Credential

    partial = tuple(s for s in tuple(SCOPES) if s != "https://www.googleapis.com/auth/calendar.events.freebusy")
    mock_auth = MagicMock()
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_token = "rt"           # the stored credential's: the per-call check keeps it in service
    mock_auth.store.load_active.return_value = Credential(
        refresh_token="rt", flow="a" * 64, generation=1.0,
        account="user@example.com", scopes=partial)
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    _spool(monkeypatch)
    monkeypatch.setattr(server, "_flow_start", _minting_start([]))

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "permissions_update_needed"
    assert result["missing_permissions"] == ["calendar.events.freebusy"]
    assert "calendar.events.freebusy" in result["instructions"]
    assert "will not work without" in result["instructions"]


def test_setup_with_full_grant_is_already_connected(monkeypatch):
    import server

    _connected_auth(monkeypatch)                    # tuple(SCOPES), probe live
    _spool(monkeypatch)

    def must_not_mint(auth, cb):
        raise AssertionError("a full grant minted a re-consent link")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "already_connected"
    assert result["auth_url"] is None
    assert "missing_permissions" not in result


def test_refresh_invalid_scope_issues_link(monkeypatch):
    """`invalid_scope` at refresh is a grant short of a permission, not a
    rejected client: a re-consent fixes it, so a link is issued — unlike
    `configuration_error`, which must not mint."""
    import server
    from auth import RefreshScopeError

    mock_auth = _connected_auth(
        monkeypatch, RefreshScopeError("invalid_scope: Bad Request"))
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "permissions_update_needed"
    assert len(calls) == 1
    _assert_handed_over(result)
    assert result["missing_permissions"]
    assert "redirect_uri" in result
    assert "will not work without" in result["instructions"]
    mock_auth.store.remove_active.assert_not_called()


def test_permissions_update_link_refused_by_casa_says_so(monkeypatch, broker):
    import server
    from token_store import Credential

    mock_auth = MagicMock()
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_token = "rt"           # the stored credential's: the per-call check keeps it in service
    mock_auth.store.load_active.return_value = Credential(
        refresh_token="rt", flow="a" * 64, generation=1.0,
        account="user@example.com")
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    _spool(monkeypatch)
    monkeypatch.setattr(server, "_flow_start", _minting_start([]))
    broker.refuse = "deposit_refused"

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "link_not_handed_over"
    assert result["auth_url"] is None
    assert "will not work without" in result["instructions"]
    assert all(name in result["instructions"] for name in server._permission_names(SCOPES))


def test_setup_google_calendar_does_not_mint_on_a_transient_refresh_failure(monkeypatch):
    """The RefreshTerminal/RefreshRetryable split is exactly this distinction: a
    Google 5xx or a network blip must not trigger a re-authorization."""
    import server
    from auth import RefreshRetryable

    mock_auth = _connected_auth(
        monkeypatch, RefreshRetryable("temporarily_unavailable"))
    _spool(monkeypatch)

    def must_not_mint(auth, cb):
        raise AssertionError("a transient refresh failure minted a new flow")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "retry_later"
    assert result["auth_url"] is None
    assert result["account"] == "user@example.com"
    assert "temporarily_unavailable" in result["instructions"]
    mock_auth.store.remove_active.assert_not_called()


def test_setup_google_calendar_reports_a_rejected_client_as_configuration_not_revocation(
        monkeypatch):
    """Rotate the OAuth client secret and Google answers `invalid_client`. The
    refresh token is fine — and a fresh flow could not complete either, because
    its code exchange uses the same rejected secret. So: no revocation claim,
    and no link."""
    import server
    from auth import RefreshConfigError

    mock_auth = _connected_auth(
        monkeypatch, RefreshConfigError("invalid_client: Unauthorized"))
    _spool(monkeypatch)

    def must_not_mint(auth, cb):
        raise AssertionError("a configuration error minted an unusable flow")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "configuration_error"
    assert result["auth_url"] is None
    assert result["status"] != "reauthorization_needed"
    assert "invalid_client" in result["instructions"]
    assert "GOOGLE_CALENDAR_CLIENT_SECRET" in result["instructions"]
    mock_auth.store.remove_active.assert_not_called()


def test_the_configuration_error_instructions_require_a_new_session(monkeypatch):
    """SKILL.md has the agent relay these `instructions` VERBATIM, so this
    string is not a diagnostic — it IS what the operator hears, and it is the
    only recovery advice they get.

    `read_env()` copied GOOGLE_CALENDAR_CLIENT_ID / GOOGLE_CALENDAR_CLIENT_SECRET into process
    memory once at startup and nothing re-reads them, so "correct them and run
    setup_google_calendar again" is an instruction to loop forever: every later probe
    uses the cached secret. The README was corrected to say so; this string,
    which the README's own skill mandates relaying word for word, still carried
    the promise the README had just dropped. Pinned on the emitted payload
    rather than the source text, because the payload is what ships."""
    import server
    from auth import RefreshConfigError

    _connected_auth(monkeypatch, RefreshConfigError("invalid_client: Unauthorized"))
    _spool(monkeypatch)

    def must_not_mint(auth, cb):
        raise AssertionError("a configuration error minted an unusable flow")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    instructions = json.loads(server.setup_google_calendar())["instructions"]

    assert "new session" in instructions, \
        "the operator is never told what actually picks up the corrected values"
    assert "restart" in instructions
    # ...and it must not stop at "fix it and run me again", which is precisely
    # the advice that cannot work.
    assert "run setup_google_calendar again" not in instructions


def test_setup_google_calendar_treats_an_unclassified_probe_failure_as_transient(monkeypatch):
    """Ambiguity must never mint or destroy — the same policy load_active
    applies to an error it cannot classify."""
    import server

    mock_auth = _connected_auth(monkeypatch, ValueError("something odd"))
    _spool(monkeypatch)

    def must_not_mint(auth, cb):
        raise AssertionError("an unclassified failure minted a new flow")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "retry_later"
    mock_auth.store.remove_active.assert_not_called()


def test_setup_with_another_accounts_sign_in_hands_over_a_link_that_replaces_it(monkeypatch):
    """"Already connected" is an account match, not merely a live credential:
    a credential for another account is exactly the case needing a new
    sign-in, and the answer says whose connection the sign-in replaces."""
    import server
    from token_store import Credential

    mock_auth = MagicMock()
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_token = "rt"           # the stored credential's: the per-call check keeps it in service
    mock_auth.store.load_active.return_value = Credential(
        refresh_token="rt", flow="a" * 64, generation=1.0,
        account="someone.else@example.com")
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    _spool(monkeypatch)
    monkeypatch.setattr(server, "_flow_start", lambda auth, cb: {
        "auth_url": "https://accounts.google.com/o?state=s",
        "redirect_uri": REDIRECT_URI,
        "instructions": "open it"})

    result = json.loads(server.setup_google_calendar())
    _assert_handed_over(result)
    assert "status" not in result and result["replaces_account"] == "someone.else@example.com"
    assert "Signing in replaces the current connection of someone.else@example.com." in result["instructions"]


def test_setup_hands_over_a_fresh_link_while_an_earlier_one_is_open(monkeypatch):
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch, _awaiting(time.time() - 30))
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))
    result = json.loads(server.setup_google_calendar())
    assert len(calls) == 1
    _assert_handed_over(result)


def test_recover_lets_an_unreadable_sign_in_file_through(monkeypatch):
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    monkeypatch.setattr(server, "_flow_recover", Mock(side_effect=SignInUnreadable(READ_FAULT_TEXT)))
    with pytest.raises(SignInUnreadable):
        server._recover()


def _restart_auth(monkeypatch, probe_error=None, activate_error=None):
    """A retained credential, an INACTIVE runtime.

    Nothing here is exotic — it is exactly what a restart leaves behind after
    `load_active` retains the token and returns False.
    """
    import server
    from token_store import Credential

    cred = Credential(refresh_token="rt", flow="a" * 64, generation=1.0,
                      account="user@example.com", scopes=tuple(SCOPES))
    mock_auth = MagicMock()
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.store.load_active.return_value = cred
    if probe_error is not None:
        mock_auth.probe_refresh.side_effect = probe_error
    if activate_error is not None:
        mock_auth.activate.side_effect = activate_error
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", False)   # post-restart
    return mock_auth, cred


def test_setup_google_calendar_reports_configuration_error_after_a_restart(monkeypatch):
    """THE reproduction. A rotated `GOOGLE_CALENDAR_CLIENT_SECRET` makes `load_active`
    raise RefreshConfigError, retain the token and return False — so on the next
    restart `_authenticated` is false. The classification was gated on it, so
    setup_google_calendar skipped the probe entirely and minted: one mint, zero probes,
    and a link whose code exchange uses the same rejected secret."""
    import server
    from auth import RefreshConfigError

    mock_auth, _ = _restart_auth(
        monkeypatch, probe_error=RefreshConfigError("invalid_client: Unauthorized"))
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "configuration_error"
    # Counts, not just the status: the bug WAS mint=1/probe=0 while the status
    # string read plausibly ("authorization_needed" from a real mint).
    assert len(calls) == 0, "minted a link its own client credentials would reject"
    assert mock_auth.probe_refresh.call_count == 1, "never probed the stored token"
    assert "invalid_client" in result["instructions"]
    assert "GOOGLE_CALENDAR_CLIENT_SECRET" in result["instructions"]
    assert result["auth_url"] is None
    mock_auth.store.remove_active.assert_not_called()


def test_setup_google_calendar_mints_a_recovery_link_after_a_restart_when_revoked(monkeypatch):
    """The same on-disk state with the opposite verdict: deciding from the store
    must still mint when the grant really is dead. `load_active` removes such a
    token, but not if the revocation happened after it ran."""
    import server
    from auth import RefreshTerminal

    mock_auth, _ = _restart_auth(
        monkeypatch,
        probe_error=RefreshTerminal("invalid_grant: Token has been expired or revoked."))
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "reauthorization_needed"
    assert len(calls) == 1, "a revoked credential produced no recovery link"
    assert mock_auth.probe_refresh.call_count == 1
    _assert_handed_over(result)
    assert "invalid_grant" in result["instructions"]
    mock_auth.store.remove_active.assert_not_called()


def test_setup_google_calendar_does_not_mint_after_a_restart_on_a_transient_failure(monkeypatch):
    """A Google 5xx during startup leaves exactly this state too. Ambiguity must
    not mint: the credential is presumed good and is untouched."""
    import server
    from auth import RefreshRetryable

    mock_auth, _ = _restart_auth(
        monkeypatch, probe_error=RefreshRetryable("temporarily_unavailable"))
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "retry_later"
    assert len(calls) == 0, "a transient failure minted a re-authorization"
    assert mock_auth.probe_refresh.call_count == 1
    assert result["account"] == "user@example.com"
    assert "temporarily_unavailable" in result["instructions"]
    mock_auth.store.remove_active.assert_not_called()


def test_setup_google_calendar_puts_a_live_credential_back_into_service_after_a_restart(
        monkeypatch):
    """The design question, answered: REPAIR, then report.

    The credential probes live and matches — the operator has fixed the
    configuration and restarted, or the outage that blocked startup has passed.
    Reporting "already connected" and stopping would be true of the store and
    false of every Google Calendar tool, which keeps raising "Google Calendar is not authenticated"
    until someone restarts the process. `activate()` is what ends that, and its
    `on_activate` hook rebuilds the runtime; both are idempotent."""
    import server

    mock_auth, cred = _restart_auth(monkeypatch)          # probe succeeds
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "already_connected"
    assert result["account"] == "user@example.com"
    assert len(calls) == 0, "minted a link for a credential that still works"
    assert mock_auth.probe_refresh.call_count == 1
    # Repaired, not merely reported: without this the status is a claim the
    # Google Calendar tools cannot honour.
    mock_auth.activate.assert_called_once_with(cred)


def test_setup_google_calendar_does_not_claim_connected_when_activation_fails(monkeypatch):
    """`activate()` runs the runtime rebuild and is allowed to raise. Then the
    honest answer is not "connected" — and not `retry_later` either, since
    nothing about Google is at fault. It is the same shape as a closed callback
    route: automatic setup did not complete, nothing was authorized, retry when
    the local cause is fixed."""
    import server

    mock_auth, _ = _restart_auth(monkeypatch,
                                 activate_error=OSError("no space left on device"))
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "unavailable"
    assert result["status"] != "already_connected"
    assert len(calls) == 0, "a failed runtime rebuild minted a needless link"
    assert mock_auth.probe_refresh.call_count == 1
    assert "no space left on device" in result["instructions"]
    assert result["auth_url"] is None
    mock_auth.store.remove_active.assert_not_called()


def test_setup_google_calendar_surfaces_callback_unavailable_instead_of_raising(monkeypatch):
    """Casa dispatched this unprompted, so a raise reaches the operator as a
    bare tool error explaining nothing, and it is the only tool that mints a
    link — so this returns the reason as its result."""
    import server
    from casa_callback import CallbackUnavailable

    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch)          # route open enough to read: the mint is what fails

    def boom(auth, cb):
        raise CallbackUnavailable("route not open: callback_no_target ...")
    monkeypatch.setattr(server, "_flow_start", boom)

    result = json.loads(server.setup_google_calendar())          # must not raise
    assert result["auth_url"] is None
    assert result["status"] == "unavailable"
    assert "callback_no_target" in result["instructions"]


def test_already_connected_says_an_update_does_not_change_the_authorization(monkeypatch):
    """The one copy of the invariant a caller is guaranteed to see.

    SKILL.md's body is loaded only when its description matches the turn, and
    it has been seen absent even on turns that called this tool —
    but a tool RESULT is always in context. So the statement that an update
    left the authorization alone has to travel in `instructions`, not only in
    the skill: this is what answers a hand-back claiming the integration is
    dead after an update.

    Asserted on the tool's output rather than on the source text, because what
    the operator hears is the only thing that matters."""
    import server
    from token_store import Credential

    mock_auth = MagicMock()
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_token = "rt"           # the stored credential's: the per-call check keeps it in service
    mock_auth.store.load_active.return_value = Credential(
        refresh_token="rt", flow="a" * 64, generation=1.0,
        account="user@example.com", scopes=tuple(SCOPES))
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    _spool(monkeypatch)

    result = json.loads(server.setup_google_calendar())

    assert result["status"] == "already_connected"
    instructions = result["instructions"].lower()
    assert "update" in instructions, \
        "the operator is not told an update left this authorization alone"
    for event in ("reload", "restart"):
        assert event in instructions, f"{event} is not covered"




# ── The two erase tools ────────────────────────────────────────────────────

def _erase_with(monkeypatch, answer):
    """Route the erase tools through a revoke that records each token it is
    asked about and answers `answer`; returns the list of tokens asked."""
    asked = []

    def revoke(token, timeout=15.0):
        asked.append(token)
        return answer

    real = erasure.erase
    monkeypatch.setattr(erasure, "erase", lambda store, **kw: real(store, revoke=revoke, **kw))
    return asked


@pytest.mark.parametrize("answer, erasure_value", [("revoked", "complete"), ("failed", "incomplete")])
def test_the_full_erase_tool_leaves_service(server_world, fake, monkeypatch, answer, erasure_value):
    import server
    asked = _erase_with(monkeypatch, (answer, ""))
    at_walk = []
    walk = erasure._delete_all_but
    monkeypatch.setattr(erasure, "_delete_all_but", lambda *a: (at_walk.append(
        (server._authenticated, server._google is None, server._auth.active_token)), walk(*a))[1])
    assert json.loads(server.erase_google_calendar())["erasure"] == erasure_value and asked == ["rt-1"]
    assert at_walk == [(False, True, None)]                                        # out of service before the walk
    assert server._authenticated is False and server._google is None and server._auth.active_token is None
    assert (server_world.dir / ACTIVE_NAME).exists() == (answer == "failed")      # a token Google did not confirm is kept
    with pytest.raises(ValueError, match="setup_google_calendar"):
        run(server.list_events)


def test_the_full_erase_tool_returns_the_report_without_reading_the_store_again(server_world, fake, monkeypatch):
    import server
    _erase_with(monkeypatch, ("revoked", ""))
    real_text, real_bytes = Path.read_text, Path.read_bytes

    def read_text(path, *args, **kwargs):
        if path.name == ACTIVE_NAME:
            raise PermissionError(13, "Permission denied")
        return real_text(path, *args, **kwargs)

    def read_bytes(path, *args, **kwargs):
        if path.name == ACTIVE_NAME:
            raise PermissionError(13, "Permission denied")
        return real_bytes(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    out = json.loads(server.erase_google_calendar())       # no READ_FAULT_TEXT error: the erase's own report
    assert out["erasure"] == "incomplete" and (server_world.dir / ACTIVE_NAME).exists()


def test_the_full_erase_tool_forgets_the_calendar_list(server_world, fake, monkeypatch):
    import server
    _erase_with(monkeypatch, ("revoked", ""))
    server._calendar_list = (time.monotonic(), {}, {"shared@example.org": "owner"})   # read before the erase
    assert json.loads(server.erase_google_calendar())["erasure"] == "complete"
    assert server._calendar_list is None


def test_a_full_erase_the_lock_refuses_leaves_the_server_in_service(server_world, fake, monkeypatch):
    import server
    asked = _erase_with(monkeypatch, ("revoked", ""))
    monkeypatch.setattr(erasure, "ERASE_LOCK_WAIT_S", 0.1)
    google = server._google
    with collect_lock(server_world.dir) as held:
        out = json.loads(server.erase_google_calendar())
    assert held and out["erasure"] == "incomplete" and asked == []
    assert google is not None and server._google is google and server._authenticated and server._auth.active_token == "rt-1"


def test_the_data_erase_tool_keeps_the_sign_in_and_service(server_world, fake, monkeypatch):
    import server
    asked = _erase_with(monkeypatch, ("revoked", ""))
    assert json.loads(server.erase_google_calendar_data())["erasure"] == "complete" and asked == []
    assert server._authenticated and server_world.auth.store.load_active().refresh_token == "rt-1"
