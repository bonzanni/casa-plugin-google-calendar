import dataclasses

import pytest

from entries import Calendar, own_addresses
from google_shape import entry
from helpers import CAL, EVENTS, ID, IDS, LATER, OP, SECONDARY, STARTS, TITLES, WRITER
from rules import (Changed, Refusal, answerable, no_guests, operator_organises, own_calendar, same_entry,
                   series_scope, tapped_kind)

ROW_9 = ("Moving an Out of office or Focus time entry can make Google decline meetings in its new time. Name the "
         "meetings in that time to the user and tell them Google may decline them, then use change_meeting, which "
         "asks them first; it takes the same change_ and with_ arguments. A whole day is midnight to midnight, not "
         "with_allDay.")

def now(kind):
    return entry(EVENTS[kind], SECONDARY if kind == "secondary" else CAL, OP)

def test_own_calendar_lets_owned_calendars_through():
    own_calendar(CAL)
    own_calendar(SECONDARY)

@pytest.mark.parametrize("calendar", [WRITER, Calendar(id="x@example.org", name="x@example.org", primary=False, role="reader")])
def test_a_calendar_not_owned_is_refused(calendar):
    with pytest.raises(Refusal) as exc:
        own_calendar(calendar)
    assert str(exc.value) == (f"That calendar is not yours ({calendar.name}); I only write on calendars you own or manage. "
                              "This is yours to change in Google Calendar.")

def test_series_scope_lets_one_date_a_whole_series_and_a_single_entry_through():
    series_scope(now("occurrence"), whole_series=False)
    series_scope(now("series"), whole_series=True)
    series_scope(now("timed"), whole_series=False)
    series_scope(now("timed"), whole_series=True)      # does not repeat: it is the whole of itself

def test_a_series_id_without_whole_series_is_refused():
    with pytest.raises(Refusal) as exc:
        series_scope(now("series"), whole_series=False)
    assert str(exc.value) == ("That ID is the whole series. Give one occurrence's ID to act on that date only, "
                              "or set whole_series=true for every date.")

def test_an_occurrence_with_whole_series_is_refused():
    occ = now("occurrence")
    with pytest.raises(Refusal) as exc:
        series_scope(occ, whole_series=True)
    assert str(exc.value) == (f"That ID is one occurrence. For the whole series give the series' ID, "
                              f"{occ.series_id}, and set whole_series=true.")

def test_series_scope_puts_how_into_both_sentences():
    how = 'use the action "Change whole series, including dates changed separately and their guests"'
    with pytest.raises(Refusal) as exc:
        series_scope(now("series"), whole_series=False, how=how)
    assert str(exc.value).endswith(f", or {how} for every date.")
    with pytest.raises(Refusal) as exc:
        series_scope(now("occurrence"), whole_series=True, how=how)
    assert str(exc.value).endswith(f", and {how}.")

@pytest.mark.parametrize("kind", ["timed", "organised_with_guests", "no_organiser", "secondary", "series"])
def test_operator_organises_lets_own_entries_through(kind):
    operator_organises(now(kind))

def test_somebody_elses_entry_points_to_respond_to_event():
    inv = now("invitation")
    with pytest.raises(Refusal) as exc:
        operator_organises(inv)
    assert str(exc.value) == (f"Somebody else organises this entry ({inv.organiser}); changing it is theirs, and "
                              "respond_to_event answers it if you are among its guests.")

@pytest.mark.parametrize("instead", ["change_meeting", "cancel_meeting"])
def test_no_guests_refuses_an_entry_with_a_guest(instead):
    one = dataclasses.replace(now("timed"), guests=frozenset({"jo@example.org"}))
    with pytest.raises(Refusal) as exc:
        no_guests(one, instead=instead)
    assert str(exc.value) == f"This entry has guests (jo@example.org); use {instead}, which asks the user first."
    two = dataclasses.replace(one, guests=frozenset({"kim@example.net", "jo@example.org"}))
    with pytest.raises(Refusal) as exc:
        no_guests(two, instead=instead)
    assert str(exc.value).startswith("This entry has guests (jo@example.org, kim@example.net); ")

def test_no_guests_lets_an_entry_without_guests_through():
    no_guests(now("timed"), instead="change_meeting")
    no_guests(now("secondary"), instead="change_meeting")    # the operator and the calendar's own ID are no guests
    no_guests(dataclasses.replace(now("organised_with_guests"), guests=frozenset()), instead="cancel_meeting")

@pytest.mark.parametrize("kind", ["out_of_office", "focus_time"])
def test_tapped_kind_refuses_moving_a_block_without_a_tap(kind):
    with pytest.raises(Refusal) as exc:
        tapped_kind(kind, changes_time=True)
    assert str(exc.value) == ROW_9

@pytest.mark.parametrize("kind,changes_time", [("out_of_office", False), ("focus_time", False), ("ordinary", True),
                                               ("working_location", True), ("other", True)])
def test_tapped_kind_lets_other_calls_through(kind, changes_time):
    tapped_kind(kind, changes_time=changes_time)

@pytest.mark.parametrize("kind", ["invitation", "invitation_series"])
def test_an_invitation_can_be_answered(kind):
    answerable(now(kind))

@pytest.mark.parametrize("event", [{**EVENTS["secondary"], "creator": {"email": "jo@example.org"}},
                                   {**EVENTS["organised_with_guests"], "creator": {"email": "jo@example.org"}}])
def test_another_persons_entry_the_operator_is_not_invited_to_is_not_answered(event):
    calendar = SECONDARY if event[ID] == IDS["secondary"] else CAL
    with pytest.raises(Refusal) as exc:
        answerable(entry(event, calendar, OP))
    assert str(exc.value) == "You organise this entry, it names no organiser, or you are not among its guests, so there is nothing to answer."

@pytest.mark.parametrize("kind", ["timed", "no_organiser"])
def test_an_own_entry_or_one_without_organiser_is_not_answered(kind):
    with pytest.raises(Refusal) as exc:
        answerable(now(kind))
    assert str(exc.value) == "You organise this entry, it names no organiser, or you are not among its guests, so there is nothing to answer."

def test_same_entry_lets_what_was_read_through():
    met = now("organised_with_guests")
    as_read = [g.upper() for g in sorted(met.guests)] + [f"Operator <{OP.upper()}>"]
    same_entry(met, start=STARTS["organised_with_guests"], title=TITLES["organised_with_guests"] + " ",
               guests=as_read, own=own_addresses(OP, CAL))
    same_entry(met, start=STARTS["organised_with_guests"], title=TITLES["organised_with_guests"])  # guests not compared
    same_entry(now("untitled"), start=STARTS["untitled"], title="")
    same_entry(now("all_day"), start=STARTS["all_day"], title=TITLES["all_day"])
    sec = now("secondary")
    same_entry(sec, start=STARTS["secondary"], title=TITLES["secondary"],
               guests=[*sorted(sec.guests), OP], own=own_addresses(OP, SECONDARY))
    inv = now("invitation")
    same_entry(inv, start=STARTS["invitation"], title=TITLES["invitation"],
               organiser=f"Somebody <{inv.organiser.upper()}>")

def test_same_entry_names_every_difference_and_carries_the_entry():
    met = now("organised_with_guests")
    with pytest.raises(Changed) as exc:
        same_entry(met, start=STARTS["organised_with_guests"], title="Something else", guests=[],
                   own=own_addresses(OP, CAL))
    assert str(exc.value) == "This entry is not what you read: title, guests changed."
    assert exc.value.now is met and isinstance(exc.value, Refusal)
    with pytest.raises(Changed) as exc:
        same_entry(now("timed"), start=LATER, title=TITLES["timed"])
    assert str(exc.value) == "This entry is not what you read: start changed."
    with pytest.raises(Changed) as exc:
        same_entry(now("invitation"), start=STARTS["invitation"], title=TITLES["invitation"],
                   organiser="kim@example.net")
    assert str(exc.value) == "This entry is not what you read: organiser changed."
