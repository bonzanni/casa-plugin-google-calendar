"""The two erasers Casa runs when the plugin is uninstalled with an erase choice.

Casa (>= 0.331.0) asks the operator at uninstall, runs the eraser this plugin
declares for the chosen kind, and removes the plugin only when the eraser
reports ``{"erasure": "complete"}``. So "complete" is a promise: nothing of the
kind the operator chose is left, and every revocation Google was asked for was
confirmed. Anything short of that is ``incomplete`` with a report that says
what is left, and the plugin stays installed so the erase can be run again.

Two kinds, one walk over the data directory:

* ``erase_google_calendar`` (``casa.eraseTool``) first raises the sign-in
  epoch, so nothing from before it connects or is served again: a link, a
  stage and a stored sign-in of an earlier epoch are never used. Then it
  withdraws at Google every stored token and every token in the withdrawal
  set, and deletes everything in ``CLAUDE_PLUGIN_DATA`` but what it must keep.
  A token whose revocation Google did not confirm keeps its file (or its entry
  in the set), so a second run can still revoke it: deleting it would leave
  the grant live at Google with no way to reach it from Casa. A credential
  file that cannot be read whole (a read error, a write cut short) and a
  withdrawal set that cannot be read are kept the same way, and a fragment is
  never offered to Google: its ``invalid_token`` would prove nothing about the
  real grant.
* ``erase_google_calendar_data`` (``casa.eraseDataOnlyTool``) deletes
  everything EXCEPT the sign-in files: the token store's files, the
  withdrawal set and the epoch. It raises no epoch and asks Google nothing,
  so what it keeps is exactly as usable afterwards as it was before: a
  sign-in an earlier full erase put out of use (the epoch raised, the revoke
  not confirmed) stays out of use.

Both kinds leave the collect lock: it is empty, and other server processes may
be holding or waiting on it. Neither deletes the epoch: an epoch that went
back to 0 would bring every link from before the erase back into use.

Both run under the collect lock from the first step to the end of the walk,
so no collect pass or recovery stages, promotes or gives up a token in
between. A lock that stays busy is an incomplete erasure that changed nothing.

Casa's callback attempts are not touched: the epoch covers them.

Deletion is by an allowlist of what to keep, never a list of what to delete: a
file a future version adds is erased by default.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import auth_flow
from auth_flow import LOCK_NAME, collect_lock
from token_store import ACTIVE_NAME, EPOCH_NAME, NOTICE_NAME, STAGED_NAME, WITHDRAW_NAME, SignInUnreadable

# How long an erase waits for a sign-in step in another process (a collect
# pass or a recovery: a token refresh or two) before it gives up. Read when
# erase() runs.
ERASE_LOCK_WAIT_S = 5.0

PERMISSIONS_PAGE = "https://myaccount.google.com/permissions"

# What a data-only erase keeps of the token store: exactly what a reinstall
# needs to carry on signed in, plus the notices that report a sign-in's
# outcome. It also keeps the withdrawal set and the epoch (see erase()).
SIGN_IN_FILES = frozenset({ACTIVE_NAME, STAGED_NAME, NOTICE_NAME})

_APPS = f"Google lists the apps with access to the account at {PERMISSIONS_PAGE}."
_DONE = "Google confirmed the sign-in was withdrawn; it can take a few minutes to take effect everywhere."
_ALREADY = "Google confirmed the stored sign-in was already invalid."      # no revoke took effect: none was live
_NOTHING = "There was no stored sign-in to withdraw."
_KEPT = "The Google Calendar sign-in files are kept; the plugin stores nothing else."


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _result(complete: bool, report: str) -> dict:
    return {"erasure": "complete" if complete else "incomplete", "report": report}


def erase(store, *, keep_sign_in: bool, revoke=None, before_delete=None) -> dict:
    """Run one eraser over `store`'s directory; the result Casa reads.

    Holds the collect lock from the first step to the end of the deletion
    walk. It waits ERASE_LOCK_WAIT_S for a sign-in step that is running; a
    lock still held then is an incomplete erasure that changed nothing.

    The full erase, in order: raise the epoch; read every stored token and
    the withdrawal set; ask Google to revoke each distinct token once; keep
    the files of a token Google did not confirm and every file that could not
    be read; run `before_delete`; delete the rest. An error raising the epoch
    stops it there: nothing is deleted and Google is not asked, though the
    epoch may already have been written. Complete means Google confirmed
    every token and nothing was kept or left.

    `revoke=None` means `auth_flow.revoke_token`, looked up when this runs.
    `before_delete` runs under the lock once the revokes are done and just
    before the walk, for in-memory state that must not outlive the files (the
    full erase only).
    """
    revoke = revoke if revoke is not None else auth_flow.revoke_token
    data_dir = store.dir
    with collect_lock(data_dir, wait=ERASE_LOCK_WAIT_S) as held:
        if not held:
            return _result(False, "Nothing was erased: another Google Calendar sign-in step is running; "
                                  f"run the erase again in a moment. {_APPS}")
        if keep_sign_in:                                   # no epoch, no revoke, nothing read
            return _report([], _delete_all_but(data_dir, SIGN_IN_FILES | {WITHDRAW_NAME, EPOCH_NAME}), _KEPT,
                           keep_sign_in=True)
        try:
            store.bump_epoch()                             # first: from here nothing older connects or is served
        except OSError as exc:
            # Not "nothing was erased": the epoch may have been written before
            # the error (a failed fsync of the directory after the rename), and
            # a raised epoch already hides the current sign-in here.
            print(f"Google Calendar plugin: the erase could not raise the sign-in epoch ({exc}).", file=sys.stderr)
            return _result(False, "The erase stopped at its first step (see the plugin log): no file was deleted "
                                  "and nothing was withdrawn at Google, but the current sign-in may already have "
                                  f"stopped working here; run the erase again. {_APPS}")
        keep, unreadable, tokens = set(), [], {}           # tokens: token -> the files holding it
        for name, token in store.credential_files().items():
            if token is None:
                # Unreadable or cut short: whatever grant it holds cannot be
                # revoked from here, so it is neither deleted nor counted as
                # nothing.
                keep.add(name)
                unreadable.append(name)
            else:
                tokens.setdefault(token, []).append(name)
        try:
            in_set = {entry["token"] for entry in store.withdrawals()}
        except SignInUnreadable:
            in_set = set()
            keep.add(WITHDRAW_NAME)
            unreadable.append(WITHDRAW_NAME)
        for token in in_set:
            tokens.setdefault(token, [])
        failed = revoked = False
        for token, names in tokens.items():
            outcome, _detail = revoke(token)
            revoked = revoked or outcome == "revoked"
            if outcome == "failed":
                failed = True
                keep.update(names)
                if token in in_set:
                    keep.add(WITHDRAW_NAME)
            elif token in in_set:
                store.drop_withdrawal(token)
        if before_delete is not None:
            before_delete()
        deletion = _delete_all_but(data_dir, keep | {EPOCH_NAME})
    reasons = []
    if failed:
        reasons.append("Google did not confirm that a sign-in was withdrawn, so it is kept")
    if unreadable:
        reasons.append(", ".join(sorted(unreadable)) + " could not be read, so it is kept")
    return _report(reasons, deletion, _DONE if revoked else _ALREADY if tokens else _NOTHING)


def _delete_all_but(data_dir: Path, keep) -> tuple[list[str], list[str]]:
    """Delete every entry of `data_dir` but the collect lock and `keep`.

    Returns (errors, left): the deletions that failed, each with its reason,
    and what is still there that should not be.
    """
    errors = []
    for entry in sorted(data_dir.iterdir()):
        if entry.name == LOCK_NAME or entry.name in keep:
            continue
        try:
            _remove(entry)
        except OSError as exc:
            errors.append(f"{entry.name} ({exc.strerror or exc})")
    # The lock file itself stays: it is empty, and unlinking it while held
    # would let another process lock a fresh inode while this one still
    # believes it holds the lock.
    left = sorted(e.name for e in data_dir.iterdir()
                  if e.name != LOCK_NAME and e.name not in keep)
    return errors, left


def _report(reasons: list[str], deletion: tuple[list[str], list[str]], done: str, *,
            keep_sign_in: bool = False) -> dict:
    """The result; an incomplete full erase also says where to remove the
    app's access, which a data-only erase, keeping the sign-in, does not."""
    errors, left = deletion
    if errors or left:
        reasons = reasons + ["could not delete " + ", ".join(errors or left)]
    if reasons:
        access = "" if keep_sign_in else f"; if it stays that way, remove the app's access at {PERMISSIONS_PAGE}"
        return _result(False, f"The erase is not complete: {'; '.join(reasons)}. Run it again{access}.")
    return _result(True, f"{done} {_APPS}")
