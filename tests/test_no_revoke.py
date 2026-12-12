"""Nothing is ever revoked at Google (#3).

Google's revoke endpoint ends every client of the Google Cloud project, so in
a project the Gmail, Calendar and Drive plugins share, one revoke signs all
three out. A token the plugin lets go of is deleted instead. These run the
real CalendarAuth, TokenStore and CasaCallback (the `world` fixture); conftest's
`revokes` records every request to a revoke endpoint without sending it.
"""
import json

import pytest

import auth_flow
import erasure
from auth_flow import OLD_SIGN_IN_TEXT

OP = "operator@example.com"
JO = "jo@example.org"


def _collect(world):
    return auth_flow.collect_pass(world.auth, world.cb)


def test_no_path_asks_google_to_revoke(world, revokes):
    world.attempt("h1", token="rt-A"); assert _collect(world)["promoted"]                  # connected
    world.attempt("h2", token="rt-jo", account=JO); assert not _collect(world)["promoted"]  # wrong account
    world.attempt("h3", token="rt-B"); assert _collect(world)["promoted"]                  # replaces rt-A
    world.stage("rt-S"); world.store.bump_epoch()                                          # a stage an erase hid
    world.attempt("h4", token="rt-C"); assert _collect(world)["promoted"]                  # held stage, then exchange
    world.google.retryable = {"rt-U"}; world.stage("rt-U", age=600)
    _collect(world)                                                                         # unverified, dropped
    world.google.retryable = False
    world.configure(JO)
    world.attempt("h5", token="rt-jo2", account=JO); assert _collect(world)["promoted"]    # account switch
    world.google.other_clients.add("rt-jo2"); world.configure(JO)
    assert world.auth.load_active() is False                                               # terminal: invalid_grant
    world.attempt("h6", token="rt-jo3", account=JO); _collect(world)
    assert erasure.erase(world.store, keep_sign_in=False)["erasure"] == "complete"         # full erase
    assert revokes == []


@pytest.mark.parametrize("slot", ["active", "staged"])
def test_a_token_the_plugin_lets_go_of_is_deleted(world, revokes, slot):
    """A wrong-account stage, and an active sign-in a newer one replaces."""
    world.connect("rt-A")
    if slot == "staged":
        world.attempt("h2", token="rt-jo", account=JO)
    else:
        world.attempt("h2", token="rt-B")
    _collect(world)
    files = " ".join(p.read_text() for p in world.store.dir.iterdir() if p.is_file())
    assert ("rt-jo" if slot == "staged" else "rt-A") not in files and revokes == []


def test_the_full_erase_deletes_a_sign_in_it_cannot_read(world, revokes):
    world.attempt("h1", token="rt-A"); _collect(world)
    with world.unreadable("active"):
        result = erasure.erase(world.store, keep_sign_in=False)
    assert result["erasure"] == "complete" and revokes == []
    assert not (world.store.dir / "oauth_token.json").exists()


def test_the_full_erase_says_how_to_withdraw_the_access_at_google(world, revokes):
    world.attempt("h1", token="rt-A"); _collect(world)
    report = erasure.erase(world.store, keep_sign_in=False)["report"]
    assert "was not withdrawn" in report and "https://myaccount.google.com/permissions" in report
    assert "every Casa plugin that shares" in report and "OAuth client" in report and "30 days" in report


def test_the_data_only_erase_deletes_a_withdrawal_set_left_by_0_1_0(world, revokes):
    world.attempt("h1", token="rt-A"); _collect(world)
    (world.store.dir / "withdraw.json").write_text(json.dumps({"v": 1, "tokens": [{"token": "rt-old", "account": OP}]}))
    assert erasure.erase(world.store, keep_sign_in=True)["erasure"] == "complete"
    assert not (world.store.dir / "withdraw.json").exists()
    assert world.store.load_active().refresh_token == "rt-A" and revokes == []


@pytest.mark.parametrize("claimed", [False, True], ids=["ready", "in-the-journal"])
def test_a_link_from_before_an_erase_never_connects(world, revokes, claimed):
    """The epoch, which stays: an old link is not exchanged after an erase."""
    world.attempt("h1", token="rt-A"); _collect(world)
    world.attempt("h-old", token="rt-OLD", claimed=claimed)
    assert erasure.erase(world.store, keep_sign_in=False)["erasure"] == "complete"
    out = _collect(world)
    assert not out["promoted"] and OLD_SIGN_IN_TEXT in out["messages"]
    assert "code-h-old" not in world.exchange.calls
    assert world.store.load_active() is None and revokes == []


def test_a_link_made_after_an_erase_connects(world, revokes):
    """A guard: the erase does not stop a new sign-in."""
    erasure.erase(world.store, keep_sign_in=False)
    world.attempt("h-new", token="rt-NEW")
    assert _collect(world)["promoted"] and revokes == []
