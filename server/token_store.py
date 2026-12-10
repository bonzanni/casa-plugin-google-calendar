"""Durable credential store: one active file, one staged file.

Two phases exist because the account a code authorizes is only knowable AFTER
the exchange. Committing before verification would let a wrong-account consent
destroy a working credential; verifying before any durable write would lose a
credential whose one-use code is already spent. So: stage durably, verify,
promote.

Every write is atomic and crash-durable — temp file, fsync, os.replace, fsync
the directory — because casa's ack is a strict-fsync settlement receipt and
treats the consumer's store as already committed.

Three more things live beside the two slots. The sign-in epoch is a counter a
full erase raises: a stage and a stored sign-in carry the epoch they were made
in, and `load_active` / `load_staged` return only the current epoch's, so
nothing from before an erase is served or promoted after it. A stage's verdict
records, on the stage itself, the decision not to connect it, so a restart
finishes that decision and asks nobody again. The withdrawal set names every
token the plugin stopped using without Google's confirmation that it is
revoked, for the full erase to revoke.

A file that is there and cannot be read is never treated as an empty one: the
readers raise SignInUnreadable.
"""
from __future__ import annotations

import dataclasses
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

ACTIVE_NAME = "oauth_token.json"
STAGED_NAME = "oauth_token.staged.json"
NOTICE_NAME = "pending_notices.json"
EPOCH_NAME = "sign_in_epoch"          # an integer; 0 when absent; no erase deletes it
WITHDRAW_NAME = "withdraw.json"       # {"v": 1, "tokens": [{"token": str, "account": str or null}]}
SCHEMA_VERSION = 3

READ_FAULT_TEXT = ("A Google Calendar sign-in file could not be read just now, so this step stopped. "
                   "Try again in a moment; if it stays that way, run erase_google_calendar.")

# How many times a pending notice may be offered before it is retired for good
# (see "Pending user-facing notices" below). Three covers casa's nudge retrying
# a collect within one process AND a restart or two, without letting a sentence
# repeat forever. Not configurable: there is nothing here worth tuning.
NOTICE_OFFER_LIMIT = 3


class StagedFlowMismatch(RuntimeError):
    """The staged slot no longer holds the flow the caller verified."""


class SignInUnreadable(OSError):
    """A sign-in file is there and the read failed. Not "no sign-in": the file
    may hold a live grant, so the step that needed it stops. str() is always
    READ_FAULT_TEXT, whatever it was given."""

    def __init__(self, *args):
        super().__init__(READ_FAULT_TEXT)


@dataclass(frozen=True)
class Credential:
    refresh_token: str
    flow: str | None
    generation: float | None
    account: str | None
    # The OAuth scopes Google reported granting (v3). Empty for a v1/v2 record,
    # which never stored them: such a credential refreshes without a scope
    # parameter, exactly as it did before scopes were recorded.
    scopes: tuple[str, ...] = ()
    # The sign-in epoch the credential was made in. stage() stamps the current
    # one; write_active, promote and record_verdict keep it.
    epoch: int = 0
    # Read from the staged record, where stage() writes it.
    staged_ts: float = 0.0
    # Staged record only: {"disposition", "message", "account"}, the decision
    # not to connect this stage.
    verdict: dict | None = None


def _tmp_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.tmp")


def _durable_write(path: Path, payload: dict | int) -> None:
    tmp = _tmp_path(path)
    data = json.dumps(payload).encode("utf-8")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _read_verdict(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    disposition, message, account = raw.get("disposition"), raw.get("message"), raw.get("account")
    if not isinstance(disposition, str) or not isinstance(message, str):
        return None
    if account is not None and not isinstance(account, str):
        return None
    return {"disposition": disposition, "message": message, "account": account}


def _read(path: Path) -> Credential | None:
    """The only reader of the two slots.

    A missing file is no credential. A file that is there and cannot be read
    raises SignInUnreadable. Content that is not a credential is None: nothing
    in it can be read by anybody.
    """
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SignInUnreadable() from exc
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    rt = raw.get("refresh_token")
    if not isinstance(rt, str) or not rt:
        return None
    gen = raw.get("generation")
    scopes = raw.get("scopes")
    if not (isinstance(scopes, list) and all(isinstance(x, str) for x in scopes)):
        scopes = []
    epoch = raw.get("epoch")
    staged_ts = raw.get("staged_ts")
    return Credential(
        refresh_token=rt,
        flow=raw.get("flow") if isinstance(raw.get("flow"), str) else None,
        generation=float(gen) if isinstance(gen, (int, float)) else None,
        account=raw.get("account") if isinstance(raw.get("account"), str) else None,
        scopes=tuple(scopes),
        epoch=epoch if type(epoch) is int else 0,
        staged_ts=float(staged_ts) if _is_number(staged_ts) else 0.0,
        verdict=_read_verdict(raw.get("verdict")),
    )


def _staged_payload(cred: Credential) -> dict:
    """The staged record, as stage() and record_verdict() write it."""
    return {
        "v": SCHEMA_VERSION,
        "refresh_token": cred.refresh_token,
        "flow": cred.flow,
        "generation": cred.generation,
        "scopes": list(cred.scopes),
        "staged_ts": cred.staged_ts,
        "epoch": cred.epoch,
        "verdict": cred.verdict,
    }


class TokenStore:
    def __init__(self, data_dir: str):
        self._dir = Path(data_dir)
        self._active = self._dir / ACTIVE_NAME
        self._staged = self._dir / STAGED_NAME
        self._notices = self._dir / NOTICE_NAME
        self._epoch = self._dir / EPOCH_NAME
        self._withdraw = self._dir / WITHDRAW_NAME

    @property
    def dir(self) -> Path:
        return self._dir

    def credential_files(self) -> dict[str, str | None]:
        """Every credential file on disk -> its refresh token, or None when the
        file is there but is not a readable credential.

        Covers the active and staged slots AND their write temporaries: a write
        interrupted between fsync and rename leaves a whole token there. None
        is deliberately not "no token": a file that cannot be read, or cut
        short, may hold a live grant or part of one, and nothing in it can
        prove otherwise. Only a missing file is absent.
        """
        found: dict[str, str | None] = {}
        for slot in (self._active, self._staged):
            for path in (slot, _tmp_path(slot)):
                try:
                    raw = path.read_bytes()
                except FileNotFoundError:
                    continue
                except OSError:
                    found[path.name] = None
                    continue
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = None
                token = parsed.get("refresh_token") if isinstance(parsed, dict) else None
                found[path.name] = token if isinstance(token, str) and token else None
        return found

    # ── The sign-in epoch ──────────────────────────────────────────────────
    # A full erase raises it. Nothing made in an earlier epoch is used again:
    # the two readers below hide it, and the flow acks a link that carries an
    # earlier epoch without exchanging its code.

    def epoch(self) -> int:
        """The current sign-in epoch; 0 when the file is absent.

        SignInUnreadable when the file is there and holds no integer: guessing
        0 would bring a sign-in from before an erase back into use.
        """
        try:
            value = json.loads(self._epoch.read_text())
        except FileNotFoundError:
            return 0
        except (OSError, ValueError) as exc:
            raise SignInUnreadable() from exc
        if type(value) is not int:
            raise SignInUnreadable()
        return value

    def bump_epoch(self) -> int:
        """Raise the epoch, durably. Returns the new one."""
        n = self.epoch() + 1
        self._dir.mkdir(parents=True, exist_ok=True)
        _durable_write(self._epoch, n)
        return n

    def load_stored(self, slot: str) -> Credential | None:
        """What the `"active"` or `"staged"` file holds, whatever its epoch."""
        return _read({"active": self._active, "staged": self._staged}[slot])

    def _load_current(self, slot: str) -> Credential | None:
        cred = self.load_stored(slot)
        if cred is None or cred.epoch != self.epoch():
            return None
        return cred

    def load_active(self) -> Credential | None:
        """The stored sign-in; None when its epoch is not the current one."""
        return self._load_current("active")

    def load_staged(self) -> Credential | None:
        """The stage; None when its epoch is not the current one."""
        return self._load_current("staged")

    def stage(self, refresh_token: str, flow: str, minted_ts: float | None,
              scopes: tuple[str, ...]) -> None:
        cred = Credential(
            refresh_token, flow,
            # Normalized here, once: casa permits a null mint clock, and a null
            # generation would make the supersession tuple incomparable.
            minted_ts if minted_ts is not None else 0.0,
            None, tuple(scopes), epoch=self.epoch(), staged_ts=time.time())
        self._dir.mkdir(parents=True, exist_ok=True)
        _durable_write(self._staged, _staged_payload(cred))

    def promote(self, expected_flow: str, account: str) -> Credential:
        """Re-read the stage and refuse unless it still holds `expected_flow`.

        Binding promotion to an identity is what stops a slot replaced by a
        concurrent pass from being promoted under another flow's verified
        account. Refusal mutates nothing.
        """
        staged = self.load_staged()
        if staged is None or staged.flow != expected_flow:
            raise StagedFlowMismatch(
                "staged credential is absent or belongs to a different flow"
            )
        cred = Credential(
            refresh_token=staged.refresh_token,
            flow=staged.flow,
            generation=staged.generation,
            account=account,
            scopes=staged.scopes,
            epoch=staged.epoch,
        )
        self.write_active(cred)
        self.discard_staged()
        return cred

    def record_verdict(self, flow: str, disposition: str, message: str,
                       account: str | None = None) -> Credential:
        """Write on the stage the decision not to connect it; every other
        field stays. Refuses as promote does, and then changes nothing.

        The verdict is written before anything is done about it, so a process
        stopped part-way finishes the same decision and never asks Google
        again, whose second answer could differ.
        """
        staged = self.load_staged()
        if staged is None or staged.flow != flow:
            raise StagedFlowMismatch(
                "staged credential is absent or belongs to a different flow"
            )
        cred = dataclasses.replace(staged, verdict={
            "disposition": disposition, "message": message, "account": account})
        _durable_write(self._staged, _staged_payload(cred))
        return cred

    def write_active(self, cred: Credential) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "v": SCHEMA_VERSION,
            "refresh_token": cred.refresh_token,
            "flow": cred.flow,
            "generation": cred.generation,
            "account": cred.account,
            "scopes": list(cred.scopes),
            "epoch": cred.epoch,
            "committed_ts": time.time(),
        }
        _durable_write(self._active, payload)

    def discard_staged(self) -> None:
        try:
            os.unlink(self._staged)
        except FileNotFoundError:
            return
        _fsync_dir(self._dir)

    def remove_active(self) -> None:
        try:
            os.unlink(self._active)
        except FileNotFoundError:
            return
        _fsync_dir(self._dir)

    # ── The withdrawal set ─────────────────────────────────────────────────
    # Every token the plugin stopped using without Google's confirmation that
    # it is revoked. The full erase revokes each and drops it. One entry per
    # token; the account is the one Google named for it, None when it named
    # none. The caller holds collect.lock.

    def withdrawals(self) -> list[dict]:
        """`[{"token", "account"}]`; [] when the file is absent.

        SignInUnreadable when the file is there and the read failed: an empty
        answer would let add_withdrawal overwrite tokens that are still live.
        Content that is not the set is [], as in `_read`: nothing in it can be
        read.
        """
        try:
            raw = json.loads(self._withdraw.read_text())
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise SignInUnreadable() from exc
        except ValueError:
            return []
        items = raw.get("tokens") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return []
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            token, account = item.get("token"), item.get("account")
            if not isinstance(token, str) or not token:
                continue
            out.append({"token": token,
                        "account": account if isinstance(account, str) else None})
        return out

    def add_withdrawal(self, token: str, account: str | None = None) -> None:
        """Add `token` to the set; a token already in it stays as it is."""
        entries = self.withdrawals()
        if any(entry["token"] == token for entry in entries):
            return
        self._write_withdrawals(entries + [{"token": token, "account": account}])

    def drop_withdrawal(self, token: str) -> None:
        """Take `token` out of the set."""
        entries = self.withdrawals()
        kept = [entry for entry in entries if entry["token"] != token]
        if len(kept) != len(entries):
            self._write_withdrawals(kept)

    def _write_withdrawals(self, entries: list[dict]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        _durable_write(self._withdraw, {"v": 1, "tokens": entries})

    # ── Pending user-facing notices ────────────────────────────────────────
    # A flow can be resolved with nobody listening — startup recovery settles
    # and ACKS a stage, and casa's ack tears the attempt down, so the next
    # collect finds nothing left to report. The outcome would be lost exactly
    # in the cases the user most needs told (wrong account, dead flow). These
    # calls give the resolver somewhere durable to leave the sentence.
    #
    # Delivery is deliberately AT-LEAST-ONCE. Showing "that authorization was
    # granted by the wrong account" twice is a nuisance; never showing it is
    # the bug this file exists to prevent.
    #
    # There is no acknowledgement on this tool surface: returning a sentence
    # from google_calendar_auth_collect is not evidence that the response
    # reached the agent, and neither is a later pass — casa's nudge carries a
    # six-dispatch budget, so a retried collect in the SAME process is ordinary
    # behaviour, not a signal that the previous one landed. Nothing observable
    # here can confirm delivery, so nothing here pretends to. Instead each
    # notice carries a durable count of how many times it has been OFFERED:
    #
    #   peek_notices()           returns everything under the limit, removing
    #                            and counting nothing
    #   record_notices_offered() called ONLY after the pass returned them;
    #                            counts one offer against each and drops those
    #                            that have now reached NOTICE_OFFER_LIMIT
    #
    # The count is durable, so restarts neither reset it nor exempt anything:
    # a notice is offered at most NOTICE_OFFER_LIMIT times across any sequence
    # of passes and restarts, and then never again. Nothing else removes a
    # notice — in particular, "a later pass ran" never does.
    #
    # Each notice carries a key — flow + disposition — so re-queueing the same
    # outcome (a settlement whose ack failed, settled again next startup) is a
    # no-op instead of a second identical sentence.

    def queue_notice(self, key: str, message: str) -> None:
        """Durably record a user-facing outcome, at most once per `key`.

        Callers MUST write the notice BEFORE the ack it describes: the ack is a
        settlement receipt that tears the flow down, so a notice written after
        it is lost by any crash in between — which is the very scenario it
        exists for.
        """
        records = self._load_records()
        if any(r["key"] == key for r in records):
            return
        self._dir.mkdir(parents=True, exist_ok=True)
        self._write_records(
            records + [{"key": key, "message": message, "offered": 0}]
        )

    def peek_notices(self) -> list[str]:
        """Every notice still owed the user. Removes nothing, counts nothing.

        Read must not be destructive: the caller may still fail before it has
        delivered what it read. Call under the collect lock.
        """
        return [r["message"] for r in self._load_records()
                if r["offered"] < NOTICE_OFFER_LIMIT]

    def record_notices_offered(self) -> None:
        """Count one offer against every notice a completed pass returned, and
        retire those that have now been offered NOTICE_OFFER_LIMIT times.

        Call ONLY once the pass has returned normally with the notices in hand:
        counting at peek time would let any later failure in that pass burn an
        offer nobody ever read.
        """
        records = self._load_records()
        if not records:
            return
        for record in records:
            record["offered"] += 1
        self._write_records(
            [r for r in records if r["offered"] < NOTICE_OFFER_LIMIT]
        )

    def _load_records(self) -> list[dict]:
        try:
            raw = json.loads(self._notices.read_text())
        except (OSError, ValueError):
            return []
        if not isinstance(raw, dict):
            return []
        items = raw.get("notices")
        if not isinstance(items, list):
            return []
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            key, message = item.get("key"), item.get("message")
            if not isinstance(key, str) or not isinstance(message, str) or not message:
                continue
            offered = item.get("offered")
            out.append({
                "key": key,
                "message": message,
                # A missing or nonsense count reads as "never offered": the
                # at-least-once bias says re-offer, never silently retire.
                "offered": offered if isinstance(offered, int)
                and not isinstance(offered, bool) and offered >= 0 else 0,
            })
        return out

    def _write_records(self, records: list[dict]) -> None:
        if not records:
            try:
                os.unlink(self._notices)
            except FileNotFoundError:
                return
            _fsync_dir(self._dir)
            return
        _durable_write(self._notices, {"v": SCHEMA_VERSION, "notices": records})
