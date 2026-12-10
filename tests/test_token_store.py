# tests/test_token_store.py
import dataclasses
import json
import os
import pytest
import stat
from pathlib import Path

from token_store import (EPOCH_NAME, READ_FAULT_TEXT, STAGED_NAME, WITHDRAW_NAME, SignInUnreadable,
                         StagedFlowMismatch, TokenStore)

OP = "operator@example.com"


def store(tmp_path):
    from token_store import TokenStore
    return TokenStore(str(tmp_path))


def test_load_active_absent_returns_none(tmp_path):
    assert store(tmp_path).load_active() is None


def test_stage_then_load_staged_roundtrips(tmp_path):
    s = store(tmp_path)
    s.stage("rt-1", "a" * 64, 123.5, ())
    got = s.load_staged()
    assert got.refresh_token == "rt-1"
    assert got.flow == "a" * 64
    assert got.generation == 123.5
    assert got.account is None


def test_stage_normalizes_null_minted_ts_to_zero(tmp_path):
    """Casa legitimately reports minted_ts: null; persisting None would make the
    (generation, flow) supersession tuple incomparable."""
    s = store(tmp_path)
    s.stage("rt-1", "a" * 64, None, ())
    assert s.load_staged().generation == 0.0


def test_stage_writes_atomically_leaving_no_temp(tmp_path):
    s = store(tmp_path)
    s.stage("rt-1", "a" * 64, 1.0, ())
    names = [p.name for p in Path(tmp_path).iterdir()]
    assert names == ["oauth_token.staged.json"]


def test_write_fsyncs_the_file_before_replacing_and_the_dir_after(tmp_path, monkeypatch):
    """Casa's ack is a strict-fsync settlement receipt: it treats this store as
    already committed. The order — fsync the data, THEN publish it by rename,
    THEN fsync the directory entry — is the whole guarantee, and a refactor to
    path.write_text() would silently destroy it."""
    import token_store
    real_fsync, real_replace = os.fsync, os.replace
    calls = []

    def spy_fsync(fd):
        kind = "dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        calls.append(f"fsync:{kind}")
        return real_fsync(fd)

    def spy_replace(src, dst):
        calls.append("replace")
        return real_replace(src, dst)

    monkeypatch.setattr(token_store.os, "fsync", spy_fsync)
    monkeypatch.setattr(token_store.os, "replace", spy_replace)

    store(tmp_path).write_active(_cred("rt-x", "a" * 64, 1.0, "a@b.c"))

    assert calls == ["fsync:file", "replace", "fsync:dir"]


def test_a_crash_between_temp_write_and_replace_leaves_the_previous_file_intact(
        tmp_path, monkeypatch):
    import token_store
    s = store(tmp_path)
    s.write_active(_cred("rt-old", "a" * 64, 1.0, "old@example.com"))

    def crash(src, dst):
        raise OSError("power cut")
    monkeypatch.setattr(token_store.os, "replace", crash)

    with pytest.raises(OSError):
        s.write_active(_cred("rt-new", "b" * 64, 2.0, "new@example.com"))

    survivor = s.load_active()
    assert survivor.refresh_token == "rt-old"
    assert survivor.account == "old@example.com"


def test_promote_moves_staged_to_active_with_account(tmp_path):
    s = store(tmp_path)
    s.stage("rt-1", "a" * 64, 7.0, ())
    cred = s.promote("a" * 64, "user@example.com")

    assert cred.account == "user@example.com"
    assert cred.refresh_token == "rt-1"
    assert cred.generation == 7.0
    assert s.load_active().account == "user@example.com"
    assert s.load_staged() is None
    assert not (Path(tmp_path) / "oauth_token.staged.json").exists()


def test_promote_refuses_when_staged_flow_changed(tmp_path):
    """Guards against a slot replaced under a concurrent verifier."""
    from token_store import StagedFlowMismatch
    s = store(tmp_path)
    s.stage("rt-other", "b" * 64, 7.0, ())
    with pytest.raises(StagedFlowMismatch):
        s.promote("a" * 64, "user@example.com")


def test_promote_refusal_leaves_stage_and_active_untouched(tmp_path):
    from token_store import StagedFlowMismatch
    s = store(tmp_path)
    s.write_active(_cred("rt-old", "c" * 64, 1.0, "old@example.com"))
    s.stage("rt-other", "b" * 64, 7.0, ())
    with pytest.raises(StagedFlowMismatch):
        s.promote("a" * 64, "user@example.com")

    assert s.load_staged().refresh_token == "rt-other"
    assert s.load_active().refresh_token == "rt-old"


def test_promote_with_no_stage_raises_mismatch(tmp_path):
    from token_store import StagedFlowMismatch
    with pytest.raises(StagedFlowMismatch):
        store(tmp_path).promote("a" * 64, "user@example.com")


def _cred(rt, flow, gen, account):
    from token_store import Credential
    return Credential(refresh_token=rt, flow=flow, generation=gen, account=account)


def test_discard_staged_is_idempotent(tmp_path):
    s = store(tmp_path)
    s.discard_staged()
    s.stage("rt-1", "a" * 64, 1.0, ())
    s.discard_staged()
    s.discard_staged()
    assert s.load_staged() is None


def test_legacy_v1_file_loads_with_absent_flow_and_generation(tmp_path):
    (Path(tmp_path) / "oauth_token.json").write_text(json.dumps({"refresh_token": "rt-legacy"}))
    got = store(tmp_path).load_active()
    assert got.refresh_token == "rt-legacy"
    assert got.flow is None
    assert got.generation is None
    assert got.account is None


def test_malformed_active_file_loads_as_none(tmp_path):
    (Path(tmp_path) / "oauth_token.json").write_text("{not json")
    assert store(tmp_path).load_active() is None


def test_active_file_without_refresh_token_loads_as_none(tmp_path):
    (Path(tmp_path) / "oauth_token.json").write_text(json.dumps({"v": 2}))
    assert store(tmp_path).load_active() is None


def test_write_active_roundtrips_v2_schema(tmp_path):
    s = store(tmp_path)
    s.write_active(_cred("rt-x", "d" * 64, 42.0, "a@b.c"))
    raw = json.loads((Path(tmp_path) / "oauth_token.json").read_text())
    assert raw["v"] == 3
    assert raw["flow"] == "d" * 64
    assert raw["generation"] == 42.0
    assert "committed_ts" in raw


def test_files_written_with_0o600_permissions(tmp_path):
    """Credential files hold refresh tokens: they must be written 0o600."""
    s = store(tmp_path)
    s.stage("rt-1", "a" * 64, 1.0, ())
    staged_path = Path(tmp_path) / "oauth_token.staged.json"
    assert stat.S_IMODE(os.stat(staged_path).st_mode) == 0o600

    s.write_active(_cred("rt-x", "b" * 64, 2.0, "a@b.c"))
    active_path = Path(tmp_path) / "oauth_token.json"
    assert stat.S_IMODE(os.stat(active_path).st_mode) == 0o600


def test_remove_active_is_idempotent(tmp_path):
    s = store(tmp_path)
    s.remove_active()
    s.write_active(_cred("rt-x", None, None, "a@b.c"))
    s.remove_active()
    assert s.load_active() is None


# ── Pending notices ────────────────────────────────────────────────────────

def test_queued_notices_survive_a_new_store_instance(tmp_path):
    """The point of the file: the process that queued it is gone."""
    store(tmp_path).queue_notice("k1", "first")
    store(tmp_path).queue_notice("k2", "second")
    assert store(tmp_path).peek_notices() == ["first", "second"]


def test_queueing_the_same_key_twice_produces_one_notice(tmp_path):
    """A settlement whose ack failed is settled again by the next startup. The
    user must not be told the identical thing twice for the identical flow."""
    s = store(tmp_path)
    s.queue_notice("flow:terminal", "that authorization is dead")
    s.queue_notice("flow:terminal", "that authorization is dead")
    assert s.peek_notices() == ["that authorization is dead"]


def test_peeking_removes_nothing(tmp_path):
    """Read must not be destructive: the caller may still fail before it has
    delivered what it read. Peek counts nothing either — only a completed pass
    counts, via record_notices_offered()."""
    s = store(tmp_path)
    s.queue_notice("k", "still here")
    assert s.peek_notices() == ["still here"]
    assert s.peek_notices() == ["still here"]
    assert s.peek_notices() == ["still here"]
    assert (Path(tmp_path) / "pending_notices.json").exists()


def test_a_notice_is_not_removed_by_a_later_pass(tmp_path):
    """A completed pass is NOT evidence that its response reached anyone,
    so the pass after it must not purge what the first one merely returned.
    Only exhausting the offer budget removes a notice."""
    from token_store import NOTICE_OFFER_LIMIT
    s = store(tmp_path)
    s.queue_notice("k", "wrong account")

    assert s.peek_notices() == ["wrong account"]
    s.record_notices_offered()

    for _ in range(NOTICE_OFFER_LIMIT - 1):
        assert s.peek_notices() == ["wrong account"], \
            "a later pass must not retire a notice it did not deliver"
        s.record_notices_offered()


def test_a_notice_is_offered_at_most_the_limit_then_never_again(tmp_path):
    """At-least-once must not become forever. The count is durable, so a
    fresh TokenStore — which is all a restart is, now that no process identity
    survives anywhere — resumes the budget instead of resetting it."""
    from token_store import NOTICE_OFFER_LIMIT
    store(tmp_path).queue_notice("k", "wrong account")

    offers = 0
    for _ in range(NOTICE_OFFER_LIMIT + 5):
        # A new instance every round: each pass is a "restarted" process.
        s = store(tmp_path)
        offers += len(s.peek_notices())
        s.record_notices_offered()

    assert offers == NOTICE_OFFER_LIMIT
    assert store(tmp_path).peek_notices() == []
    assert not (Path(tmp_path) / "pending_notices.json").exists()


def test_requeueing_an_offered_notice_neither_duplicates_it_nor_resets_it(tmp_path):
    """A settlement whose ack failed is settled again by the next startup,
    which re-queues the identical flow:disposition. That must stay a no-op —
    not a second copy, and not a fresh offer budget for the first."""
    from token_store import NOTICE_OFFER_LIMIT
    s = store(tmp_path)
    s.queue_notice("flow:wrong_account", "wrong account")
    assert s.peek_notices() == ["wrong account"]
    s.record_notices_offered()

    s.queue_notice("flow:wrong_account", "wrong account")
    assert s.peek_notices() == ["wrong account"], "one copy, still owed"

    offers = 1
    while s.peek_notices():
        offers += 1
        s.record_notices_offered()
    assert offers == NOTICE_OFFER_LIMIT, "the re-queue must not extend the budget"


def test_recording_with_nothing_pending_is_not_an_error(tmp_path):
    store(tmp_path).record_notices_offered()
    assert store(tmp_path).peek_notices() == []


def test_peeking_nothing_is_not_an_error(tmp_path):
    assert store(tmp_path).peek_notices() == []


def test_an_unreadable_notice_file_is_ignored_not_fatal(tmp_path):
    (Path(tmp_path) / "pending_notices.json").write_text("{not json")
    assert store(tmp_path).peek_notices() == []


def test_a_notice_with_no_recorded_count_is_treated_as_never_offered(tmp_path):
    """At-least-once bias: a record whose count is missing or nonsense must
    re-offer, never silently retire."""
    (Path(tmp_path) / "pending_notices.json").write_text(json.dumps(
        {"v": 2, "notices": [{"key": "k", "message": "wrong account"},
                             {"key": "j", "message": "dead flow",
                              "offered": "lots"}]}
    ))
    assert store(tmp_path).peek_notices() == ["wrong account", "dead flow"]


ALL_SCOPES = (
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.settings.basic",
)


def test_v2_credential_loads_with_empty_scopes(tmp_path):
    (Path(tmp_path) / "oauth_token.json").write_text(json.dumps({
        "v": 2, "refresh_token": "rt-v2", "flow": "a" * 64, "generation": 5.0,
        "account": "a@b.c", "committed_ts": 1.0}))
    got = store(tmp_path).load_active()
    assert got.refresh_token == "rt-v2"
    assert got.account == "a@b.c"
    assert got.scopes == ()


def test_stage_records_scopes_and_promote_carries_them(tmp_path):
    s = store(tmp_path)
    s.stage("rt-1", "a" * 64, 1.0, ALL_SCOPES)
    assert s.load_staged().scopes == ALL_SCOPES

    promoted = s.promote("a" * 64, "a@b.c")

    assert promoted.scopes == ALL_SCOPES
    assert s.load_active().scopes == ALL_SCOPES
    raw = json.loads((Path(tmp_path) / "oauth_token.json").read_text())
    assert raw["v"] == 3
    assert raw["scopes"] == list(ALL_SCOPES)


def test_malformed_scopes_load_as_empty(tmp_path):
    (Path(tmp_path) / "oauth_token.json").write_text(json.dumps({
        "v": 3, "refresh_token": "rt", "scopes": "gmail.modify"}))
    assert store(tmp_path).load_active().scopes == ()


# ── The sign-in epoch, a stage's verdict and the withdrawal set ────────────

def refuse(monkeypatch, name):
    """Reading a file called `name` fails as a file the process may not read
    does; every other file reads as before."""
    real_text, real_bytes = Path.read_text, Path.read_bytes

    def read_text(self, *args, **kwargs):
        if self.name == name:
            raise PermissionError(13, "Permission denied")
        return real_text(self, *args, **kwargs)

    def read_bytes(self, *args, **kwargs):
        if self.name == name:
            raise PermissionError(13, "Permission denied")
        return real_bytes(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)


def test_epoch_starts_at_zero_and_bumps_durably(tmp_path):
    s = store(tmp_path)
    assert s.epoch() == 0 and s.bump_epoch() == 1 and TokenStore(str(tmp_path)).epoch() == 1


def test_an_epoch_file_without_an_integer_cannot_be_read(tmp_path):
    (tmp_path / EPOCH_NAME).write_text('"1"')
    with pytest.raises(SignInUnreadable):
        store(tmp_path).epoch()


def test_an_epoch_file_that_cannot_be_read_is_not_epoch_zero(tmp_path, monkeypatch):
    s = store(tmp_path)
    s.bump_epoch()
    refuse(monkeypatch, EPOCH_NAME)
    with pytest.raises(SignInUnreadable) as info:
        s.epoch()
    assert str(info.value) == READ_FAULT_TEXT


def test_stage_stamps_the_epoch_and_promote_keeps_it(tmp_path):
    s = store(tmp_path)
    s.bump_epoch()
    s.bump_epoch()
    s.stage("rt-1", "a" * 64, 1.0, ())
    assert s.load_staged().epoch == 2 and s.load_staged().staged_ts > 0
    assert s.promote("a" * 64, OP).epoch == 2 and s.load_active().epoch == 2


def test_readers_hide_a_credential_of_another_epoch(tmp_path):
    s = store(tmp_path)
    s.stage("rt-1", "a" * 64, 1.0, ())
    s.promote("a" * 64, OP)
    s.stage("rt-2", "b" * 64, 2.0, ())
    s.bump_epoch()
    assert s.load_active() is None and s.load_staged() is None
    assert s.load_stored("active").refresh_token == "rt-1" and s.load_stored("staged").refresh_token == "rt-2"


def test_a_sign_in_file_that_cannot_be_read_is_not_an_empty_one(tmp_path, monkeypatch):
    s = store(tmp_path)
    s.stage("rt-1", "a" * 64, 1.0, ())
    refuse(monkeypatch, STAGED_NAME)
    with pytest.raises(SignInUnreadable) as info:
        s.load_staged()
    assert str(info.value) == READ_FAULT_TEXT


def test_record_verdict_keeps_every_field_and_adds_the_verdict(tmp_path):
    s = store(tmp_path)
    s.bump_epoch()
    s.stage("rt-1", "a" * 64, 7.0, ("openid",))
    before = s.load_staged()
    after = s.record_verdict("a" * 64, "no_account", "m", None)
    assert after == dataclasses.replace(before, verdict={"disposition": "no_account", "message": "m", "account": None})
    assert TokenStore(str(tmp_path)).load_staged() == after
    with pytest.raises(StagedFlowMismatch):
        s.record_verdict("b" * 64, "no_account", "m")


def test_the_withdrawal_set_holds_each_token_once(tmp_path):
    s = store(tmp_path)
    assert s.withdrawals() == []
    s.add_withdrawal("rt-1")
    s.add_withdrawal("rt-1", "jo@example.org")
    s.add_withdrawal("rt-2", "jo@example.org")
    s.add_withdrawal("rt-3")                                 # a second grant whose account Google did not name
    assert TokenStore(str(tmp_path)).withdrawals() == [{"token": "rt-1", "account": None},
                                                      {"token": "rt-2", "account": "jo@example.org"},
                                                      {"token": "rt-3", "account": None}]
    assert json.loads((tmp_path / WITHDRAW_NAME).read_text())["v"] == 1
    s.drop_withdrawal("rt-1")
    assert TokenStore(str(tmp_path)).withdrawals() == [{"token": "rt-2", "account": "jo@example.org"},
                                                      {"token": "rt-3", "account": None}]


def test_a_withdrawal_set_that_cannot_be_read_is_not_an_empty_one(tmp_path, monkeypatch):
    s = store(tmp_path)
    s.add_withdrawal("rt-1")
    refuse(monkeypatch, WITHDRAW_NAME)
    with pytest.raises(SignInUnreadable):
        s.withdrawals()
    with pytest.raises(SignInUnreadable):
        s.add_withdrawal("rt-2")
