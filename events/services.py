import logging
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from celery import Task
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from accounts.models import User

from .emails import send_event_cancelled_email, send_reservation_confirmed_email, send_waitlist_promoted_email
from .models import Event, Reservation, WaitlistEntry
from .models.event import violates
from .models.reservation import ACTIVE_UNIQUE_CONSTRAINT, ReservationStatus
from .models.waitlist import WAITLIST_UNIQUE_CONSTRAINT

# Not under the django logger: with DEBUG off and no LOGGING setting, Django's own loggers drop errors, while Python
# still prints this one's to stderr.
logger = logging.getLogger(__name__)


def _queue_on_commit(task: Task[..., None], *args: int) -> None:
    """Queue the task, called with the ids given, once the current transaction commits, so a rollback sends nothing.

    Outside a transaction, it's queued at once. An error queueing it, such as a broker that's down, is logged rather
    than raised: whatever the caller changed has committed by then, and raised, it would turn the user's request into a
    500 page. The log line names the task and the ids, so it's the record of what to queue again.
    """

    def queue() -> None:
        try:
            task.delay(*args)
        except Exception:
            logger.exception('Could not queue %s with %s.', task.name, args)

    transaction.on_commit(queue)


def _queue_cancellation_emails_on_commit(event_id: int, user_ids: Sequence[int]) -> None:
    """Queue send_event_cancelled_email for each user, once the current transaction commits, as _queue_on_commit() does.

    Stops at the first error and logs the users not queued, in one line, and the error. Queueing runs on the request's
    thread, and a broker that's down makes every call wait out its connection attempts: for a large event, going on
    would hold the organizer's request past the web server's timeout, after the cancel had already committed.
    """

    def queue() -> None:
        for index, user_id in enumerate(user_ids):
            try:
                send_event_cancelled_email.delay(event_id, user_id)
            except Exception:
                logger.exception(
                    'Could not queue %s with %s, so not queueing it for these users either: %s.',
                    send_event_cancelled_email.name,
                    (event_id, user_id),
                    list(user_ids[index + 1 :]),
                )
                return

    if user_ids:
        transaction.on_commit(queue)


def _queue_promotion_emails_on_commit(reservation_ids: Sequence[int]) -> None:
    """Queue send_waitlist_promoted_email for each reservation on commit, as _queue_on_commit() does.

    Stops at the first error and logs the reservations not queued, in one line, and the error, for the reason
    _queue_cancellation_emails_on_commit() does: a capacity raised by hundreds would otherwise hold the request, which
    has already committed, past the web server's timeout while the broker is down.
    """

    def queue() -> None:
        for index, reservation_id in enumerate(reservation_ids):
            try:
                send_waitlist_promoted_email.delay(reservation_id)
            except Exception:
                logger.exception(
                    'Could not queue %s with %s, so not queueing it for these reservations either: %s.',
                    send_waitlist_promoted_email.name,
                    (reservation_id,),
                    list(reservation_ids[index + 1 :]),
                )
                return

    if reservation_ids:
        transaction.on_commit(queue)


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
    waitlist is emptied. Once that commits, an email task is queued for each affected attendee (see
    affected_attendees()), so each gets one email, even with both a reservation and a waitlist spot. If queueing fails,
    it stops there and logs the attendees left (see _queue_cancellation_emails_on_commit()). The event passed in is
    refreshed from the stored row either way.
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
        _queue_cancellation_emails_on_commit(event.pk, [user.pk for user in attendees])
    return True


# Reservations


class ReservationError(Exception):
    """A reservation or waitlist change the service refused. Views turn each kind into a message for the user."""


class EventNotOpen(ReservationError):
    """The event can't be reserved, nor its waitlist joined: it isn't published, or it has already started."""


class EventFull(ReservationError):
    """Every seat of the event is held or confirmed."""


class AlreadyReserved(ReservationError):
    """The user already has a held or confirmed reservation for the event."""


class EventNotFull(ReservationError):
    """The event has a free seat, so its waitlist can't be joined: the user can reserve it."""


class AlreadyWaitlisted(ReservationError):
    """The user is already on the event's waitlist."""


class EventStarted(ReservationError):
    """The event has started, so its reservations can no longer be confirmed or cancelled."""


class HoldExpired(ReservationError):
    """The hold reached its expires_at before it was confirmed or cancelled, and its seat is gone."""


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

    The hold ends when the event starts if that's sooner (see _hold_expires_at()). A hold past its expires_at still
    takes its seat until it's marked expired. A user on the event's waitlist leaves it once they have the seat, in the
    same transaction.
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
                expires_at=_hold_expires_at(locked, now),
            )
        except IntegrityError as exc:
            if violates(exc, ACTIVE_UNIQUE_CONSTRAINT):
                raise AlreadyReserved(f'User {user.pk} already has a reservation for event {locked.pk}.') from exc
            raise
        # Left on it, they'd still count ahead of everyone behind them, and promotion could pick them for a second seat.
        WaitlistEntry.objects.filter(event=locked, user=user).delete()
        return reservation


def confirm(reservation: Reservation) -> None:
    """Confirm a hold before its expires_at, setting confirmed_at, and once that has committed, email the user.

    Raises EventStarted, changing nothing, once the reservation's event has started: its page offers no actions then.
    Otherwise, at or after its expires_at, the hold is marked expired, its seat goes to the waitlist, and once that has
    committed HoldExpired is raised. HoldExpired is raised too for a hold already marked expired, and InvalidTransition
    for a reservation that is confirmed or cancelled. The reservation passed in is refreshed from the stored row either
    way. Raises Reservation.DoesNotExist if the reservation has been deleted.

    Durable: a caller's transaction would otherwise hold the expiry back, and roll it back when HoldExpired passes
    through it. So it can't be called inside one, and raises RuntimeError there.
    """
    with transaction.atomic(durable=True):
        event = _lock(reservation)
        now = timezone.now()
        _check_not_started(event, reservation, now)
        expired = _expire_if_due(reservation, event, now)
        if not expired:
            _move(reservation, Reservation.Status.CONFIRMED, confirmed_at=now)
            _queue_on_commit(send_reservation_confirmed_email, reservation.pk)
    # Outside the block: raised inside it, the exception would roll the expiry back.
    if expired:
        raise HoldExpired(f'The hold on reservation {reservation.pk} has expired.')


def is_reservation_cancellable(reservation: Reservation) -> bool:
    """Whether cancel() would cancel the reservation as the instance and its event have it.

    That is a confirmed reservation or a hold before its expires_at, for an event that hasn't started.
    """
    now = timezone.now()
    if reservation.event.starts_at <= now:
        return False
    if reservation.status == Reservation.Status.CONFIRMED:
        return True
    return reservation.status == Reservation.Status.HELD and not reservation.is_hold_expired(now)


def cancel(reservation: Reservation) -> None:
    """Cancel a held or confirmed reservation, and give its seat to the waitlist.

    Raises EventStarted, changing nothing, once the reservation's event has started: a confirmed reservation then
    records who came, and the page offers no actions. Otherwise, a hold at or after its expires_at is marked expired
    instead, as confirm() marks it, its seat still goes to the waitlist, and once that has committed HoldExpired is
    raised. HoldExpired is raised too for a hold already marked expired, and InvalidTransition for a reservation that
    is already cancelled. The reservation passed in is refreshed from the stored row either way. Raises
    Reservation.DoesNotExist if the reservation has been deleted.

    Durable, as confirm() is and for the same reason, so it raises RuntimeError inside a transaction.
    """
    with transaction.atomic(durable=True):
        event = _lock(reservation)
        now = timezone.now()
        _check_not_started(event, reservation, now)
        expired = _expire_if_due(reservation, event, now)
        if not expired:
            _move(reservation, Reservation.Status.CANCELLED)
            promote_waitlist(event)
    # Outside the block: raised inside it, the exception would roll the expiry back.
    if expired:
        raise HoldExpired(f'The hold on reservation {reservation.pk} has expired.')


def promote_waitlist(event: Event) -> None:
    """Give the event's free seats to its waitlist, earliest entry first, and once that has committed, email each user.

    Each entry taken is deleted and becomes a held reservation for SEAT_HOLD_MINUTES, as reserve() makes it, and the
    email (see send_waitlist_promoted_email()) says so. Goes by the stored event row, locked until the transaction
    ends, as reserve() does, so a seat can't be reserved by someone else between being freed and given to the waitlist.
    Call it in the transaction that freed the seat, after the change, so that the two commit or roll back together.
    Raises Event.DoesNotExist if the event has been deleted.

    Entries of users who already have a held or confirmed reservation, such as one made in the admin, are removed
    without taking a seat. It does nothing unless the event is published and hasn't started, as reserve() has it: a hold
    on one that has started could never be confirmed (see confirm()). The waitlist stays as it is then.

    Idempotent: it takes only seats that are free and entries that are there, so a second call, once the first has taken
    them, does nothing.
    """
    with transaction.atomic():
        locked = Event.objects.select_for_update().get(pk=event.pk)
        now = timezone.now()
        if locked.status != Event.Status.PUBLISHED or locked.starts_at <= now:
            return
        active = Reservation.objects.active().filter(event=locked)
        # So the entries left are all of users without a seat, and each can be given one. Not a guarantee: the
        # reservation admin doesn't lock the event, so it can add one for a user on the waitlist before the loop reaches
        # them (see the except below).
        WaitlistEntry.objects.filter(event=locked, user__in=active.values('user')).delete()
        free_seats = locked.capacity - active.count()
        promoted: list[int] = []
        while free_seats > 0:
            # Ordered here, not left to the model's Meta.ordering, so the earliest entry is what this reads.
            # Locked too, so a user leaving the waitlist now (see leave_waitlist(), which doesn't lock the event) waits
            # for this transaction, rather than being given a seat after they left.
            entry = WaitlistEntry.objects.filter(event=locked).order_by('created_at', 'pk').select_for_update().first()
            if entry is None:
                break
            entry.delete()
            try:
                # A savepoint, so the failed insert doesn't leave the whole transaction, and the caller's cancel or
                # confirm with it, unusable.
                with transaction.atomic():
                    reservation = Reservation.objects.create(
                        event=locked,
                        user_id=entry.user_id,
                        status=Reservation.Status.HELD,
                        expires_at=_hold_expires_at(locked, now),
                    )
            except IntegrityError as exc:
                if not violates(exc, ACTIVE_UNIQUE_CONSTRAINT):
                    raise
                # The user got a seat from a reservation added since the count, which takes the seat this one would
                # have. They're off the waitlist now and need no email, so the next entry is looked at.
                free_seats -= 1
                continue
            promoted.append(reservation.pk)
            free_seats -= 1
        _queue_promotion_emails_on_commit(promoted)


def expire_overdue_holds() -> int:
    """Mark every hold at or past its expires_at expired, give each affected event's free seats to its waitlist, and
    return how many holds were expired. Run by the expiry job every minute.

    One update, filtered as is_hold_expired() has it, so it uses the partial index on held reservations' expires_at.
    update() returns only a count, so the affected events are read first, with the same filter and the same now. A hold
    that reserve() or promote_waitlist() makes in between mostly expires later than now, so the update leaves it alone.
    One made just before its event starts ends when it starts, and if this now is past that, the update expires it
    without its event having been read. That event has started, though, so promoting it would do nothing. A hold read
    that the update then leaves alone, such as one confirmed in between, only means a promotion that finds no free seat.

    Each run also promotes the published events yet to start that have both a free seat and a waitlist: those an
    earlier run expired holds on but didn't promote, because the promotion failed or the worker stopped first. A held
    reservation saved in the admin between the read and the update, with an expires_at already past, is covered too:
    the update expires it and the same run promotes its event that way, or, if nothing else was overdue, the update is
    skipped, and the next run expires it and promotes its event. In a consistent state there are no such events, so a
    second run still changes nothing.

    The read and the update are one durable transaction, which commits before the promotions, each of which runs in
    its own. The update locks reservations and promotion then locks their event, the reverse of the order confirm()
    and cancel() lock in, so holding the update's locks through the promotions could deadlock with them. A caller's
    transaction would hold them that long, so it can't be called inside one, and raises RuntimeError there. A
    promotion that fails is logged with the event's id, and the others still run.

    The update can still deadlock with cancel_event(), whose own update locks the same holds, in another order. Postgres
    then aborts one of the two. If it's this one, nothing has changed, and the next run, a minute later, expires the
    holds. If it's cancel_event(), the organizer sees an error page and can cancel again.

    Idempotent: a second run finds no hold to expire and no event to promote, so it changes nothing.
    """
    now = timezone.now()
    overdue = Reservation.objects.filter(status=Reservation.Status.HELD, expires_at__lte=now)
    with transaction.atomic(durable=True):
        event_ids = set(overdue.values_list('event_id', flat=True).distinct())
        expired = overdue.update(status=Reservation.Status.EXPIRED) if event_ids else 0
    # Read after the update, so the seats it freed count. The events with a waitlist first, and then the seats of those
    # alone: in one query, Postgres would count the seats of every upcoming event before joining the waitlist.
    waitlisted = set(
        WaitlistEntry.objects.filter(event__status=Event.Status.PUBLISHED, event__starts_at__gt=now)
        .values_list('event_id', flat=True)
        .distinct()
    )
    stranded = set(
        Event.objects.filter(pk__in=waitlisted).with_seats_left().filter(seats_left__gt=0).values_list('pk', flat=True)
    )
    for event in Event.objects.filter(pk__in=event_ids | stranded).order_by('pk'):
        try:
            promote_waitlist(event)
        except Exception:
            logger.exception('Could not promote the waitlist of event %s.', event.pk)
    return expired


def _hold_expires_at(event: Event, now: datetime) -> datetime:
    """When a hold made at the time given ends: SEAT_HOLD_MINUTES later, or when the event starts if that's sooner.

    From the start on a hold can't be confirmed (see confirm()), so a longer one would count down past the point it
    could be used.
    """
    return min(now + timedelta(minutes=settings.SEAT_HOLD_MINUTES), event.starts_at)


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


def _check_not_started(event: Event, reservation: Reservation, now: datetime) -> None:
    """Raise EventStarted if the event, locked by _lock(), has started: as reserve() and the event's page count it."""
    if event.starts_at <= now:
        raise EventStarted(f'Event {event.pk} has started, so reservation {reservation.pk} can no longer change.')


def _expire_if_due(reservation: Reservation, event: Event, now: datetime) -> bool:
    """Whether the reservation, locked by _lock(), is an expired hold.

    A hold at or after its expires_at that the expiry job hasn't marked yet is marked expired here, and its seat goes to
    the waitlist, as the job would. The caller then raises HoldExpired once its transaction has committed.
    """
    if reservation.status == Reservation.Status.EXPIRED:
        return True
    if not reservation.is_hold_expired(now):
        return False
    _move(reservation, Reservation.Status.EXPIRED)
    promote_waitlist(event)
    return True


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


# The waitlist


def join_waitlist(user: User, event: Event) -> WaitlistEntry:
    """Put the user at the end of the event's waitlist, and return their new entry.

    Goes by the stored event row, locked until the transaction ends, as reserve() does, so a seat can't be taken or the
    event cancelled between the checks and the insert. Raises EventNotOpen unless the event is published and hasn't
    started, AlreadyReserved if the user has a held or confirmed reservation for it, EventNotFull if it has a free seat
    (the user can reserve it instead), and AlreadyWaitlisted if the user is on its waitlist already. Raises
    Event.DoesNotExist if the event has been deleted.

    A hold past its expires_at still takes its seat until it's marked expired, so it counts as taken here too, as in
    reserve() and on the event's page.
    """
    with transaction.atomic():
        locked = Event.objects.select_for_update().get(pk=event.pk)
        if locked.status != Event.Status.PUBLISHED or locked.starts_at <= timezone.now():
            raise EventNotOpen(f'Event {locked.pk} is not open for its waitlist.')
        active = Reservation.objects.active().filter(event=locked)
        if active.filter(user=user).exists():
            raise AlreadyReserved(f'User {user.pk} already has a reservation for event {locked.pk}.')
        if active.count() < locked.capacity:
            raise EventNotFull(f'Event {locked.pk} has a free seat.')
        # No savepoint around the insert, as in reserve(): if it fails, the exception raised below rolls the block back.
        try:
            return WaitlistEntry.objects.create(event=locked, user=user)
        except IntegrityError as exc:
            if violates(exc, WAITLIST_UNIQUE_CONSTRAINT):
                # Another request of the user's got in first, such as from a double click.
                raise AlreadyWaitlisted(f'User {user.pk} is already on the waitlist for event {locked.pk}.') from exc
            raise


def leave_waitlist(user: User, event: Event) -> bool:
    """Take the user off the event's waitlist, and return whether they were on it.

    Whatever the event's state, so the user can always leave. Those behind them move up on their own: a position is
    the number of entries ahead (see waitlist_position()), and nothing is stored.
    """
    deleted, _ = WaitlistEntry.objects.filter(event=event, user=user).delete()
    return deleted > 0
