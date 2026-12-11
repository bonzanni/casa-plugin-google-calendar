import contextlib
import functools
import json
import secrets
import os
import sys
import time
import urllib.parse
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_SERVER = os.path.join(os.path.dirname(__file__), "..", "server")
# `server/` for the plugin's own modules; `server/vendor/` for its vendored
# dependencies (google-auth, googleapiclient, mcp). Without vendor the suite
# only imports when PYTHONPATH happens to be set externally.
sys.path.insert(0, _SERVER)
sys.path.insert(1, os.path.join(_SERVER, "vendor"))

import helpers  # noqa: E402  (needs the two paths above)


@pytest.fixture(autouse=True)
def revoke_stub(monkeypatch):
    """No test reaches Google's revoke endpoint: `auth_flow.revoke_token` is
    replaced for every test by a stub that records each token and answers
    `("revoked", "")`."""
    import auth_flow

    def stub(token, timeout=15.0):
        stub.calls.append(token)
        return "revoked", ""

    stub.calls = []
    stub.replaced = auth_flow.revoke_token
    monkeypatch.setattr(auth_flow, "revoke_token", stub)
    return stub


@pytest.fixture
def real_revoke_token(revoke_stub):
    """The function `revoke_stub` replaced, for the tests of it."""
    return revoke_stub.replaced


@pytest.fixture
def world(tmp_path, monkeypatch):
    """The sign-in world: a real CalendarAuth and TokenStore on a temporary
    data directory, the real CasaCallback over a temporary spool, and stand-ins
    for the three things Google does (name a token's account, exchange a code,
    revoke a token)."""
    import auth
    import auth_flow
    import casa_callback
    import token_store
    from test_casa_callback import good_payload, install_stub_protocol, write_attempt, write_index

    OP = "operator@example.com"
    FULL = tuple(auth.SCOPES)
    EFFECTIVE = "plg-google-calendar--oauth"
    CURRENT = object()

    class _Google:
        """Google's tokens: which work, and whose they are."""

        def __init__(self):
            self._account = {}
            self.identity_calls = []
            self.retryable = False            # False, True for every token, or a set of tokens
            self.withholds_account = False
            self.other_clients = set()        # tokens another OAuth client was issued: invalid_grant here, live at Google

        def issue(self, token, account):
            self._account[token] = account

        def works(self, token) -> bool:
            return token in self._account

        def revoke(self, token) -> bool:
            """End every token of this token's account, as revoking one token
            of a grant does. False when the token no longer works."""
            if token not in self._account:
                return False
            account = self._account[token]
            self._account = {t: a for t, a in self._account.items() if a != account}
            return True

        def refresh_and_verify(self, token):
            self.identity_calls.append(token)
            if not self.works(token) or token in self.other_clients:
                raise auth.RefreshTerminal("invalid_grant")
            if self.retryable is True or (self.retryable and token in self.retryable):
                raise auth.RefreshRetryable("unavailable")
            if self.withholds_account:
                return ""
            return self._account[token]

        def _refresh(self, token, scopes):
            if not self.works(token) or token in self.other_clients:
                raise auth.RefreshTerminal("invalid_grant")
            return MagicMock(token="at", valid=True)

    class _Exchange:
        """Google's token endpoint: each code is answered once."""

        def __init__(self, google):
            self._google = google
            self._grants = {}
            self._answered = set()
            self.calls = []

        def grant(self, code, token, account, scopes):
            self._grants[code] = (token, account, scopes)

        def __call__(self, code, redirect_uri):
            self.calls.append(code)
            if code in self._answered or code not in self._grants:
                raise auth.ExchangeTerminal("invalid_grant")
            self._answered.add(code)
            token, account, scopes = self._grants[code]
            self._google.issue(token, account)
            return {"refresh_token": token, "access_token": "at", "scope": " ".join(scopes)}

    class _Revoke:
        """Google's revoke endpoint, with `auth_flow.revoke_token`'s answers."""

        def __init__(self, google):
            self._google = google
            self.calls = []
            self.answers = []
            self.result = None                # "failed": every revoke fails
            self.fails = set()                # the tokens whose revoke fails

        def __call__(self, token, timeout=15.0):
            self.calls.append(token)
            if self.result == "failed" or token in self.fails:
                answer = ("failed", "could not reach Google")
            elif self._google.revoke(token):
                answer = ("revoked", "")
            else:
                answer = ("already_invalid", "")
            self.answers.append(answer[0])
            return answer

    calls = []

    class _Callback(casa_callback.CasaCallback):
        """The real client. The two properties read the recorder below it, not
        the spool: an ack of a flow with no attempt file leaves no file, and a
        listing loses the order."""

        @property
        def acked(self):
            return [call[2] for call in calls if call[0] == "ack"]

        @property
        def minted(self):
            return [call[3] for call in calls if call[0] == "mint"]

    class _World:
        def __init__(self):
            self.google = _Google()
            self.exchange = _Exchange(self.google)
            self.revoke = _Revoke(self.google)
            self.spool = tmp_path / "spool" / "gmail"       # `gmail` is good_payload's spool directory
            self._minted_ts = 0.0
            (tmp_path / "plugin").mkdir()
            write_index(tmp_path / "spool", tmp_path / "plugin", good_payload(EFFECTIVE))
            install_stub_protocol(monkeypatch, tmp_path, calls)
            monkeypatch.setattr(sys.modules["callback_spool"], "ack", self._ack)
            self.cb = _Callback(str(tmp_path / "plugin"), spool_root=str(tmp_path / "spool"))
            for name, value in {"GOOGLE_CALENDAR_CLIENT_ID": "client-id",
                                "GOOGLE_CALENDAR_CLIENT_SECRET": "client-secret"}.items():
                monkeypatch.setenv(name, value)
            self.configure(OP)

        @staticmethod
        def _ack(d, h):
            """Casa's own file operation (callback_spool.py:821-865, without
            the fsync): a missing file is "already settled"."""
            calls.append(("ack", str(d), h))
            attempts = Path(d) / "attempts"
            try:
                os.rename(attempts / f"{h}.json", attempts / f".ack-{h}")
            except FileNotFoundError:
                pass
            return True

        @property
        def store(self):
            return self.auth.store

        def configure(self, address):
            """A restart with `address` configured: a fresh CalendarAuth on the
            same directory."""
            monkeypatch.setenv("GOOGLE_CALENDAR_USER_EMAIL", address)
            fresh = auth.CalendarAuth(str(tmp_path / "data"))
            fresh.refresh_and_verify = self.google.refresh_and_verify
            fresh._refresh = self.google._refresh
            fresh.exchange_code = self.exchange
            fresh.read_env()
            self.auth = fresh

        def attempt(self, h, *, epoch=CURRENT, token=None, account=OP, scopes=FULL,
                    awaiting=False, claimed=False, query=None) -> dict:
            """Write the attempt as Casa's attempts pass would and, unless
            `awaiting`, its result as Casa's callback handler does
            (callback_http.py:600-607). The code `code-<h>` yields `token` for
            `account`."""
            if epoch is CURRENT:
                epoch = self.store.epoch()
            self._minted_ts = minted_ts = max(self._minted_ts + 1.0, time.time())
            write_attempt(
                self.spool, h, minted_ts=minted_ts,
                status="awaiting_redirect" if awaiting else "result_ready", claimed=False,
                meta=None if epoch is None else {"kind": "google-calendar-oauth", "v": 1, "epoch": epoch})
            if not awaiting:
                query = [["code", f"code-{h}"]] if query is None else query
                results = self.spool / "results"
                results.mkdir(parents=True, exist_ok=True)
                (results / f"{h}.json").write_text(json.dumps({
                    "v": 1, "plugin": "gmail", "effective": EFFECTIVE, "received_at": minted_ts + 1,
                    "raw_query": urllib.parse.urlencode([tuple(pair) for pair in query]), "query": query}))
                self.exchange.grant(f"code-{h}", token or f"rt-{h}", account, scopes)
            if claimed:
                self.cb.collect(h)
                self.claim(h)
            return json.loads((self.spool / "attempts" / f"{h}.json").read_text())

        def claim(self, h) -> dict:
            """Casa reconciling a pickup by a collector that stopped before its
            ack (`_raise_claimed`, callback_spool.py:2365-2400). It never moves
            the result itself: the collector must have."""
            results = self.spool / "results"
            assert (results / f".collect-{h}-deadbeef").exists() and not (results / f"{h}.json").exists()
            path = self.spool / "attempts" / f"{h}.json"
            rec = dict(json.loads(path.read_text()), claimed=True)
            path.write_text(json.dumps(rec))
            return rec

        def connect(self, token, account=OP) -> dict:
            self.attempt(f"h-{token}", token=token, account=account)
            return auth_flow.collect_pass(self.auth, self.cb, revoke=self.revoke)

        def stage(self, token="rt-staged", account=OP, scopes=FULL, age=0.0):
            self.google.issue(token, account)
            self.store.stage(token, "flow-1", time.time(), scopes)
            path = self.store.dir / token_store.STAGED_NAME
            path.write_text(json.dumps(dict(json.loads(path.read_text()), staged_ts=time.time() - age)))

        def withdrawn(self):
            return [entry["token"] for entry in self.store.withdrawals()]

        @contextlib.contextmanager
        def unreadable(self, slot):
            """While open, reading that file fails as a file the process may
            not read does; the file is untouched."""
            name = {"active": token_store.ACTIVE_NAME, "staged": token_store.STAGED_NAME,
                    "withdraw": token_store.WITHDRAW_NAME}[slot]
            real_text, real_bytes = Path.read_text, Path.read_bytes

            def read_text(path, *args, **kwargs):
                if path.name == name:
                    raise PermissionError(13, "Permission denied")
                return real_text(path, *args, **kwargs)

            def read_bytes(path, *args, **kwargs):
                if path.name == name:
                    raise PermissionError(13, "Permission denied")
                return real_bytes(path, *args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(Path, "read_text", read_text)
                patch.setattr(Path, "read_bytes", read_bytes)
                yield

    return _World()


@pytest.fixture
def server_world(tmp_path, monkeypatch):
    """A fresh server module state over a real CalendarAuth and TokenStore in
    `tmp_path`: Google's token endpoint and identity answer as stubs, Google's
    Calendar MCP server is one FakeGoogle, Casa's spool and broker are stand-ins."""
    import auth
    import auth_flow
    import server
    from token_store import Credential

    env = {"GOOGLE_CALENDAR_CLIENT_ID": "client-id", "GOOGLE_CALENDAR_CLIENT_SECRET": "client-secret",
           "GOOGLE_CALENDAR_USER_EMAIL": helpers.OP}
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    class World:
        def __init__(self):
            self.server, self.dir = server, tmp_path
            self.refresh = helpers._Refresh()
            self.google = helpers.FakeGoogle()
            self.google_builds = 0
            self.mints = []
            self.revoked = []
            self.broker = helpers._Broker()
            self._generation = 0.0
            self.auth = self._auth()
            monkeypatch.setattr(server, "_auth", self.auth)
            monkeypatch.setattr(server, "PLUGIN_DATA", str(tmp_path))
            monkeypatch.setattr(server, "_authenticated", False)
            monkeypatch.setattr(server, "_google", None)
            monkeypatch.setattr(server, "_calendar_list", None)
            monkeypatch.setattr(server, "GoogleMcp", self._build_google)
            self.cb = MagicMock()
            self.cb.attempts.return_value = []
            self.cb.resolve.return_value.redirect_uri = helpers.REDIRECT_URI
            monkeypatch.setattr(server, "_cb", self.cb)
            monkeypatch.setattr(server, "_flow_start", self._start)
            monkeypatch.setattr(server, "_deposit_link", self.broker)
            monkeypatch.setattr(server, "_flow_recover", functools.partial(auth_flow.recover, revoke=self._revoke))
            monkeypatch.setattr(server, "_flow_collect", functools.partial(auth_flow.collect_pass, revoke=self._revoke))

        def _auth(self):
            fresh = auth.CalendarAuth(str(tmp_path))
            fresh.on_activate = server._rebuild_runtime
            fresh.read_env()
            fresh._refresh = self.refresh
            fresh.refresh_and_verify = lambda refresh_token: helpers.OP
            return fresh

        def _build_google(self, *args, **kwargs):
            self.google_builds += 1
            return self.google

        def _start(self, auth_, cb):
            self.mints.append(1)
            return {"auth_url": helpers.GOOGLE_URL, "redirect_uri": helpers.REDIRECT_URI, "instructions": "open it"}

        def _revoke(self, token, timeout=15.0):
            self.revoked.append(token)
            return "revoked", ""

        def active(self, account=helpers.OP, token="rt-1", scopes=tuple(auth.SCOPES)):
            """An active credential on disk, in the current epoch, newer than the last."""
            stored = self.auth.store.load_stored("active")
            self._generation = max(self._generation, (stored.generation or 0.0) if stored else 0.0) + 1.0
            self.auth.store.write_active(Credential(
                refresh_token=token, flow=secrets.token_hex(32), generation=self._generation,
                account=account, scopes=scopes, epoch=self.auth.store.epoch()))

        def warm(self):
            """In service on an active credential, as after a first call."""
            self.active()
            server._auth.activate(server._auth.store.load_active())

        def env_email(self, address):
            """A restart with `address` configured."""
            monkeypatch.setenv("GOOGLE_CALENDAR_USER_EMAIL", address)
            self.auth = self._auth()
            monkeypatch.setattr(server, "_auth", self.auth)
            monkeypatch.setattr(server, "_authenticated", False)
            monkeypatch.setattr(server, "_google", None)

        def active_account(self):
            stored = self.auth.store.load_active()
            return None if stored is None else stored.account

    return World()


@pytest.fixture
def fake(server_world):
    """In service, with Google's Calendar MCP server as a FakeGoogle; returns it."""
    server_world.warm()
    return server_world.google
