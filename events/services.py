import logging
from collections.abc import Collection, Mapping
from contextlib import suppress
from datetime import timedelta
from typing import Any, Final

from django.conf import settings
from django.core.mail import EmailMessage, mailers
from django.core.mail.backends.base import BaseEmailBackend
from django.db import IntegrityError, transaction
from django.db.models import Q, QuerySet
from django.template.loader import render_to_string
from django.utils import timezone

from accounts.models import User

from .models import Event, Reservation, WaitlistEntry
from .models.event import violates
from .models.reservation import ACTIVE_UNIQUE_CONSTRAINT, ReservationStatus

# Not under the django logger: with DEBUG off and no LOGGING setting, Django's own loggers drop errors, while Python
# still prints this one's to stderr.
logger = logging.getLogger(__name__)

CANCELLED_EMAIL_TEMPLATE = 'events/emails/event_cancelled.txt'


def publish_event(event: Event) -> bool:
    """Publish the event if it's a draft, and return whether it was one.

    A single conditional UPDATE, so it goes by the stored status rather than the instance's, which may be stale: after
    a second click on the button, or a change in the admin. The event passed in gets the stored status and updated_at
    either way. Raises Event.DoesNotExist if the event has been deleted.
    """
    published = Event.objects.filter(pk=event.pk, status=Event.Status.DRAFT).update(
        # update() skips auto_now, and anything cached on the event is keyed on updated_at.
        status=Event.Status.PUBLISHED,
        updated_at=timezone.now(),
    )
    event.refresh_from_db(fields=['status', 'updated_at'])
    return published == 1


def affected_attendees(event: Event) -> QuerySet[User]:
    """Everyone that cancelling the event affects: whoever has a held or confirmed reservation or a waitlist spot."""
    reserved = Reservation.objects.active().filter(event=event).values('user')
    waitlisted = WaitlistEntry.objects.filter(event=event).values('user')
    return User.objects.filter(Q(pk__in=reserved) | Q(pk__in=waitlisted))


def count_cancellation_emails(events: Collection[Event]) -> int:
    """How many emails cancelling the events would send: one to each of each event's affected_attendees().

    So someone with a reservation or a waitlist spot for two of them counts twice. One query, however many events.
    """
    reserved = Reservation.objects.active().filter(event__in=events).values('event', 'user')
    waitlisted = WaitlistEntry.objects.filter(event__in=events).values('event', 'user')
    # UNION, not UNION ALL: someone with both a reservation and a waitlist spot for an event gets one email for it.
    return reserved.union(waitlisted).count()


def is_cancellable(event: Event) -> bool:
    """Whether cancel_event() would cancel the event as the instance has it: published, and not ended yet.

    A draft was never public, and cancelling it would show it to everyone. An event that has ended happened: cancelling
    it would cancel the confirmed reservations that record who came, and tell those people it was called off. One
    under way can still be cancelled, such as when it has to stop early.
    """
    return event.status == Event.Status.PUBLISHED and event.ends_at > timezone.now()


def cancel_event(event: Event) -> bool:
    """Cancel the event if is_cancellable(), going by the stored row, and return whether it did.

    In one transaction, the event's status becomes cancelled, each held or confirmed reservation is cancelled and the
    waitlist is emptied. Once that commits, each affected attendee (see affected_attendees()) gets one email, even
    with both a reservation and a waitlist spot. The event passed in is refreshed from the stored row either way.
    Raises Event.DoesNotExist if the event has been deleted.

    The event's row stays locked until the transaction ends, so whatever creates reservations or waitlist entries must
    lock it too, and check its status after. Otherwise one could be added after the attendees are read and stay active.
    """
    with transaction.atomic():
        event.refresh_from_db(from_queryset=Event.objects.select_for_update())
        if not is_cancellable(event):
            return False
        attendees = list(affected_attendees(event).order_by('pk'))
        Reservation.objects.active().filter(event=event).update(status=Reservation.Status.CANCELLED)
        WaitlistEntry.objects.filter(event=event).delete()
        event.status = Event.Status.CANCELLED
        event.save(update_fields=['status', 'updated_at'])
        if attendees:
            # A named function rather than a partial: a callback that raises is logged by its __qualname__, and a
            # partial has none, so the log line would list every attendee.
            def send_emails() -> None:
                send_cancelled_emails(event, attendees)

            # Robust: the cancel has committed by then, so an error is logged rather than raised. Raised, it would turn
            # the organizer's cancel into a 500 page. send_cancelled_emails() handles mail errors itself; this is for
            # anything else.
            transaction.on_commit(send_emails, robust=True)
    return True


def send_cancelled_emails(event: Event, attendees: list[User]) -> None:
    """Email each attendee that the event is cancelled, one message each.

    Each message is sent on its own, so a refused address or a dropped connection loses only the message it hits: the
    rest are still sent, and the error is logged with the attendee's pk, as a record of whom to email again. The
    messages share one connection to the mail server, which is reopened after a failure.

    Sent synchronously for now: the Celery tasks for emails move it to the background.
    """
    # Django rejects a newline in a header, and nothing stops a title from having one.
    subject = ' '.join(f'Cancelled: {event.title}'.splitlines())
    mailer = mailers.default
    try:
        for user in attendees:
            try:
                body = render_to_string(CANCELLED_EMAIL_TEMPLATE, {'event': event, 'user': user})
                # Opens the connection the first time, and again after a failure closed it. send_messages() leaves an
                # open connection open: it closes only one it opened itself.
                mailer.open()
                mailer.send_messages([EmailMessage(subject=subject, body=body, to=[user.email])])
            except Exception:
                # Any error, not only the mail server's: one attendee's failure mustn't cost the others their email.
                logger.exception('Could not email user %s that event %s is cancelled.', user.pk, event.pk)
                # So the next message gets a new connection, in case this one broke.
                _close_quietly(mailer)
    finally:
        _close_quietly(mailer)


def _close_quietly(mailer: BaseEmailBackend) -> None:
    # Closing a broken connection can raise, and there's nothing left to do about it.
    with suppress(Exception):
        mailer.close()


# Reservations


class ReservationError(Exception):
    """A reservation change the service refused. Views turn each kind into a message for the user."""


class EventNotOpen(ReservationError):
    """The event can't be reserved: it isn't published, or it has already started."""


class EventFull(ReservationError):
    """Every seat of the event is held or confirmed."""


class AlreadyReserved(ReservationError):
    """The user already has a held or confirmed reservation for the event."""


class HoldExpired(ReservationError):
    """The hold reached its expires_at before it was confirmed, and its seat is gone."""


class InvalidTransition(ReservationError):
    """The reservation's status doesn't allow the change, such as confirming a cancelled reservation."""


# The reservation state diagram. A hold is confirmed by its user, expires, or is cancelled, and a confirmed reservation
# can only be cancelled. Cancelled and expired are final.
TRANSITIONS: Final[Mapping[str, frozenset[str]]] = {
    Reservation.Status.HELD: frozenset(
        {Reservation.Status.CONFIRMED, Reservation.Status.EXPIRED, Reservation.Status.CANCELLED}
    ),
    Reservation.Status.CONFIRMED: frozenset({Reservation.Status.CANCELLED}),
}


def reserve(user: User, event: Event) -> Reservation:
    """Hold a seat of the event for the user, for SEAT_HOLD_MINUTES, and return the new held reservation.

    Goes by the stored event row, locked until the transaction ends, so two people can't both take the last seat: the
    second waits for the first to commit, then counts that seat as taken. Raises EventNotOpen unless the event is
    published and hasn't started, EventFull if every seat is held or confirmed, and AlreadyReserved if the user has a
    held or confirmed reservation for it, even when it's full. Raises Event.DoesNotExist if the event has been deleted.

    A hold past its expires_at still takes its seat until it's marked expired. A user on the event's waitlist leaves it
    once they have the seat, in the same transaction.
    """
    with transaction.atomic():
        locked = Event.objects.select_for_update().get(pk=event.pk)
        now = timezone.now()
        if locked.status != Event.Status.PUBLISHED or locked.starts_at <= now:
            raise EventNotOpen(f'Event {locked.pk} is not open for reservations.')
        active = Reservation.objects.active().filter(event=locked)
        if active.count() >= locked.capacity:
            # Their own reservation may be what fills it, and they'd be offered the waitlist instead of their seat.
            if active.filter(user=user).exists():
                raise AlreadyReserved(f'User {user.pk} already has a reservation for event {locked.pk}.')
            raise EventFull(f'Event {locked.pk} is full.')
        # No savepoint around the insert: if it fails, the exception raised below rolls this whole block back.
        try:
            reservation = Reservation.objects.create(
                event=locked,
                user=user,
                status=Reservation.Status.HELD,
                expires_at=now + timedelta(minutes=settings.SEAT_HOLD_MINUTES),
            )
        except IntegrityError as exc:
            if violates(exc, ACTIVE_UNIQUE_CONSTRAINT):
                raise AlreadyReserved(f'User {user.pk} already has a reservation for event {locked.pk}.') from exc
            raise
        # Left on it, they'd still count ahead of everyone behind them, and promotion could pick them for a second seat.
        WaitlistEntry.objects.filter(event=locked, user=user).delete()
        return reservation


def confirm(reservation: Reservation) -> None:
    """Confirm a hold before its expires_at, setting confirmed_at.

    At or after its expires_at, the hold is marked expired, its seat goes to the waitlist, and once that has committed
    HoldExpired is raised. HoldExpired is raised too for a hold already marked expired, and InvalidTransition for a
    reservation that is confirmed or cancelled. The reservation passed in is refreshed from the stored row either way.
    Raises Reservation.DoesNotExist if the reservation has been deleted.

    Durable: a caller's transaction would otherwise hold the expiry back, and roll it back when HoldExpired passes
    through it. So it can't be called inside one, and raises RuntimeError there.
    """
    with transaction.atomic(durable=True):
        event = _lock(reservation)
        if reservation.status == Reservation.Status.EXPIRED:
            raise HoldExpired(f'The hold on reservation {reservation.pk} has expired.')
        now = timezone.now()
        expires_at = reservation.expires_at  # set for every hold, by a check constraint
        expired = reservation.status == Reservation.Status.HELD and expires_at is not None and expires_at <= now
        if expired:
            _move(reservation, Reservation.Status.EXPIRED)
            promote_waitlist(event)
        else:
            _move(reservation, Reservation.Status.CONFIRMED, confirmed_at=now)
    # Outside the block: raised inside it, the exception would roll the expiry back.
    if expired:
        raise HoldExpired(f'The hold on reservation {reservation.pk} has expired.')


def cancel(reservation: Reservation) -> None:
    """Cancel a held or confirmed reservation, and give its seat to the waitlist.

    Raises InvalidTransition for a reservation that is already cancelled or expired. The reservation passed in is
    refreshed from the stored row either way. Raises Reservation.DoesNotExist if the reservation has been deleted.
    """
    with transaction.atomic():
        event = _lock(reservation)
        _move(reservation, Reservation.Status.CANCELLED)
        promote_waitlist(event)


def promote_waitlist(event: Event) -> None:
    """Give the event's free seats to its waitlist. A no-op until waitlist promotion exists.

    Called in the transaction that freed a seat, after the change and with the event locked, so the seat can go to the
    waitlist before anyone else can reserve it.
    """


def _lock(reservation: Reservation) -> Event:
    """Lock the reservation's event, then the reservation, refresh the reservation from its row, and return the event.

    The event first, as reserve() and cancel_event() lock: cancel_event() locks the event and then the reservations it
    cancels, so a change that locked the reservation first and the event after, to promote the waitlist, could deadlock
    with it. Locking the reservation too means a change made to it since it was read, such as by the expiry job, is
    seen rather than overwritten.
    """
    event = Event.objects.select_for_update().get(pk=reservation.event_id)
    reservation.refresh_from_db(from_queryset=Reservation.objects.select_for_update())
    return event


def _move(reservation: Reservation, to: ReservationStatus, **fields: Any) -> None:
    """Move the reservation to the status given and save it, with any other fields given, or raise InvalidTransition.

    Saves nothing else, and changes nothing on the instance when it raises.
    """
    if to not in TRANSITIONS.get(reservation.status, frozenset()):
        raise InvalidTransition(f'Reservation {reservation.pk} cannot go from {reservation.status} to {to}.')
    reservation.status = to
    for name, value in fields.items():
        setattr(reservation, name, value)
    reservation.save(update_fields=['status', *fields])
