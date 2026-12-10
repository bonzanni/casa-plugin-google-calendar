import pytest

from entries import Calendar, address, own_addresses, same_time, same_title


def test_address_forms_are_one_guest():
    assert address("Jo <Jo@Example.org>") == address("jo@example.org") == address(" JO@EXAMPLE.ORG ") == "jo@example.org"


def test_address_without_an_address_raises():
    with pytest.raises(ValueError) as exc: address("Jo")
    assert str(exc.value) == "Not an email address: Jo."


def test_same_time_is_the_same_instant_however_spelled():
    assert same_time("2026-12-09T10:00:00+01:00", "2026-12-09T09:00:00Z")
    assert same_time("2026-12-09T09:00:00Z", "2026-12-09T09:00:00+00:00")
    assert not same_time("2026-12-09T09:00:00Z", "2026-12-09T10:00:00Z")


def test_same_time_a_date_equals_only_that_date():
    assert same_time("2026-12-09", "2026-12-09")
    assert not same_time("2026-12-09", "2026-12-10")
    assert not same_time("2026-12-09", "2026-12-09T00:00:00Z")


def test_same_time_text_that_is_no_time_equals_only_itself():
    assert same_time("tomorrow", "tomorrow") and not same_time("tomorrow", "2026-12-09")


def test_same_title():
    assert same_title(" Budget review ", "Budget review") and same_title("", " ")
    assert not same_title("Budget review", "budget review")


def test_own_addresses():
    owned = Calendar(id="Cal-1@Group.Example.org", name="Team", primary=False, role="owner")
    edited = Calendar(id="shared@example.org", name="Shared", primary=False, role="writer")
    assert own_addresses("Operator@Example.com", owned) == {"operator@example.com"}
    assert own_addresses("Operator@Example.com", edited) == {"operator@example.com"}
