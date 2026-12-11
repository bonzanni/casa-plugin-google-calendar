"""The two erasers Casa runs at uninstall (casa.eraseTool, casa.eraseDataOnlyTool).

"complete" lets Casa remove the plugin, so every test below asserts what is
left on disk and what Google was asked, not only the verdict.
"""
import itertools
import json
import threading
import time
from unittest.mock import Mock

import pytest

import erasure
from auth_flow import LOCK_NAME, OLD_SIGN_IN_TEXT, collect_lock, collect_pass, recover
from token_store import ACTIVE_NAME, EPOCH_NAME, NOTICE_NAME, STAGED_NAME, WITHDRAW_NAME, Credential, TokenStore

OP = "operator@example.com"
JO = "jo@example.org"


def erase(world, keep_sign_in=False):
    return erasure.erase(world.store, keep_sign_in=keep_sign_in, revoke=world.revoke)


def left(world):
    return sorted(p.name for p in world.store.dir.iterdir())


# ── The erase's guard, both sides: complete only when Google confirmed every token ──

TEMP_NAME = f".{STAGED_NAME}.tmp"                               # what a stage() stopped before its rename leaves
FILE_TOKENS = {ACTIVE_NAME: "rt-A", STAGED_NAME: "rt-S", TEMP_NAME: "rt-T"}   # one account's, the operator's: a later one answers already_invalid
SET_TOKENS = {"rt-X": JO, "rt-Y": "kim@example.net"}                          # each of its own account


def _erase_cases():                                             # layout x revoke outcome
    for held in itertools.product((False, True), repeat=len(FILE_TOKENS)):
        files = {name: t for (name, t), h in zip(FILE_TOKENS.items(), held) if h}
        for entries, shared in itertools.product(range(len(SET_TOKENS) + 1), (False, True)):
            if shared and not files:
                continue
            in_set = list(SET_TOKENS)[:entries] + (list(files.values())[:1] if shared else [])
            tokens = sorted(set(files.values()) | set(in_set))
            for failed in itertools.product((False, True), repeat=len(tokens)):
                yield files, in_set, {t for t, f in zip(tokens, failed) if f}
    for fails in (set(), {"rt-A"}):                             # one token in two files: promote() wrote active, then stopped
        yield {ACTIVE_NAME: "rt-A", STAGED_NAME: "rt-A"}, [], fails


@pytest.mark.parametrize("files, in_set, fails", list(_erase_cases()))
def test_the_full_erase_is_complete_only_when_google_confirmed_every_token(world, files, in_set, fails):
    world.store.dir.mkdir(parents=True, exist_ok=True)
    world.store.queue_notice("k", "a notice")
    for name, token in files.items():
        world.google.issue(token, OP)
        if name == ACTIVE_NAME:
            world.store.write_active(Credential(token, "flow-1", 1.0, OP))
        elif name == STAGED_NAME:
            world.store.stage(token, "flow-1", 1.0, ())
        else:
            (world.store.dir / name).write_text(json.dumps({"refresh_token": token}))
    for token in in_set:
        if token in SET_TOKENS:
            world.google.issue(token, SET_TOKENS[token])
        world.store.add_withdrawal(token, SET_TOKENS.get(token, OP))
    tokens = sorted(set(files.values()) | set(in_set))
    world.revoke.fails = set(fails)
    assert erase(world)["erasure"] == ("incomplete" if fails else "complete") and world.store.epoch() == 1
    assert sorted(world.revoke.calls) == tokens                                  # one revoke per distinct token
    kept = [name for name, t in files.items() if t in fails] + ([WITHDRAW_NAME] if fails & set(in_set) else [])
    assert left(world) == sorted([LOCK_NAME, EPOCH_NAME, *kept]) and world.withdrawn() == [t for t in in_set if t in fails]
    assert not any(world.google.works(t) for t in tokens if t not in fails)
    n = len(world.revoke.calls)
    world.revoke.fails = set()                                                    # the retry, Google answering again
    assert erase(world)["erasure"] == "complete" and sorted(world.revoke.calls[n:]) == sorted(fails)
    assert left(world) == sorted([LOCK_NAME, EPOCH_NAME]) and not any(world.google.works(t) for t in tokens)


# ── One plain test each for the rest of the full erase, and the data-only erase ──

def test_the_epoch_is_raised_before_google_is_asked(world):
    world.connect("rt-A")
    seen = []
    erasure.erase(world.store, keep_sign_in=False,
                  revoke=lambda t, **k: (seen.append(world.store.epoch()), world.revoke(t))[1])
    assert seen == [1]


def test_an_erase_that_cannot_raise_the_epoch_changes_nothing(world, monkeypatch):
    world.connect("rt-A")
    before = {p.name: p.read_bytes() for p in world.store.dir.iterdir()}
    monkeypatch.setattr(world.store, "bump_epoch", Mock(side_effect=PermissionError(13, "Permission denied")))
    assert erase(world)["erasure"] == "incomplete" and world.revoke.calls == []
    assert {p.name: p.read_bytes() for p in world.store.dir.iterdir()} == before


def test_an_erase_stopped_after_the_epoch_was_written_says_the_sign_in_may_have_stopped_working(world, monkeypatch):
    world.connect("rt-A")
    names = left(world)
    raise_it = world.store.bump_epoch

    def written_then_refused():                # the rename landed; the directory's fsync then failed
        raise_it()
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(world.store, "bump_epoch", written_then_refused)
    out = erase(world)
    assert out["erasure"] == "incomplete" and world.revoke.calls == [] and world.google.works("rt-A")
    assert world.store.epoch() == 1 and world.store.load_active() is None     # hidden here, although nothing was withdrawn
    assert left(world) == sorted([*names, EPOCH_NAME])                        # no file was deleted
    assert "Nothing was erased" not in out["report"] and erasure.PERMISSIONS_PAGE in out["report"]
    assert "no file was deleted and nothing was withdrawn at Google" in out["report"]
    assert "the current sign-in may already have stopped working here" in out["report"]
    monkeypatch.setattr(world.store, "bump_epoch", raise_it)
    assert erase(world)["erasure"] == "complete" and not world.google.works("rt-A")    # the rerun finishes the job


@pytest.mark.parametrize("keep_sign_in", [False, True])
def test_a_busy_lock_changes_nothing(world, monkeypatch, keep_sign_in):
    monkeypatch.setattr(erasure, "ERASE_LOCK_WAIT_S", 0.1)
    world.connect("rt-A")
    (world.store.dir / "cache").mkdir()
    (world.store.dir / "cache" / "calendars.json").write_text("{}")
    before = sorted(str(p.relative_to(world.store.dir)) for p in world.store.dir.rglob("*"))
    with collect_lock(world.store.dir) as held:
        out = erase(world, keep_sign_in=keep_sign_in)
    assert held and out["erasure"] == "incomplete" and world.store.epoch() == 0 and world.revoke.calls == []
    assert sorted(str(p.relative_to(world.store.dir)) for p in world.store.dir.rglob("*")) == before


def test_the_erase_waits_for_a_sign_in_step_to_finish(world):
    world.connect("rt-A")
    taken = threading.Event()

    def hold():
        with collect_lock(world.store.dir):
            taken.set()
            time.sleep(0.3)

    worker = threading.Thread(target=hold)
    worker.start()
    taken.wait()
    assert erase(world)["erasure"] == "complete"
    worker.join()


@pytest.mark.parametrize("keep_sign_in", [False, True])
def test_the_erase_holds_the_lock_through_the_deletion_walk(world, monkeypatch, keep_sign_in):
    world.connect("rt-A")
    seen = []
    real = erasure._remove
    (world.store.dir / "cache").mkdir()
    (world.store.dir / "cache" / "calendars.json").write_text("{}")

    def remove_with_a_second_holder(path):     # a fresh open of collect.lock: flock refuses it as it refuses another process
        if path.name == "cache":                # deleted by both erases
            with collect_lock(world.store.dir) as held:
                seen.append(held)
        real(path)

    monkeypatch.setattr(erasure, "_remove", remove_with_a_second_holder)
    assert erase(world, keep_sign_in=keep_sign_in)["erasure"] == "complete"
    with collect_lock(world.store.dir) as held:
        seen.append(held)
    assert seen == [False, True]


def test_after_an_erase_an_old_link_connects_nothing_and_a_new_one_connects(world):
    world.attempt("h1")
    erase(world)
    out = collect_pass(world.auth, world.cb, revoke=world.revoke)
    assert world.exchange.calls == [] and world.cb.acked == ["h1"] and OLD_SIGN_IN_TEXT in out["messages"]
    assert world.store.load_active() is None
    world.attempt("h2", token="rt-B")
    out = collect_pass(world.auth, world.cb, revoke=world.revoke)
    assert out["promoted"] and world.store.load_active().refresh_token == "rt-B"


def test_a_collection_stopped_at_the_held_stage_then_retried_leaves_the_full_erase_nothing_live(world, monkeypatch):
    world.stage("rt-S", account=JO)
    world.store.record_verdict("flow-1", "wrong_account", "m", JO)
    world.store.bump_epoch()
    world.attempt("h2", token="rt-A")
    real = world.revoke                                                                   # Task 4's sequence

    class Stop(BaseException):
        pass

    def revoke_then_stop(token, timeout=15.0):
        real(token, timeout)
        raise Stop

    monkeypatch.setattr(world, "revoke", revoke_then_stop)
    with pytest.raises(Stop):
        collect_pass(world.auth, world.cb, revoke=world.revoke)
    world.claim("h2")                                                                     # Casa reconciles the pickup
    monkeypatch.setattr(world, "revoke", real)
    assert collect_pass(world.auth, world.cb, revoke=world.revoke)["promoted"]            # the retry, from Casa's journal
    assert erase(world)["erasure"] == "complete" and not world.google.works("rt-S") and not world.google.works("rt-A")


@pytest.mark.parametrize("slot", ["active", "staged"])
def test_a_token_this_client_cannot_refresh_is_withdrawn_and_the_next_full_erase_revokes_it(world, slot):
    """`invalid_grant` is also Google's answer to a client the token was not
    issued to (a changed client id): the token still works for its own client."""
    world.connect("rt-A") if slot == "active" else world.stage("rt-A")
    world.google.other_clients = {"rt-A"}
    world.configure(OP)                                                                   # the restart with the other client
    recover(world.auth, world.cb, revoke=world.revoke)
    assert world.store.load_stored(slot) is None and world.withdrawn() == ["rt-A"] and world.google.works("rt-A")
    assert erase(world)["erasure"] == "complete" and world.revoke.calls == ["rt-A"] and not world.google.works("rt-A")
    assert left(world) == sorted([LOCK_NAME, EPOCH_NAME])


def test_an_erase_after_a_sign_in_that_expired_is_still_complete(world):
    world.connect("rt-A")
    world.google.revoke("rt-A")                                                           # nothing is live at Google
    world.configure(OP)
    recover(world.auth, world.cb, revoke=world.revoke)
    assert world.store.load_stored("active") is None and world.withdrawn() == ["rt-A"]
    out = erase(world)
    assert out["erasure"] == "complete" and world.revoke.answers == ["already_invalid"]
    assert out["report"] == ("Google confirmed the stored sign-in was already invalid. "       # nothing was withdrawn
                             f"Google lists the apps with access to the account at {erasure.PERMISSIONS_PAGE}.")
    assert left(world) == sorted([LOCK_NAME, EPOCH_NAME])


def test_an_erase_that_withdrew_one_token_says_so_whatever_the_others_answered(world):
    world.connect("rt-A")
    world.store.add_withdrawal("rt-old", OP)                                               # expired long ago
    out = erase(world)
    assert out["erasure"] == "complete" and sorted(world.revoke.answers) == ["already_invalid", "revoked"]
    assert out["report"].startswith("Google confirmed the sign-in was withdrawn;")


def test_a_withdrawal_that_cannot_be_written_leaves_the_stored_sign_in_where_it_is(world, monkeypatch):
    world.connect("rt-A")
    world.google.other_clients = {"rt-A"}
    world.configure(OP)
    monkeypatch.setattr(world.store, "add_withdrawal", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError):
        recover(world.auth, world.cb, revoke=world.revoke)
    assert world.store.load_stored("active").refresh_token == "rt-A"


def test_an_unreadable_sign_in_file_is_kept_and_the_erase_is_incomplete(world):
    world.connect("rt-A")
    world.google.issue("rt-X", JO)
    world.store.add_withdrawal("rt-X", JO)
    with world.unreadable("active"):
        out = erase(world)
    assert out["erasure"] == "incomplete" and world.revoke.calls == ["rt-X"] and world.google.works("rt-A")
    assert left(world) == sorted([LOCK_NAME, ACTIVE_NAME, EPOCH_NAME])
    assert erase(world)["erasure"] == "complete" and not world.google.works("rt-A")


def test_an_unreadable_withdrawal_set_is_kept_and_the_erase_is_incomplete(world):
    world.connect("rt-A")
    world.google.issue("rt-X", JO)
    world.store.add_withdrawal("rt-X", JO)
    with world.unreadable("withdraw"):
        out = erase(world)
    assert out["erasure"] == "incomplete" and world.revoke.calls == ["rt-A"] and world.google.works("rt-X")
    assert left(world) == sorted([LOCK_NAME, EPOCH_NAME, WITHDRAW_NAME])


def test_with_nothing_stored_no_revoke_is_made(world):
    assert erase(world)["erasure"] == "complete" and world.revoke.calls == [] and left(world) == sorted([LOCK_NAME, EPOCH_NAME])


def test_an_erase_given_no_revoke_uses_the_one_in_auth_flow_when_it_runs(world, revoke_stub):
    world.connect("rt-A")
    assert erasure.erase(world.store, keep_sign_in=False)["erasure"] == "complete" and revoke_stub.calls == ["rt-A"]


def test_the_data_only_erase_keeps_the_sign_in_the_set_and_the_epoch(world):
    world.store.bump_epoch()
    world.connect("rt-A")
    world.stage("rt-S")
    world.google.issue("rt-X", JO)
    world.store.add_withdrawal("rt-X", JO)
    world.store.queue_notice("k", "a notice")
    (world.store.dir / ".oauth_token.staged.json.tmp").write_text("{}")
    (world.store.dir / "cache").mkdir()
    assert erase(world, keep_sign_in=True)["erasure"] == "complete" and world.revoke.calls == []
    assert left(world) == sorted([LOCK_NAME, ACTIVE_NAME, STAGED_NAME, NOTICE_NAME, WITHDRAW_NAME, EPOCH_NAME])
    assert world.store.epoch() == 1 and world.store.load_active().refresh_token == "rt-A"
    assert world.store.load_staged().refresh_token == "rt-S" and not (world.store.dir / ".oauth_token.staged.json.tmp").exists()


def test_the_data_only_erase_says_what_it_kept_and_promises_no_connection(world):
    world.connect("rt-A")
    world.revoke.fails = {"rt-A"}
    assert erase(world)["erasure"] == "incomplete"                   # the epoch is raised, the token Google did not confirm is kept
    out = erase(world, keep_sign_in=True)
    assert out["erasure"] == "complete" and (world.store.dir / ACTIVE_NAME).exists() and world.store.load_active() is None
    assert "sign-in files are kept" in out["report"] and "connected" not in out["report"]


def test_the_data_only_erase_keeps_a_withdrawal_set_that_is_the_only_record_of_a_token(world):
    world.revoke.result = "failed"
    world.attempt("h1", token="rt-J", account=JO)
    collect_pass(world.auth, world.cb, revoke=world.revoke)          # a rejected first sign-in whose revoke failed
    assert world.withdrawn() == ["rt-J"] and world.store.load_stored("active") is None and world.store.load_stored("staged") is None
    n = len(world.revoke.calls)
    assert erase(world, keep_sign_in=True)["erasure"] == "complete" and len(world.revoke.calls) == n
    assert world.withdrawn() == ["rt-J"]
    world.revoke.result = None                                        # Google answering again
    assert erase(world)["erasure"] == "complete" and world.revoke.calls[n:] == ["rt-J"] and not world.google.works("rt-J")


# ── Copied from Gmail's tests/test_erasure.py (7b1f1d2), adapted ──────────

class _Google:
    """The revoke endpoint: records each token, answers per `answers`."""

    def __init__(self, default=("revoked", "")):
        self.asked = []
        self.answers = {}
        self.default = default

    def __call__(self, token):
        self.asked.append(token)
        return self.answers.get(token, self.default)


def _populated(tmp_path, *, staged=False):
    store = TokenStore(str(tmp_path))
    store.write_active(Credential("rt-active", "f1", 1.0, OP))
    if staged:
        store.stage("rt-staged", "f2", 2.0, ())
    store.queue_notice("k", "a notice")
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "calendars.json").write_text("{}")
    return store


# What a full erase leaves: the collect lock and the sign-in epoch.
_LOCKS = sorted([LOCK_NAME, EPOCH_NAME])


def _names(path):
    return sorted(p.name for p in path.iterdir())


@pytest.mark.parametrize("slot", ["oauth_token.json", "oauth_token.staged.json"])
def test_a_token_left_by_an_interrupted_write_is_revoked_first(tmp_path, monkeypatch, slot):
    """A crash between the temp file's fsync and its rename leaves a complete
    token in `.<slot>.tmp`: it must be revoked, and kept when
    the revocation is not confirmed, like any stored token."""
    import token_store
    store = TokenStore(str(tmp_path))

    def crash(src, dst):
        raise OSError("crash before rename")

    monkeypatch.setattr(token_store.os, "replace", crash)
    with pytest.raises(OSError):
        if slot == "oauth_token.json":
            store.write_active(Credential("rt-tmp", "f", 1.0, OP))
        else:
            store.stage("rt-tmp", "f", 1.0, ())
    monkeypatch.undo()
    assert _names(tmp_path) == [f".{slot}.tmp"]
    google = _Google(("failed", "Google answered 503"))
    result = erasure.erase(store, keep_sign_in=False, revoke=google)
    assert google.asked == ["rt-tmp"]
    assert result["erasure"] == "incomplete"
    assert _names(tmp_path) == sorted(_LOCKS + [f".{slot}.tmp"])
    result = erasure.erase(store, keep_sign_in=False, revoke=_Google())
    assert result["erasure"] == "complete"
    assert _names(tmp_path) == _LOCKS


CREDENTIAL_FILES = ["oauth_token.json", "oauth_token.staged.json",
                    ".oauth_token.json.tmp", ".oauth_token.staged.json.tmp"]


@pytest.mark.parametrize("name", CREDENTIAL_FILES)
@pytest.mark.parametrize("content", [
    '{"v": 2, "refresh_token": "rt-whole", "fl',   # whole token, JSON cut short
    '{"v": 2, "refresh_token": "rt-pre',           # token itself cut short
    'not json', '', '{"refresh_token": ""}', '[]',
])
def test_a_credential_file_that_is_not_readable_is_kept_and_incomplete(tmp_path, name, content):
    """A token escaped discovery in three different ways (a write
    temporary, a short write, a cut token prefix / a read error). The rule that
    replaced them: only a credential read whole and revoked with Google's
    confirmation is deleted. Anything else in a credential slot may hold a live
    grant, so it stays and the erasure is incomplete — and Google is never
    asked about a fragment, whose invalid_token would prove nothing."""
    store = _populated(tmp_path)
    (tmp_path / name).write_text(content)
    google = _Google()
    result = erasure.erase(store, keep_sign_in=False, revoke=google)
    assert result["erasure"] == "incomplete"
    assert name in _names(tmp_path)
    assert "rt-pre" not in google.asked and "rt-whole" not in google.asked
    assert erasure.PERMISSIONS_PAGE in result["report"]
    # The data is still erased around it.
    assert not (tmp_path / "cache").exists()


def test_one_token_in_both_slots_is_revoked_once(tmp_path):
    store = TokenStore(str(tmp_path))
    store.write_active(Credential("rt", "f1", 1.0, OP))
    store.stage("rt", "f1", 1.0, ())
    google = _Google()
    assert erasure.erase(store, keep_sign_in=False, revoke=google)["erasure"] == "complete"
    assert google.asked == ["rt"]


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_a_file_a_later_version_adds_is_erased_by_default(tmp_path, keep_sign_in):
    store = _populated(tmp_path)
    (tmp_path / "something_new.db").write_text("personal")
    assert erasure.erase(store, keep_sign_in=keep_sign_in, revoke=_Google())["erasure"] == "complete"
    assert not (tmp_path / "something_new.db").exists()


def test_a_symlink_is_removed_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not ours")
    data = tmp_path / "data"
    data.mkdir()
    (data / "saved").symlink_to(outside)
    result = erasure.erase(TokenStore(str(data)), keep_sign_in=True, revoke=_Google())
    assert result["erasure"] == "complete"
    assert (outside / "keep.txt").exists()
    assert not (data / "saved").exists()


def test_a_deletion_that_fails_is_incomplete_and_the_file_stays(tmp_path, monkeypatch):
    store = _populated(tmp_path)
    real = erasure._remove

    def refuse_cache(path):
        if path.name == "cache":
            raise PermissionError(13, "Permission denied")
        real(path)

    monkeypatch.setattr(erasure, "_remove", refuse_cache)
    google = _Google()
    result = erasure.erase(store, keep_sign_in=True, revoke=google)
    assert result["erasure"] == "incomplete"
    assert (tmp_path / "cache" / "calendars.json").exists() and google.asked == []
    assert erasure.PERMISSIONS_PAGE not in result["report"]     # the sign-in was kept on purpose
