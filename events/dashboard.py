from dataclasses import dataclass
from typing import Final

from django.utils import timezone

from accounts.models import User

from .models import Event, Reservation
from .permissions import can_edit_event, can_manage_event
from .services import is_cancellable

ATTENDEES_CSV_HEADER: Final = ('username', 'email', 'confirmed at')

# A spreadsheet reads a cell that starts with one of these as a formula. Usernames and emails are the attendees' own,
# and the validators accept such values (+1+1, -2+3@example.com), so the organizer's spreadsheet could run them.
FORMULA_PREFIXES: Final = ('=', '+', '-', '@', '\t', '\r')


@dataclass(frozen=True, kw_only=True)
class DashboardRow:
    """An event on the organizer's dashboard, with its counts and the actions the organizer has on it."""

    event: Event
    confirmed: int
    held: int
    waitlisted: int
    # As on the event's own page, so no link leads to a page that refuses or redirects: a cancelled event can't be
    # edited, and only a published event that hasn't ended can be cancelled.
    can_edit: bool
    can_cancel: bool


def dashboard_rows(user: User) -> list[DashboardRow]:
    """The user's own events, in any status, latest start first, with their confirmed, held and waitlisted counts.

    One query, however many events. A held reservation counts until the expiry job marks it expired, as it keeps its
    seat until then.
    """
    events = Event.objects.filter(organizer=user).with_attendance_counts().order_by('-starts_at', '-pk')
    return [
        DashboardRow(
            event=event,
            confirmed=event.confirmed_count,
            held=event.held_count,
            waitlisted=event.waitlisted_count,
            can_edit=can_edit_event(user, event),
            can_cancel=can_manage_event(user, event) and is_cancellable(event),
        )
        for event in events
    ]


def csv_text(value: str) -> str:
    """The value as a spreadsheet cell of text: one that starts like a formula gets a leading ', so it isn't run."""
    return f"'{value}" if value.startswith(FORMULA_PREFIXES) else value


def attendees_csv_rows(event: Event) -> list[tuple[str, str, str]]:
    """The event's confirmed attendees as its CSV export's rows (see ATTENDEES_CSV_HEADER), earliest confirmed first.

    Only confirmed reservations: a hold may still lapse, and a cancelled or expired reservation gave its seat up. The
    time is in the current time zone, with its UTC offset. The username and email go through csv_text(). One query,
    however many attendees.
    """
    confirmed = (
        Reservation.objects.filter(event=event, status=Reservation.Status.CONFIRMED)
        .order_by('confirmed_at', 'pk')
        .values_list('user__username', 'user__email', 'confirmed_at')
    )
    return [
        # confirmed_at is set for every confirmed reservation, by a check constraint.
        (csv_text(username), csv_text(email), timezone.localtime(confirmed_at).isoformat(timespec='seconds'))
        for username, email, confirmed_at in confirmed
    ]
