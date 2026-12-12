"""The two erasers Casa runs when the plugin is uninstalled with an erase choice.

Casa (>= 0.331.0) asks the operator at uninstall, runs the eraser this plugin
declares for the chosen kind, and removes the plugin only when the eraser
reports ``{"erasure": "complete"}``. So "complete" is a promise: nothing of the
kind the operator chose is left in ``CLAUDE_PLUGIN_DATA``. Anything short of
that is ``incomplete`` with a report that says what is left, and the plugin
stays installed so the erase can be run again.

Neither eraser asks Google to revoke anything (#3). Google's revoke endpoint
works on the Google Cloud project, not the client, so in a project the Gmail,
Calendar and Drive plugins share it would end their sign-ins too. Casa holds
the only copy of the sign-in, and the full erase deletes it; its report says
how to withdraw the access at Google by hand.

Two kinds, one walk over the data directory:

* ``erase_google_calendar`` (``casa.eraseTool``) first raises the sign-in
  epoch, so nothing from before it connects or is served again: a link, a
  stage and a stored sign-in of an earlier epoch are never used, in this
  process or any other. Then it deletes everything in ``CLAUDE_PLUGIN_DATA``
  but the epoch and the collect lock, the sign-in files included, whether or
  not they can be read: a delete needs only the directory.
* ``erase_google_calendar_data`` (``casa.eraseDataOnlyTool``) deletes
  everything EXCEPT the sign-in files: the token store's files and the epoch.
  It raises no epoch, so what it keeps is exactly as usable afterwards as it
  was before: a sign-in an earlier full erase put out of use (the epoch
  raised, a delete that failed) stays out of use. A ``withdraw.json`` left by
  0.1.0 is not a sign-in file: either kind deletes it.

Both kinds leave the collect lock: it is empty, and other server processes may
be holding or waiting on it. Neither deletes the epoch: an epoch that went
back to 0 would bring every link from before the erase back into use.

Both run under the collect lock from the first step to the end of the walk,
so no collect pass or recovery stages or promotes a token in between. A lock
that stays busy is an incomplete erasure that changed nothing. The full erase
stops new calls, not a Google call already in progress in another process.

Casa's callback attempts are not touched: the epoch covers them.

Deletion is by an allowlist of what to keep, never a list of what to delete: a
file a future version adds is erased by default.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

from auth_flow import LOCK_NAME, collect_lock
from token_store import ACTIVE_NAME, EPOCH_NAME, NOTICE_NAME, STAGED_NAME

# How long an erase waits for a sign-in step in another process (a collect
# pass or a recovery: a token refresh or two) before it gives up. Read when
# erase() runs.
ERASE_LOCK_WAIT_S = 5.0

PERMISSIONS_PAGE = "https://myaccount.google.com/permissions"

# What a data-only erase keeps of the token store: exactly what a reinstall
# needs to carry on signed in, plus the notices that report a sign-in's
# outcome. It also keeps the epoch (see erase()).
SIGN_IN_FILES = frozenset({ACTIVE_NAME, STAGED_NAME, NOTICE_NAME})

_APPS = f"Google lists the apps with access to the account at {PERMISSIONS_PAGE}."
_SHARED = "this signs out every Casa plugin that shares its Google Cloud project"
_DONE = "The stored Google Calendar sign-in is deleted."
_AT_GOOGLE = ("Google Calendar's access at Google was not withdrawn: Casa held the only copy of the sign-in. "
              f"To withdraw it, remove the app at {PERMISSIONS_PAGE} ({_SHARED}), or delete Google Calendar's "
              "OAuth client in the Google Cloud console (this ends Google Calendar's access only; a deleted "
              "client can be restored within 30 days).")
_KEPT = "The Google Calendar sign-in files are kept; the plugin stores nothing else."


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _result(complete: bool, report: str) -> dict:
    return {"erasure": "complete" if complete else "incomplete", "report": report}


def erase(store, *, keep_sign_in: bool, before_delete=None) -> dict:
    """Run one eraser over `store`'s directory; the result Casa reads.

    Holds the collect lock from the first step to the end of the deletion
    walk. It waits ERASE_LOCK_WAIT_S for a sign-in step that is running; a
    lock still held then is an incomplete erasure that changed nothing.

    The full erase, in order: raise the epoch; run `before_delete`; delete
    everything but the epoch and the lock. An error raising the epoch stops
    it there: nothing is deleted, though the epoch may already have been
    written. Complete means nothing was left.

    `before_delete` runs under the lock just before the walk, for in-memory
    state that must not outlive the files (the full erase only).
    """
    data_dir = store.dir
    with collect_lock(data_dir, wait=ERASE_LOCK_WAIT_S) as held:
        if not held:
            return _result(False, "Nothing was erased: another Google Calendar sign-in step is running; "
                                  f"run the erase again in a moment. {_APPS}")
        if keep_sign_in:                                   # no epoch, nothing read
            return _report(_delete_all_but(data_dir, SIGN_IN_FILES | {EPOCH_NAME}), f"{_KEPT} {_APPS}",
                           keep_sign_in=True)
        try:
            store.bump_epoch()                             # first: from here nothing older connects or is served
        except OSError as exc:
            # Not "nothing was erased": the epoch may have been written before
            # the error (a failed fsync of the directory after the rename), and
            # a raised epoch already hides the current sign-in here.
            print(f"Google Calendar plugin: the erase could not raise the sign-in epoch ({exc}).", file=sys.stderr)
            return _result(False, "The erase stopped at its first step (see the plugin log): no file was deleted, "
                                  "but the current sign-in may already have stopped working here; run the erase "
                                  f"again. {_APPS}")
        if before_delete is not None:
            before_delete()
        deletion = _delete_all_but(data_dir, {EPOCH_NAME})
    return _report(deletion, f"{_DONE} {_AT_GOOGLE}")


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


def _report(deletion: tuple[list[str], list[str]], done: str, *, keep_sign_in: bool = False) -> dict:
    """The result; an incomplete full erase also says where to remove the
    app's access, which a data-only erase, keeping the sign-in, does not."""
    errors, left = deletion
    if errors or left:
        access = ("" if keep_sign_in
                  else f"; if it stays that way, remove the app's access at {PERMISSIONS_PAGE} ({_SHARED})")
        return _result(False, f"The erase is not complete: could not delete {', '.join(errors or left)}. "
                              f"Run it again{access}.")
    return _result(True, done)
