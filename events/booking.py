from dataclasses import dataclass, replace
from enum import StrEnum

from django.contrib.auth.models import AnonymousUser
from django.db.models import Q
from django.utils import timezone

from accounts.models import User

from .models import Event, Reservation, WaitlistEntry


class Past(StrEnum):
    """Where a past event is: once it has started, the page offers no actions."""

    STARTED = 'started'
    ENDED = 'ended'


class Action(StrEnum):
    """What an event page's action area shows."""

    LOG_IN = 'log_in'
    RESERVATION = 'reservation'  # the user's held or confirmed reservation
    WAITLIST_SPOT = 'waitlist_spot'
    RESERVE = 'reserve'
    JOIN_WAITLIST = 'join_waitlist'


@dataclass(frozen=True, kw_only=True)
class Booking:
    """The live part of an event page: seats left and the user's action area.

    It changes with every reservation and differs per user, so it must stay outside any cache. Seats left and capacity
    come from a query of their own, never from annotations on the event, so caching the event's lookup or its details
    can't freeze the count. Everything else comes from the event passed in: its status and times decide whether the
    event is cancelled, past or a draft. That event must therefore be current, for example by keying any cache of it
    on updated_at.
    """

    # Both None where a count means nothing: cancelled and past events. Capacity is read in the same query as the
    # count, so the two always match.
    seats_left: int | None = None
    capacity: int | None = None
    action: Action | None = None  # None means no actions: cancelled, draft and past events
    past: Past | None = None
    reservation: Reservation | None = None
    # A hold past its expires_at, which the expiry job hasn't marked expired yet. It still takes the seat.
    hold_expired: bool = False
    waitlist_position: int | None = None

    @property
    def can_reserve(self) -> bool:
        # Someone on the waitlist may take a free seat too, or a newcomer could take it from under them.
        return self.action == Action.RESERVE or (self.action == Action.WAITLIST_SPOT and bool(self.seats_left))


def get_booking(event: Event, user: User | AnonymousUser) -> Booking:
    """Build the booking panel for an event, which must be current (see Booking).

    Raises Event.DoesNotExist if the event was deleted after it was looked up, but only where it reads seats: a
    cancelled or past event needs no further query, so a deleted one still renders.
    """
    if event.status == Event.Status.CANCELLED:
        return Booking()
    now = timezone.now()
    if event.ends_at <= now:
        return Booking(past=Past.ENDED)
    if event.starts_at <= now:
        return Booking(past=Past.STARTED)

    fresh = Event.objects.filter(pk=event.pk).with_seats_left().only('capacity').get()
    seats = Booking(seats_left=fresh.seats_left, capacity=fresh.capacity)
    if event.status == Event.Status.DRAFT:
        # Its owner sees the page as it will look, but nobody can book a draft.
        return seats
    if not user.is_authenticated:
        return replace(seats, action=Action.LOG_IN)
    if reservation := Reservation.objects.active().filter(event=event, user=user).first():
        expires_at = reservation.expires_at  # set for every hold, by a check constraint
        hold_expired = reservation.status == Reservation.Status.HELD and expires_at is not None and expires_at <= now
        return replace(seats, action=Action.RESERVATION, reservation=reservation, hold_expired=hold_expired)
    if entry := WaitlistEntry.objects.filter(event=event, user=user).first():
        return replace(seats, action=Action.WAITLIST_SPOT, waitlist_position=waitlist_position(entry))
    return replace(seats, action=Action.RESERVE if fresh.seats_left else Action.JOIN_WAITLIST)


def waitlist_position(entry: WaitlistEntry) -> int:
    """The entry's place in its event's waitlist, from 1, in WaitlistEntry's ordering: created_at, then pk."""
    ahead = Q(created_at__lt=entry.created_at) | Q(created_at=entry.created_at, pk__lt=entry.pk)
    return WaitlistEntry.objects.filter(ahead, event_id=entry.event_id).count() + 1
