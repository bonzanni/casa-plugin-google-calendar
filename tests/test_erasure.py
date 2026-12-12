"""The two erasers Casa runs at uninstall (casa.eraseTool, casa.eraseDataOnlyTool).

"complete" lets Casa remove the plugin, so every test below asserts what is
left on disk, not only the verdict. Neither eraser asks Google anything.
"""
import json
import threading
import time
from unittest.mock import Mock

import pytest

import erasure
from auth_flow import LOCK_NAME, OLD_SIGN_IN_TEXT, collect_lock, collect_pass
from token_store import ACTIVE_NAME, EPOCH_NAME, NOTICE_NAME, STAGED_NAME, Credential, TokenStore

OP = "operator@example.com"


def erase(world, keep_sign_in=False):
    return erasure.erase(world.store, keep_sign_in=keep_sign_in)


def left(world):
    return sorted(p.name for p in world.store.dir.iterdir())


# ── One plain test each for the rest of the full erase, and the data-only erase ──

def test_the_epoch_is_raised_before_the_walk(world, monkeypatch):
    world.connect("rt-A")
    seen = []
    walk = erasure._delete_all_but
    monkeypatch.setattr(erasure, "_delete_all_but", lambda *a: (seen.append(world.store.epoch()), walk(*a))[1])
    assert erase(world)["erasure"] == "complete" and seen == [1]


def test_an_erase_that_cannot_raise_the_epoch_changes_nothing(world, monkeypatch):
    world.connect("rt-A")
    before = {p.name: p.read_bytes() for p in world.store.dir.iterdir()}
    monkeypatch.setattr(world.store, "bump_epoch", Mock(side_effect=PermissionError(13, "Permission denied")))
    assert erase(world)["erasure"] == "incomplete"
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
    assert out["erasure"] == "incomplete"
    assert world.store.epoch() == 1 and world.store.load_active() is None     # hidden here, although nothing was deleted
    assert left(world) == sorted([*names, EPOCH_NAME])                        # no file was deleted
    assert "Nothing was erased" not in out["report"] and erasure.PERMISSIONS_PAGE in out["report"]
    assert "no file was deleted," in out["report"]
    assert "the current sign-in may already have stopped working here" in out["report"]
    monkeypatch.setattr(world.store, "bump_epoch", raise_it)
    assert erase(world)["erasure"] == "complete" and left(world) == sorted([LOCK_NAME, EPOCH_NAME])   # the rerun finishes the job


@pytest.mark.parametrize("keep_sign_in", [False, True])
def test_a_busy_lock_changes_nothing(world, monkeypatch, keep_sign_in):
    monkeypatch.setattr(erasure, "ERASE_LOCK_WAIT_S", 0.1)
    world.connect("rt-A")
    (world.store.dir / "cache").mkdir()
    (world.store.dir / "cache" / "calendars.json").write_text("{}")
    before = sorted(str(p.relative_to(world.store.dir)) for p in world.store.dir.rglob("*"))
    with collect_lock(world.store.dir) as held:
        out = erase(world, keep_sign_in=keep_sign_in)
    assert held and out["erasure"] == "incomplete" and world.store.epoch() == 0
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
    out = collect_pass(world.auth, world.cb)
    assert world.exchange.calls == [] and world.cb.acked == ["h1"] and OLD_SIGN_IN_TEXT in out["messages"]
    assert world.store.load_active() is None
    world.attempt("h2", token="rt-B")
    out = collect_pass(world.auth, world.cb)
    assert out["promoted"] and world.store.load_active().refresh_token == "rt-B"


def test_an_unreadable_sign_in_file_is_deleted_and_the_erase_is_complete(world):
    world.connect("rt-A")
    world.stage("rt-S")
    with world.unreadable("active"), world.unreadable("staged"):
        out = erase(world)
    assert out["erasure"] == "complete" and left(world) == sorted([LOCK_NAME, EPOCH_NAME])


def test_the_full_erase_leaves_only_the_epoch_and_the_lock(world):
    """The files that can hold a token besides the two slots: a withdrawal set
    left by 0.1.0 and a write temporary a stop left behind; and the notices."""
    world.connect("rt-A")
    world.stage("rt-S")
    world.store.queue_notice("k", "a notice")
    (world.store.dir / "withdraw.json").write_text(json.dumps({"v": 1, "tokens": [{"token": "rt-old", "account": OP}]}))
    (world.store.dir / f".{STAGED_NAME}.tmp").write_text(json.dumps({"refresh_token": "rt-T"}))
    assert {ACTIVE_NAME, STAGED_NAME, NOTICE_NAME, "withdraw.json", f".{STAGED_NAME}.tmp"} <= set(left(world))
    assert erase(world)["erasure"] == "complete" and left(world) == sorted([LOCK_NAME, EPOCH_NAME])


def test_the_data_only_erase_keeps_the_sign_in_and_the_epoch(world):
    world.store.bump_epoch()
    world.connect("rt-A")
    world.stage("rt-S")
    world.store.queue_notice("k", "a notice")
    (world.store.dir / ".oauth_token.staged.json.tmp").write_text("{}")
    (world.store.dir / "cache").mkdir()
    assert erase(world, keep_sign_in=True)["erasure"] == "complete"
    assert left(world) == sorted([LOCK_NAME, ACTIVE_NAME, STAGED_NAME, NOTICE_NAME, EPOCH_NAME])
    assert world.store.epoch() == 1 and world.store.load_active().refresh_token == "rt-A"
    assert world.store.load_staged().refresh_token == "rt-S" and not (world.store.dir / ".oauth_token.staged.json.tmp").exists()


def test_the_data_only_erase_says_what_it_kept_and_promises_no_connection(world, monkeypatch):
    world.connect("rt-A")
    real = erasure._remove

    def refuse_the_sign_in(path):
        if path.name == ACTIVE_NAME:
            raise PermissionError(13, "Permission denied")
        real(path)

    monkeypatch.setattr(erasure, "_remove", refuse_the_sign_in)
    assert erase(world)["erasure"] == "incomplete"                   # the epoch is raised, the sign-in file stays
    monkeypatch.setattr(erasure, "_remove", real)
    out = erase(world, keep_sign_in=True)
    assert out["erasure"] == "complete" and (world.store.dir / ACTIVE_NAME).exists() and world.store.load_active() is None
    assert "sign-in files are kept" in out["report"] and "connected" not in out["report"]


# ── Copied from Gmail's tests/test_erasure.py (7b1f1d2), adapted ──────────

def _populated(tmp_path, *, staged=False):
    store = TokenStore(str(tmp_path))
    store.write_active(Credential("rt-active", "f1", 1.0, OP))
    if staged:
        store.stage("rt-staged", "f2", 2.0, ())
    store.queue_notice("k", "a notice")
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "calendars.json").write_text("{}")
    return store


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_a_file_a_later_version_adds_is_erased_by_default(tmp_path, keep_sign_in):
    store = _populated(tmp_path)
    (tmp_path / "something_new.db").write_text("personal")
    assert erasure.erase(store, keep_sign_in=keep_sign_in)["erasure"] == "complete"
    assert not (tmp_path / "something_new.db").exists()


def test_a_symlink_is_removed_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not ours")
    data = tmp_path / "data"
    data.mkdir()
    (data / "saved").symlink_to(outside)
    result = erasure.erase(TokenStore(str(data)), keep_sign_in=True)
    assert result["erasure"] == "complete"
    assert (outside / "keep.txt").exists()
    assert not (data / "saved").exists()


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_a_deletion_that_fails_is_incomplete_and_the_file_stays(tmp_path, monkeypatch, keep_sign_in):
    store = _populated(tmp_path)
    real = erasure._remove

    def refuse_cache(path):
        if path.name == "cache":
            raise PermissionError(13, "Permission denied")
        real(path)

    monkeypatch.setattr(erasure, "_remove", refuse_cache)
    result = erasure.erase(store, keep_sign_in=keep_sign_in)
    assert result["erasure"] == "incomplete" and "could not delete cache" in result["report"]
    assert (tmp_path / "cache" / "calendars.json").exists()
    if keep_sign_in:
        assert erasure.PERMISSIONS_PAGE not in result["report"]     # the sign-in was kept on purpose
    else:
        assert erasure.PERMISSIONS_PAGE in result["report"] and "every Casa plugin that shares" in result["report"]
