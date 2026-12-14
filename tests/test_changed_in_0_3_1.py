"""What 0.3.1 does differently from 0.3.0, as the agent reads it.

0.3.1 takes release 0.3.0 of the sign-in library. Its changes reach the
answers of this plugin's writing tools: an answer of Google's that only
looks like a completed result leaves a write unconfirmed, and a write is
never posted to Google a second time within one call. Each test calls a
served tool, as the agent does, over the real sign-in code and the library's
real client for Google's MCP server, against the stand-in for Google's
Calendar MCP server of `test_changed_in_0_3_0` (every write is asked for a
confirmation first, as Google asks). Each test says, in its docstring, what
0.3.0 answered in the same situation.
"""
import json

import pytest

from test_changed_in_0_3_0 import (WRITING, _completed, _endpoint, _rpc,  # noqa: F401  (fixtures)
                                   agent_reads, google, unconfirmed)


def _is_error_a_string(rid, answer: dict) -> bytes:
    """A completed result whose `isError` is the string "false"."""
    return _rpc(rid, result={"content": [{"type": "text", "text": json.dumps(answer)}],
                             "structuredContent": answer, "isError": "false", "resultType": "complete"})


def _beside_a_null_error(rid, answer: dict) -> bytes:
    """A completed result, and beside it `error: null`."""
    body = json.loads(_completed(rid, answer))
    return json.dumps({**body, "error": None}).encode()


LOOKS_COMPLETED = {
    "isError the string false": _is_error_a_string,
    "a completed result beside a null error": _beside_a_null_error,
}


@pytest.mark.parametrize("said", sorted(LOOKS_COMPLETED))
@pytest.mark.parametrize("tool", sorted(WRITING))
def test_a_write_whose_answer_only_looks_completed_is_unconfirmed(google, tool, said):
    """The user confirmed, and Google answered HTTP 200 with what reads like
    a completed result but is not one: an `isError` that is no boolean, or a
    result beside an `error` member (a null one). 0.3.0 took the first for
    an error result and told the agent the call failed with the result's
    text, a failure it may try again, and took the second for the change
    made. Now nothing confirms the write: the agent is told to read the
    entry first."""
    google.made_answer = LOOKS_COMPLETED[said]
    assert agent_reads(google, tool) == unconfirmed(tool)
    assert google.answered(WRITING[tool][0]) == 1           # asked once, never again


@pytest.mark.parametrize("tool", sorted(WRITING))
def test_a_write_is_made_once_when_the_listing_after_it_is_refused(google, tool):
    """Google made the change, and answered the tools/list that validates
    its answer with a header-mismatch error. 0.3.0's client then posted the
    confirmed call once more, and Google made the change a second time. Now
    the call is posted once: the change is made once, and the agent reads it
    done."""
    google.mismatched_lists = 1
    out = agent_reads(google, tool)
    assert out["status"] == "done"
    assert google.mismatched_lists == 0                     # the listing was refused
    assert google.answered(WRITING[tool][0]) == 1
    assert google.made == [WRITING[tool][0]]
