"""Path setup, and the world the server's tests run in.

The sign-in fixtures are the shared library's (`casa_google_signin.testing`):
`no_network`, which runs under every test of this directory (no connection
leaves the machine, and a request to a revoke endpoint fails the test), and
`make_signin_world`, the real sign-in code on a temporary data directory
with stand-ins for Google's account side and for Casa. The library's own
tests are carried in `tests/signin/` and run with the plugin's.
"""
import os
import sys

import pytest

_SERVER = os.path.join(os.path.dirname(__file__), "..", "server")
# `server/` for the plugin's own modules and the sign-in library it carries;
# `server/vendor/` for its vendored dependencies (google-auth, mcp). Without
# vendor the suite only imports when PYTHONPATH happens to be set externally.
sys.path.insert(0, _SERVER)
sys.path.insert(1, os.path.join(_SERVER, "vendor"))

import helpers  # noqa: E402  (needs the two paths above)
from casa_google_signin.testing.fixtures import *  # noqa: E402,F401,F403


@pytest.fixture(autouse=True)
def no_leaks(leak_guard):
    """Every test runs under the library's leak guard: a token the test's
    Google issued, or one the test registered, in a log record or in the
    output pytest captured fails it."""
    yield


class ServerWorld:
    """The server module as one process of the library's sign-in world.

    `world` is that world: `world.google` is Google's account side (which
    sign-ins work, and whose they are), `world.casa` is Casa (the callback
    spool and the broker that takes a link), `world.dir` the data directory,
    and `world.interleave(point, run)` states the order of two processes'
    steps. `mcp` is Google's Calendar MCP server as the server's tools reach
    it.

    The server holds the world's first session, started with the server's
    own hooks, so a test that calls `server.<tool>` runs the real sign-in
    code under the real wrappers. `auth` is that session. Any other session
    of the world (`other_process`) is another server process on the same
    data directory.
    """

    def __init__(self, world, server, monkeypatch):
        self.world = world
        self.server = server
        self.mcp = helpers.FakeGoogleMcp()
        self.mcp_builds = 0            # how often the server built its Google client
        self._monkeypatch = monkeypatch
        self._serve(world.auth)

    def _serve(self, auth) -> None:
        """A server process starts as the session `auth`: nothing in
        service, nothing built."""
        signin = self.world.signin(auth)
        self._monkeypatch.setattr(signin, "google_mcp", self._build)
        self._monkeypatch.setattr(self.server, "_signin", signin)
        self._monkeypatch.setattr(self.server, "_google", None)
        self._monkeypatch.setattr(self.server, "_calendar_list", None)
        self.auth = auth

    def _build(self, **kwargs):
        self.mcp_builds += 1
        return self.mcp

    def restart(self, address: str | None = None, client: str | None = None, on_activate=None) -> None:
        """The server starts again on the same data directory, with
        `address` or `client` configured when given, and `on_activate` in
        place of the server's own hook when given."""
        self._serve(self.world.configure(
            address or self.server._signin.account, client or self.auth.client_id,
            on_activate=on_activate or self.server._on_activate, on_leave=self.server._on_leave))

    def other_process(self, address: str | None = None, client: str | None = None):
        """Another server process on the same data directory: another Casa
        session's, with the same settings unless `address` or `client` say
        otherwise. From here on `world.connect`, `world.active`,
        `world.stage` and `world.attempt` are its doing. Returns its
        session, for `world.erase(auth=...)`."""
        return self.world.configure(address or self.server._signin.account,
                                    client or self.auth.client_id)

    @property
    def left(self) -> int:
        """How often the server's own session was taken out of service."""
        return sum(1 for auth in self.world.leaves if auth is self.auth)

    def warm(self, token: str = "rt-1") -> None:
        """In service on a stored sign-in of the server's own session, as
        after a first call."""
        self.world.active(token)
        self.server._signin.require()
        assert self.server._google is self.mcp and self.auth.active_refresh_token == token


@pytest.fixture
def server_world(make_signin_world, monkeypatch):
    """The server module over the library's sign-in world, for this
    plugin's configuration (see `ServerWorld`)."""
    import server
    from signin_config import CONFIG
    world = make_signin_world(CONFIG, on_activate=server._on_activate, on_leave=server._on_leave)
    return ServerWorld(world, server, monkeypatch)


@pytest.fixture
def fake(server_world):
    """In service, with Google's Calendar MCP server as a FakeGoogleMcp; returns it."""
    server_world.warm()
    return server_world.mcp
