import logging
from collections.abc import Collection
from contextlib import suppress

from django.core.mail import EmailMessage, mailers
from django.core.mail.backends.base import BaseEmailBackend
from django.db import transaction
from django.db.models import Q, QuerySet
from django.template.loader import render_to_string
from django.utils import timezone

from accounts.models import User

from .models import Event, Reservation, WaitlistEntry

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
