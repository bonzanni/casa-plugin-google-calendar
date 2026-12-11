"""Orchestration for the casa-callback OAuth flow.

Holds the collect lock, parses casa's relayed query, starts a flow, and runs
the collect pass. Everything that decides ORDER lives here; `auth` owns the
OAuth protocol, `token_store` owns durability, `casa_callback` owns the spool.

What is accepted, and not handled here:

- A `stage()` that fails after the exchange leaves the token unrecorded. It
  may be in the write's temp file, which a full erase revokes and the next
  `stage()` overwrites.
- A process stopped between Google's answer to the exchange and `stage()`'s
  first write loses that token, as in Gmail. Every OAuth client holds a
  just-issued token only in memory there: the code is spent, nothing names
  the token, and a later full erase can report complete while it works. The
  permissions page every erase report names is the operator's check. A record
  of an exchange in progress was declined: a spent code cannot tell whether a
  token was issued, so the record would keep every later erase incomplete
  with no way out but that page.
- A damaged stored file holds no token anybody can read.
- A sign-in Google cannot verify for five minutes is dropped, also when
  Google was only out of reach.
- A collection stopped between discarding a stage and answering loses that
  answer's sentence, as in Gmail.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from auth import (ExchangeConfigError, ExchangeRetryable, ExchangeTerminal,
                  RefreshTerminal, missing_scopes)
from casa_callback import attempt_order
from token_store import SignInUnreadable, StagedFlowMismatch

LOCK_NAME = "collect.lock"

# A stage Google cannot verify is kept this long, then dropped.
STAGE_VERIFY_LIMIT_S = 300.0

RETRY_TEXT = "Google could not verify that sign-in yet. Try again in a few minutes."
DROPPED_TEXT = "Google could not verify an earlier sign-in within five minutes, so it was dropped."
OLD_SIGN_IN_TEXT = ("A sign-in result that may date from before Google Calendar was erased was discarded. "
                    "Run setup_google_calendar to see whether anything is needed.")
WRONG_ACCOUNT_TEXT = ("That sign-in was made by {account}, but this plugin was configured for {configured} "
                      "when it was checked, so it was not connected. Run setup_google_calendar and sign in with "
                      "the configured account.")
NO_ACCOUNT_TEXT = ("Google did not say which account signed in, so it was not connected. "
                   "Run setup_google_calendar and sign in with the configured account.")

REVOKE_URI = "https://oauth2.googleapis.com/revoke"


class MalformedCallback(ValueError):
    """The provider's query is not a usable single code or single error."""


_LOCK_POLL_S = 0.05


@contextmanager
def collect_lock(data_dir, wait: float = 0.0):
    """Serialize the collect pass and credential recovery.

    Both touch the single staged slot, so they must not interleave. server's
    `_tool` runs every tool on the event-loop thread, so two tool calls cannot
    overlap in-process; this guards a second server process and any change to
    that.

    Yields True when held, False when another holder has it. Contention is a
    no-op for the caller — never a second held-journal recovery.

    `wait` > 0 keeps trying for that many seconds before giving up. A holder is
    another process's recovery or collect pass, which ends after a token
    refresh or two, so the caller that needs the credential can afford to wait
    it out rather than fail.
    """
    directory = Path(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
            if time.monotonic() >= deadline:
                break
            time.sleep(_LOCK_POLL_S)
        yield acquired
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def parse_callback_query(pairs) -> tuple[str | None, str | None]:
    """Extract exactly one `code` OR one `error` from casa's ordered pair list.

    Casa preserves duplicate keys and their order on purpose, so this is a list
    of [key, value] lists, NOT a mapping — a dict() would let a duplicate
    shadow the real value.
    """
    if not isinstance(pairs, list):
        raise MalformedCallback("callback query is not a list of pairs")
    codes, errors = [], []
    for pair in pairs:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        key, value = pair[0], pair[1]
        if key == "code":
            codes.append(value)
        elif key == "error":
            errors.append(value)
    if len(codes) > 1 or len(errors) > 1:
        raise MalformedCallback("callback query carries a duplicated code or error")
    if codes and errors:
        raise MalformedCallback("callback query carries both a code and an error")
    if not codes and not errors:
        raise MalformedCallback("callback query carries neither a code nor an error")
    if codes:
        if not codes[0]:
            raise MalformedCallback("callback query carries an empty code")
        return codes[0], None
    if not errors[0]:
        raise MalformedCallback("callback query carries an empty error")
    return None, errors[0]


MINT_META = {"kind": "google-calendar-oauth", "v": 1}     # start() adds "epoch": auth.store.epoch()


def attempt_epoch(rec: dict) -> int:
    """The sign-in epoch a link was minted in: `rec["meta"]["epoch"]` when it
    is an int, else 0 (the record does not say which epoch)."""
    meta = rec.get("meta")
    if isinstance(meta, dict) and type(meta.get("epoch")) is int:
        return meta["epoch"]
    return 0


def revoke_token(token: str, timeout: float = 15.0) -> tuple[str, str]:
    """Ask Google to revoke `token`: ``(outcome, detail)``.

    ``revoked`` on 200. ``already_invalid`` on 400 ``invalid_token`` — Google's
    answer for a token that is revoked or expired, so no grant is live either
    way. Everything else, transport failures included, is ``failed``: the grant
    may still be live, and only a confirmed answer may say otherwise.
    """
    body = urllib.parse.urlencode({"token": token}).encode()
    req = urllib.request.Request(REVOKE_URI, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
    except urllib.error.HTTPError as exc:
        try:
            parsed = json.loads(exc.read().decode())
        except Exception:
            parsed = None
        code = parsed.get("error") if isinstance(parsed, dict) else None
        if exc.code == 400 and code == "invalid_token":
            return "already_invalid", ""
        return "failed", f"Google answered {exc.code} {code or ''}".strip()
    except (urllib.error.URLError, OSError) as exc:
        return "failed", f"could not reach Google ({exc})"
    if status == 200:
        return "revoked", ""
    return "failed", f"Google answered {status}"


def give_up(auth, token: str, account: str | None, *, revoke) -> None:
    """The one rule for a token the plugin lets go of.

    The configured account's token, or one whose account is not known, goes
    into the withdrawal set and is NOT revoked here: a revoke may withdraw the
    whole grant, and so end a sign-in that is in use. The full erase revokes
    the set. Another account's token is revoked once, now; it goes into the
    set only when that revoke fails.

    Nothing is caught: a set that cannot be written stops the step. Call under
    the collect lock.
    """
    if not account or account.lower() == auth.subject_email.lower():
        auth.store.add_withdrawal(token, account)
        return
    outcome, _detail = revoke(token)
    if outcome == "failed":
        auth.store.add_withdrawal(token, account)


def start(auth, cb) -> dict:
    """Mint a state into the spool and build the Google authorization URL.

    No local flow store: only a state we minted can produce a result, and the
    result's filename IS that state's hash, so CSRF protection is structural.

    The link carries the sign-in epoch it was minted in; the collect pass
    exchanges only a link of the current epoch. Takes no lock.
    """
    route = cb.resolve()
    state = secrets.token_urlsafe(32)
    cb.mint(state, {**MINT_META, "epoch": auth.store.epoch()})
    return {
        "auth_url": auth.build_auth_url(route.redirect_uri, state),
        "redirect_uri": route.redirect_uri,
        # Delivery-neutral: `setup_google_calendar` hands `auth_url` to Casa,
        # which posts it and alone can say whether it arrived. The browser
        # warning still travels with it. Its failure is the one this flow
        # cannot see: Google refuses OAuth inside an embedded browser, so no
        # callback ever arrives and there is nothing to collect or report.
        "instructions": (
            "An authorization link for the user was handed to Casa, which "
            "reports whether it reached their chat. It must be opened in a "
            "real browser — not Telegram's or another chat app's built-in "
            "browser, which Google refuses to run OAuth sign-in in; "
            "long-press the link and choose 'Open in Chrome'/'Open in "
            "Safari', or copy it across. Then grant access. When the browser "
            "shows 'Response received', the user is done — I'll be notified "
            "automatically and will finish the setup. If Google reports "
            "redirect_uri_mismatch, register the redirect_uri above with the "
            "OAuth client."
        ),
    }


def reconcile_stage(auth, cb, notify: bool = False, *, revoke=None) -> tuple[str, str]:
    """Step 0. Resolve the single staged slot before any attempt is considered.

    A stage does not only appear after a crash — a userinfo timeout leaves one
    behind in a perfectly healthy process. Since no flow may be exchanged while
    a stage exists, every stage must reach a decision here.

    Returns (outcome, message) with outcome in {none, promoted, settled, retain}.

    A stage that is not connected is dropped in one fixed order: its verdict
    is written on it, its token is given up, the notice is queued, the flow is
    acked, the stage is discarded. A process stopped anywhere in that order
    finds the verdict on its next pass and finishes the same decision without
    asking Google again, whose second answer could differ.

    `notify` is the ROUTING decision for the message, and belongs here because
    ordering does: when the caller has no live channel to the user (credential
    recovery), every message that accompanies an ack is persisted BEFORE that
    ack, so a later collect can still say what happened. `collect_pass` relays
    its own return value, so it leaves notify False.

    `revoke=None` means `revoke_token`, looked up when this runs.
    """
    revoke = revoke if revoke is not None else revoke_token
    staged = auth.store.load_staged()
    if staged is None or not staged.flow:
        return "none", ""

    active = auth.store.load_active()
    if active is not None and active.flow == staged.flow:
        # Post-promote residue: the flow already committed.
        auth.store.discard_staged()
        return "none", ""

    def drop(disposition: str, message: str, account: str | None = None) -> tuple[str, str]:
        """Verdict, give_up, notice, ack, discard: in that order.

        The notice is keyed by flow + disposition, and not by chance: an ack
        that fails leaves the stage in place, so the next recovery reaches
        this same disposition for this same flow and would otherwise queue
        the identical sentence a second time. Ack BEFORE unlink, so a
        successor never finds a journal with no disposition; the notice
        BEFORE the ack, so the sentence outlives the teardown.
        """
        if staged.verdict is None:
            auth.store.record_verdict(staged.flow, disposition, message, account)
        # A terminal token too: `invalid_grant` may only mean this client is
        # not the one it was issued to, and then it still works for that one.
        give_up(auth, staged.refresh_token, account, revoke=revoke)
        if notify:
            auth.store.queue_notice(f"{staged.flow}:{disposition}", message)
        cb.ack(staged.flow)
        auth.store.discard_staged()
        return "settled", message

    if staged.verdict is not None:                                    # decided before a stop: finish, ask nobody
        return drop(staged.verdict["disposition"], staged.verdict["message"], staged.verdict["account"])

    missing = missing_scopes(staged.scopes)
    if missing:
        # The user unticked a permission on Google's consent screen. Promoting
        # would replace a working credential with one that cannot do the job,
        # so the active credential stays and the stage goes. Decided from the
        # recorded grant alone — no refresh.
        names = ", ".join(scope.rsplit("/", 1)[-1] for scope in missing)
        return drop("missing_scopes", f"That authorization did not grant every Google Calendar permission this "
                    f"plugin needs (missing: {names}). Nothing was changed. Please authorize again and leave "
                    "every permission ticked.")

    try:
        account = auth.refresh_and_verify(staged.refresh_token)
    except RefreshTerminal as exc:
        # Settle it, or it wedges the slot forever.
        return drop("terminal", f"The pending Google Calendar authorization is no longer valid ({exc}). "
                    "Please start authorization again.")
    except Exception:
        # A retryable refresh failure, or anything unclassified: keep the
        # stage AND the active credential, and let the nudge re-fire. Never
        # destroy a credential on ambiguity — but never keep one Google cannot
        # verify for longer than the limit either, or the stage would end
        # every later pass at step 0.
        if time.time() - staged.staged_ts > STAGE_VERIFY_LIMIT_S:
            return drop("unverified", DROPPED_TEXT)
        return "retain", RETRY_TEXT

    if not account:
        # Google answered without a verified address. Nothing can show the
        # sign-in is the configured account's, so it is not connected.
        return drop("no_account", NO_ACCOUNT_TEXT)

    if account.lower() != auth.subject_email.lower():
        return drop("wrong_account", WRONG_ACCOUNT_TEXT.format(account=account, configured=auth.subject_email), account)

    # The stored sign-in this one replaces is given up BEFORE its file is
    # overwritten: afterwards nothing would name its token. Read whatever its
    # epoch, since promote overwrites the file whatever its epoch.
    replaced = auth.store.load_stored("active")
    if replaced is not None and replaced.refresh_token != staged.refresh_token:
        give_up(auth, replaced.refresh_token, replaced.account, revoke=revoke)

    try:
        committed = auth.store.promote(staged.flow, account)
    except StagedFlowMismatch as exc:
        return "retain", f"Pending authorization changed under us ({exc})."

    try:
        auth.activate(committed)
    except Exception as exc:
        # Activation failure is retryable, and the ack must not happen: the
        # credential is already durably promoted, so the next pass recovers it
        # through the `claimed` / `active.flow == h` committed path.
        return "retain", (
            f"Google Calendar is authorized but I could not finish setting up ({exc}); "
            "I'll retry."
        )
    message = f"Google Calendar connected as {account}."
    if notify:
        # Persisted BEFORE the ack, keyed by flow + disposition, as in drop().
        auth.store.queue_notice(f"{staged.flow}:connected", message)
    cb.ack(staged.flow)
    return "promoted", message


def recover(auth, cb, wait: float = 0.0, *, revoke=None) -> str:
    """Read env, load the active credential, then reconcile any stage — all
    under the lock, as ONE unit.

    Run by the server when a tool needs the credential and the process is not
    yet in service, never at start-up: start-up must answer the MCP handshake
    without waiting on Google or on another process's lock.

    Active FIRST: a transient failure verifying a stage must never leave the
    process unauthenticated when a good active credential is on disk.

    `validate_and_init` can itself mutate the store (it removes a terminally
    dead active token), so it must be inside the lock, not before it. This is
    the whole of the plugin's credential recovery — `server` must not call
    `validate_and_init` separately. A missing env var still exits the
    process: SystemExit is a BaseException and is not caught by the caller.

    The env read is hoisted OUT of the lock. It touches no store state, so the
    "env validation, active-token loading and staged recovery are one unit"
    rule is untouched — but a contended lock must not leave the process with no
    client id and no subject email, which would make setup_google_calendar
    emit `client_id=None` and google_calendar_auth_collect fail on the account
    comparison.

    A sign-in file that cannot be read is not swallowed into "error": the call
    stops with SignInUnreadable, whose text is READ_FAULT_TEXT. Only the erase
    carries on past one.

    `revoke=None` means `revoke_token`, looked up when this runs.
    """
    revoke = revoke if revoke is not None else revoke_token
    auth.read_env()
    with collect_lock(auth.store.dir, wait) as acquired:
        if not acquired:
            return "busy"
        auth.validate_and_init()
        try:
            # notify=True: there is no live channel here — the tool that
            # needed the credential does not relay these messages. Whatever this
            # resolves — a promote, a wrong-account rejection, a terminal
            # settle — is acked, and casa's ack tears the attempt down, so the
            # next collect_pass would find nothing left to report. The notice
            # is what carries the outcome into that call.
            outcome, _message = reconcile_stage(auth, cb, notify=True, revoke=revoke)
        except SignInUnreadable:
            raise
        except Exception as exc:
            print(
                f"Google Calendar plugin: credential recovery failed ({exc}).",
                file=sys.stderr,
            )
            return "error"
        return outcome


_COLLECT_RETRIES = 3
_COLLECT_BACKOFF_S = 0.2

_DONE_TEXT = {
    "expired": "that authorization link expired before it was used",
    "expired_unread": "that authorization completed but expired before I collected it",
    "publish_failed": "casa could not record that authorization result",
    "evicted": "that authorization was discarded by casa",
    "collected": "that authorization was already handled",
}


def _committed_generation(active):
    """(generation, flow) or None. A migrated legacy credential has neither and
    therefore supersedes nothing."""
    if active is None or active.flow is None or active.generation is None:
        return None
    return (active.generation, active.flow)


def _obtain_result(cb, rec, active):
    """Return (kind, payload).

    kind: "record" (usable result), "committed" (this flow already promoted),
    "unrecoverable" (claimed with no journal), "retry" (transient ENOENT).
    """
    h = rec["state_hash"]
    for attempt_no in range(_COLLECT_RETRIES):
        try:
            return "record", cb.collect(h)
        except FileNotFoundError:
            if rec.get("claimed"):
                break
            if attempt_no < _COLLECT_RETRIES - 1:
                time.sleep(_COLLECT_BACKOFF_S)
    if not rec.get("claimed"):
        return "retry", None
    # Claimed: our own store is the tiebreaker (casa's collect() contract).
    if active is not None and active.flow == h:
        return "committed", None
    held = cb.held(h)
    if held is None:
        return "unrecoverable", None
    return "record", held


def collect_pass(auth, cb, *, revoke=None) -> dict:
    """Collect and settle every callback result waiting for this plugin.

    Idempotent by contract — casa may nudge more than once.

    `revoke=None` means `revoke_token`, looked up when this runs.
    """
    revoke = revoke if revoke is not None else revoke_token
    with collect_lock(auth.store.dir) as acquired:
        if not acquired:
            return {"status": "busy", "messages": [], "promoted": False}
        out = _locked_pass(auth, cb, revoke=revoke)
        # Only here: the pass returned normally, so `out` really does carry
        # every notice the peek handed over, and this offer of it counts.
        # Counting at the peek instead would let any failure below — a raising
        # cb.attempts(), a crash mid-exchange — burn an offer nobody ever read.
        # A return is still not proof anyone READ it, which is why the offer is
        # counted rather than the notice retired; the durable count is what
        # bounds the repeats.
        auth.store.record_notices_offered()

    if out["status"] == "ok" and not out["messages"] and not out["promoted"]:
        # A pass that did nothing must not read as a success. This tool is
        # documented as safe to call repeatedly, so an empty pass is normal —
        # a stale or replayed link produces one — and `status: "ok"` with no
        # messages leaves the agent with nothing to relay but a green light it
        # has no basis for. Say plainly that nothing was found. Not an error:
        # nothing failed.
        out["messages"].append(
            "No authorization result was waiting — nothing was collected. This "
            "does NOT confirm that Google Calendar authorization succeeded. Run "
            "setup_google_calendar to check whether Google Calendar is connected "
            "and what to do next."
        )
    return out


def _add(out: dict, message: str) -> None:
    """Add a sentence to the pass's answer unless it already carries it, the
    peeked notices included: a notice and the same sentence from finishing its
    stage appear once."""
    if message not in out["messages"]:
        out["messages"].append(message)


def _locked_pass(auth, cb, *, revoke) -> dict:
    """The pass proper, run under the collect lock.

    Every `return` here is a normal return whose `messages` carry the peeked
    notices; anything raised leaves the offer uncounted and them on disk.
    """
    out = {"status": "ok", "messages": [], "promoted": False}

    # Anything a previous credential recovery resolved with nobody listening.
    # Peeked FIRST so it reads in the order it happened, and peeked here rather
    # than at the end because every early return below must still carry it.
    # Peek, not drain: the durable copy outlives this pass, and collect_pass
    # counts this offer against it only once the pass has returned — the copy
    # is retired by exhausting its offer budget and by nothing else.
    # reconcile_stage runs with notify False from this point on, so nothing
    # this pass produces can also land in the notice file.
    for notice in auth.store.peek_notices():
        _add(out, notice)

    outcome, message = reconcile_stage(auth, cb, revoke=revoke)
    if message:
        _add(out, message)
    if outcome == "retain":
        out["status"] = "retry_later"
        return out
    if outcome == "promoted":
        out["promoted"] = True

    committed = _committed_generation(auth.store.load_active())

    for rec in cb.attempts():
        h = rec["state_hash"]
        if committed is not None and attempt_order(rec) < committed:
            cb.ack(h)
            _add(out, "Discarded a superseded authorization link.")
            continue

        status = rec.get("status")
        if status == "awaiting_redirect":
            continue
        if status == "done":
            reason = _DONE_TEXT.get(rec.get("outcome"), "that authorization ended")
            _add(out, f"Nothing to collect — {reason}.")
            cb.ack(h)
            continue

        if attempt_epoch(rec) != auth.store.epoch():
            # A link from before an erase, or one whose record does not say
            # which epoch it was minted in (it reads as 0, so after an erase it
            # cannot be told from an old one). Its code is never exchanged,
            # also when a collector picked the result up before the erase and
            # the code sits, still usable, in casa's journal.
            cb.ack(h)
            _add(out, OLD_SIGN_IN_TEXT)
            continue

        active = auth.store.load_active()
        kind, payload = _obtain_result(cb, rec, active)
        if kind == "retry":
            out["status"] = "retry_later"
            continue
        if kind == "committed":
            if (active.account or "").lower() != auth.subject_email.lower():
                # Promoted earlier for another configured address: nothing is
                # activated. The whole address is compared.
                cb.ack(h)
                _add(out, WRONG_ACCOUNT_TEXT.format(account=active.account, configured=auth.subject_email))
                continue
            try:
                auth.activate(active)
            except Exception as exc:
                # Ack only after activate() succeeds. A failed runtime
                # rebuild is process-wide, so the remaining attempts would
                # fail identically: end the pass, ack nothing, let the
                # nudge re-fire.
                out["status"] = "retry_later"
                _add(out,
                     f"Google Calendar is authorized but I could not finish setting up "
                     f"({exc}); I'll retry.")
                return out
            cb.ack(h)
            out["promoted"] = True
            _add(out, "Google Calendar is already connected.")
            continue
        if kind == "unrecoverable":
            _add(out,
                 "An authorization result was lost before I could read it. "
                 "Please start authorization again.")
            cb.ack(h)
            continue

        try:
            code, error = parse_callback_query(payload.get("query"))
        except MalformedCallback as exc:
            _add(out, f"Unusable authorization response ({exc}).")
            cb.ack(h)
            continue
        if error:
            _add(out, f"Authorization was not granted ({error}). Nothing has changed.")
            cb.ack(h)
            continue

        # Whatever the staged slot still holds is given up HERE: with the
        # redirect resolved and a usable code in hand, and before that code is
        # spent. Not later, just before stage(): a stop there (another
        # account's revoke can take 15 s), or a set that cannot be written,
        # would lose the fresh token, its code spent and nothing naming it.
        # Not earlier: a denied or malformed callback, or a result that is
        # not there yet, ends the attempt without an exchange, and a give_up
        # there would withdraw the held grant and then say "Nothing has
        # changed." The slot can hold only a file stage() will overwrite (a
        # stage of an older epoch that an erase kept, or one reconcile_stage
        # does not see), because a stage reconcile_stage keeps ends the pass
        # before any later result. A give_up that fails stops the step with
        # the code unspent, so the retry works: the result it collected is
        # read again from casa's journal (cb.held).
        redirect_uri = cb.resolve().redirect_uri
        held = auth.store.load_stored("staged")
        if held is not None:
            # A wrong_account stage keeps its account only in its verdict.
            give_up(auth, held.refresh_token,
                    held.account or (held.verdict or {}).get("account"), revoke=revoke)

        try:
            token = auth.exchange_code(code, redirect_uri)
        except ExchangeTerminal as exc:
            _add(out, f"That authorization could not be completed "
                      f"({exc}). Please start again.")
            cb.ack(h)
            continue                      # terminal: fall through is safe
        except ExchangeConfigError as exc:
            # Neither of the other two dispositions. NOT an ack: the
            # authorization code is still good, and casa's ack tears the
            # attempt down, so acking here would destroy something usable over
            # a misconfiguration. NOT a fall-through either: every remaining
            # attempt would be exchanged against the same rejected client and
            # fail identically, burning them all. So end the pass, as the
            # retryable branch does — but say the opposite thing, because
            # waiting will not fix this and neither will re-authorizing.
            _add(out,
                 f"That authorization could not be completed: Google refused "
                 f"the token exchange in a way that points at this plugin's "
                 f"OAuth client configuration rather than at the authorization "
                 f"itself ({exc}). This authorization result has been kept, so "
                 "do NOT start another one — it would be "
                 "exchanged against the same rejected client and fail at "
                 "exactly this point. Check that GOOGLE_CALENDAR_CLIENT_ID and "
                 "GOOGLE_CALENDAR_CLIENT_SECRET in casa's plugin environment still match "
                 "the Google OAuth client. Correcting them is not enough on its "
                 "own: I read them once when this session started, so a new "
                 "session (or a plugin restart) has to pick up the corrected "
                 "values before this authorization can be completed.")
            out["status"] = "configuration_error"
            return out                    # never fall through, and never ack
        except ExchangeRetryable as exc:
            _add(out, f"Temporary problem completing authorization "
                      f"({exc}); I'll retry.")
            out["status"] = "retry_later"
            return out                    # never fall through: it would
                                          # overwrite the staged slot

        auth.store.stage(token["refresh_token"], h, rec.get("minted_ts"),
                         tuple(str(token.get("scope") or "").split()))
        stage_outcome, stage_message = reconcile_stage(auth, cb, revoke=revoke)
        if stage_message:
            _add(out, stage_message)
        if stage_outcome == "promoted":
            out["promoted"] = True
            committed = _committed_generation(auth.store.load_active())
            continue
        if stage_outcome == "retain":
            out["status"] = "retry_later"
            return out
        # "settled" — the stage was dropped; try the next attempt.

    return out
