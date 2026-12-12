"""The write helper every write goes through, and the result it returns."""
import json

import pytest

import server
from casa_google_signin import ConfirmationRequired, GoogleWriteUnconfirmed
from google_shape import NOTIFY_NONE, annotate_event, create_arguments, delete_arguments, events_in, update_arguments
from helpers import CAL, EVENTS, IDS, LATER, OP, START, Call, run
from signin_config import CONFIG

UPDATE = dict(calendar_id=CAL.id, event_id=IDS["timed"], changes={"title": "Dentist"}, extra={}, notify=NOTIFY_NONE)
WRITE = dict(tool="update_event", arguments=update_arguments(**UPDATE), calendar=CAL, before=EVENTS["timed"],
             told="nobody")
UNCONFIRMED = "Google may have made the change, but its answer could not be read; read the entry before trying again."


def test_written_calls_google_once_answering_its_prompt_once(fake):   # Google asks on every write; FakeGoogleMcp never asks
    run(server._written, **WRITE)
    assert fake.calls == [Call("update_event", update_arguments(**UPDATE), "once")]


def test_written_lets_a_confirmation_prompt_through(fake):
    fake.fail_next(ConfirmationRequired("update_event", {}, [], CONFIG.texts.confirmation))
    with pytest.raises(ConfirmationRequired):
        run(server._written, **WRITE)


def test_written_reports_an_unreadable_answer_as_unconfirmed(fake):
    fake.fail_next(GoogleWriteUnconfirmed("lost"))
    assert json.loads(run(server._written, **WRITE, whole_series=True)) == {
        "content_origin": server.CONTENT_ORIGIN, "status": "unconfirmed",
        "before": annotate_event(EVENTS["timed"], CAL, OP), "message": UNCONFIRMED}


def test_written_reports_a_completed_write_whose_answer_holds_no_event_as_unconfirmed(fake, monkeypatch):
    monkeypatch.setattr(fake, "_create_event", lambda arguments: {"text": json.dumps(EVENTS["timed"])})   # text, no structured content
    out = json.loads(run(server._written, **{**WRITE, "tool": "create_event", "before": None, "arguments": create_arguments(
        calendar_id=CAL.id, title="Budget review", start=START, end=LATER, extra={}, notify=NOTIFY_NONE)}))
    assert out == {"content_origin": server.CONTENT_ORIGIN, "status": "unconfirmed", "message": UNCONFIRMED}
    assert len(fake.writes) == 1


def test_written_takes_after_from_the_answer_and_reads_nothing_more(fake):
    out = json.loads(run(server._written, **{**WRITE, "told": "guests"}, whole_series=True))
    assert out == {"content_origin": server.CONTENT_ORIGIN, "status": "done",
                   "before": annotate_event(EVENTS["timed"], CAL, OP),
                   "after": annotate_event(events_in(fake.answers[-1])[0], CAL, OP),
                   "told": "guests", "whole_series": True}
    assert len(fake.calls) == 1


def test_a_create_has_no_before_and_a_delete_no_after(fake):
    made = json.loads(run(server._written, **{**WRITE, "tool": "create_event", "before": None, "arguments": create_arguments(
        calendar_id=CAL.id, title="Dentist", start=START, end=LATER, extra={}, notify=NOTIFY_NONE)}))
    gone = json.loads(run(server._written, **{**WRITE, "tool": "delete_event", "arguments": delete_arguments(
        calendar_id=CAL.id, event_id=IDS["timed"], notify=NOTIFY_NONE)}))
    assert "before" not in made and "after" in made and "whole_series" not in made
    assert "after" not in gone and gone["before"] == annotate_event(EVENTS["timed"], CAL, OP)


def test_entry_result_adds_content_origin_and_leaves_out_what_is_none():
    out = json.loads(server._entry_result("changed", before={"id": "e1"}, message="m", told=None))
    assert out == {"content_origin": server.CONTENT_ORIGIN, "status": "changed", "before": {"id": "e1"}, "message": "m"}
    assert next(iter(out)) == "content_origin"
