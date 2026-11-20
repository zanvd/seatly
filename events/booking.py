import math
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from django.contrib.auth.models import AnonymousUser
from django.db.models import Case, Count, Exists, OuterRef, Q, Subquery, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounts.models import User

from .models import Event, Reservation, WaitlistEntry
from .models.reservation import ACTIVE_STATUSES, ReservationStatus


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
    event is cancelled, past or a draft. That event must therefore be current: the page reads it from the database on
    every request, and caches only its details (see events/cache.py), which the booking doesn't depend on.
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
    # For a hold that hasn't expired: the seconds until it does (see hold_seconds_left()). The countdown starts here.
    hold_seconds_left: int | None = None
    waitlist_position: int | None = None

    @property
    def can_reserve(self) -> bool:
        # Someone on the waitlist may take a free seat too, or a newcomer could take it from under them.
        return self.action == Action.RESERVE or (self.action == Action.WAITLIST_SPOT and bool(self.seats_left))

    @property
    def hold_time_left(self) -> str:
        """hold_seconds_left as the countdown shows it (see countdown_text())."""
        return countdown_text(self.hold_seconds_left)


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
        return replace(
            seats,
            action=Action.RESERVATION,
            reservation=reservation,
            hold_expired=reservation.is_hold_expired(now),
            hold_seconds_left=hold_seconds_left(reservation, now),
        )
    if entry := WaitlistEntry.objects.filter(event=event, user=user).first():
        return replace(seats, action=Action.WAITLIST_SPOT, waitlist_position=waitlist_position(entry))
    return replace(seats, action=Action.RESERVE if fresh.seats_left else Action.JOIN_WAITLIST)


def waitlist_position(entry: WaitlistEntry) -> int:
    """The entry's place in its event's waitlist, from 1, in WaitlistEntry's ordering: created_at, then pk."""
    return WaitlistEntry.objects.filter(_ahead_of(entry.created_at, entry.pk), event_id=entry.event_id).count() + 1


def _ahead_of(created_at: datetime | OuterRef, pk: int | OuterRef) -> Q:
    """The entries ahead of the one with that created_at and pk, in WaitlistEntry's ordering: created_at, then pk.

    Their event isn't checked: that's the caller's.
    """
    return Q(created_at__lt=created_at) | Q(created_at=created_at, pk__lt=pk)


# Holds


def hold_seconds_left(reservation: Reservation, now: datetime) -> int | None:
    """For a hold before its expires_at, the seconds until then, rounded up, so at least 1; None for anything else.

    Rounded up, so a countdown that reaches 0:00 has reached expires_at.
    """
    expires_at = reservation.expires_at  # set for every hold, by a check constraint
    if reservation.status != Reservation.Status.HELD or expires_at is None or reservation.is_hold_expired(now):
        return None
    return math.ceil((expires_at - now).total_seconds())


def countdown_text(seconds: int | None) -> str:
    """Seconds as a hold's countdown shows them, M:SS, such as 9:05; '' for None."""
    if seconds is None:
        return ''
    minutes, rest = divmod(seconds, 60)
    return f'{minutes}:{rest:02}'


# My reservations


@dataclass(frozen=True, kw_only=True)
class MyReservation:
    """A row of the user's My reservations page: their reservation for an event, as it stands when the page renders."""

    reservation: Reservation  # with its event
    # The status the page shows: the stored one, with two exceptions (see _my_reservation()). A hold past its expires_at
    # shows as expired, and a held or confirmed reservation for a cancelled event as cancelled.
    status: ReservationStatus
    # For a hold that hasn't expired (see hold_seconds_left()). The countdown starts here.
    hold_seconds_left: int | None = None

    @property
    def status_label(self) -> str:
        return self.status.label

    @property
    def hold_time_left(self) -> str:
        """hold_seconds_left as the countdown shows it (see countdown_text())."""
        return countdown_text(self.hold_seconds_left)

    @property
    def can_confirm(self) -> bool:
        return self.status == Reservation.Status.HELD

    @property
    def can_cancel(self) -> bool:
        # Not an expired hold the job hasn't marked yet: its seat is as good as gone, and it shows as expired.
        return self.status in ACTIVE_STATUSES


@dataclass(frozen=True, kw_only=True)
class MyWaitlistSpot:
    """A waitlist spot on the user's My reservations page."""

    entry: WaitlistEntry  # with its event
    position: int  # see waitlist_position()


def my_reservations(user: User) -> list[MyReservation]:
    """The user's reservations for events that haven't started, soonest event first, one per event, in any status.

    For each event that's the held or confirmed reservation if there is one, else the latest: a hold that expired and
    was made again shows once, as the new hold. Drafts are left out, as their pages are only for their owners, while
    cancelled events stay in, and a held or confirmed reservation for one shows as cancelled. One query, however
    many rows.
    """
    now = timezone.now()
    # DISTINCT ON keeps the first row of each event in this ordering.
    one_per_event = (
        Reservation.objects.filter(user=user, event__starts_at__gt=now)
        .exclude(event__status=Event.Status.DRAFT)
        .order_by('event_id', Case(When(status__in=ACTIVE_STATUSES, then=0), default=1), '-created_at', '-pk')
        .distinct('event_id')
        .values('pk')
    )
    reservations = (
        Reservation.objects.filter(pk__in=one_per_event)
        .select_related('event')
        .order_by('event__starts_at', 'event_id')
    )
    return [_my_reservation(reservation, now) for reservation in reservations]


def _my_reservation(reservation: Reservation, now: datetime) -> MyReservation:
    if reservation.event.status == Event.Status.CANCELLED and reservation.status in ACTIVE_STATUSES:
        # Cancelling an event cancels its reservations, but the admin can set its status alone. Either way the seat is
        # gone, so this one gets no countdown or actions, as the event page offers none.
        return MyReservation(reservation=reservation, status=ReservationStatus.CANCELLED)
    if reservation.is_hold_expired(now):
        # As confirm() would expire it.
        return MyReservation(reservation=reservation, status=ReservationStatus.EXPIRED)
    return MyReservation(
        reservation=reservation,
        status=ReservationStatus(reservation.status),
        hold_seconds_left=hold_seconds_left(reservation, now),
    )


def my_waitlist_spots(user: User) -> list[MyWaitlistSpot]:
    """The user's waitlist spots for published events that haven't started, soonest event first, with their positions.

    Not for an event the user has a held or confirmed reservation for, as the event page shows only the reservation
    then. reserve() takes the user off the waitlist, so only the admin can make both. One query, however many spots.
    """
    reserved = Reservation.objects.active().filter(event_id=OuterRef('event_id'), user=user)
    # The count waitlist_position() makes, for each spot.
    ahead = (
        WaitlistEntry.objects.filter(_ahead_of(OuterRef('created_at'), OuterRef('pk')), event_id=OuterRef('event_id'))
        .order_by()
        .values('event_id')
        .annotate(n=Count('pk'))
        .values('n')
    )
    entries = (
        WaitlistEntry.objects.filter(user=user)
        .filter(event__status=Event.Status.PUBLISHED, event__starts_at__gt=timezone.now())
        .exclude(Exists(reserved))
        .select_related('event')
        .annotate(position=Coalesce(Subquery(ahead), 0) + 1)  # no entries ahead gives NULL, not 0
        .order_by('event__starts_at', 'event_id')
    )
    return [MyWaitlistSpot(entry=entry, position=entry.position) for entry in entries]
