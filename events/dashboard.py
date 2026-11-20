from dataclasses import dataclass

from accounts.models import User

from .models import Event
from .permissions import can_edit_event, can_manage_event
from .services import is_cancellable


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
