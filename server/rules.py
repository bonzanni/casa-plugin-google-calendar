"""The writing rules as pure checks over `Entry` and `Calendar`.

Each returns None or raises a `Refusal` with a fixed sentence. The order the
tools call them in is theirs.
"""

from entries import Calendar, Entry, address, same_time, same_title


class Refusal(ValueError):
    pass


class Changed(Refusal):
    """The entry is not what was read; becomes a result, not an error."""

    def __init__(self, message: str, now: Entry):
        super().__init__(message)
        self.now = now


def own_calendar(calendar: Calendar) -> None:
    if calendar.role != "owner":
        raise Refusal(f"That calendar is not yours ({calendar.name}); I only write on calendars you own or manage. "
                      "This is yours to change in Google Calendar.")


def series_scope(now: Entry, *, whole_series: bool, how: str = "set whole_series=true") -> None:
    if now.is_series and not whole_series:
        raise Refusal("That ID is the whole series. Give one occurrence's ID to act on that date only, "
                      f"or {how} for every date.")
    if now.series_id is not None and whole_series:
        raise Refusal(f"That ID is one occurrence. For the whole series give the series' ID, {now.series_id}, "
                      f"and {how}.")


def operator_organises(now: Entry) -> None:
    if not now.organised_by_operator:
        raise Refusal(f"Somebody else organises this entry ({now.organiser}); changing it is theirs, and "
                      "respond_to_event answers it if you are among its guests.")


def no_guests(now: Entry, *, instead: str) -> None:
    if now.guests:
        addresses = ", ".join(sorted(now.guests))
        raise Refusal(f"This entry has guests ({addresses}); use {instead}, which asks the user first.")


def tapped_kind(kind: str, *, changes_time: bool) -> None:
    """Refuse moving an Out of office or Focus time entry without the user's tap.

    The caller computes "changes the time" from its arguments:
    changes_time = change_start != "" or change_end != "" or with_timeZone is not None or with_allDay is True
    """
    if changes_time and kind in ("out_of_office", "focus_time"):
        raise Refusal("Moving an Out of office or Focus time entry can make Google decline meetings in its new "
                      "time. Name the meetings in that time to the user and tell them Google may decline them, "
                      "then use change_meeting, which asks them first; it takes the same change_ and with_ "
                      "arguments. A whole day is midnight to midnight, not with_allDay.")


def answerable(now: Entry) -> None:
    if now.organised_by_operator or not now.operator_invited:
        raise Refusal("You organise this entry, it names no organiser, or you are not among its guests, "
                      "so there is nothing to answer.")


def same_entry(now: Entry, *, start: str, title: str | None = None, guests: list[str] | None = None,
               organiser: str | None = None, own: frozenset[str] = frozenset()) -> None:
    differences = []
    if title is not None and not same_title(now.title, title):
        differences.append("title")
    if not same_time(now.start, start):
        differences.append("start")
    if guests is not None and {address(g) for g in guests} - own != now.guests:
        differences.append("guests")
    if organiser is not None and address(organiser) != now.organiser:
        differences.append("organiser")
    if differences:
        raise Changed(f"This entry is not what you read: {', '.join(differences)} changed.", now)
