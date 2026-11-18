"""The emails Seatly sends, each as a Celery task.

Imports only models and Django, so that services.py can import it to queue the tasks and tasks.py can import it for the
worker to register them, without the two importing each other. Each task takes ids, not model instances, so it reads the
stored rows when it runs, not what they were when it was queued, and sends nothing if they no longer call for the email:
the reservation was cancelled, say, or the event has gone.

A task that can't send retries a few times with a growing delay, for a mail server that is briefly unreachable. Once
it gives up it raises, so Celery marks it failed and the worker logs it with the ids it was called with: the record of
whom to email again.
"""

from smtplib import SMTPRecipientsRefused, SMTPSenderRefused

from celery import shared_task
from django.conf import settings
from django.core.mail import EmailMessage, mailers
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from accounts.models import User

from .models import Event, Reservation

# SMTPException and the connection errors of smtplib and socket are all OSErrors. Not retried: an address or a sender
# that the server refuses, which it would only refuse again.
email_task = shared_task(
    ignore_result=True,
    autoretry_for=(OSError,),
    dont_autoretry_for=(SMTPRecipientsRefused, SMTPSenderRefused),
    retry_backoff=True,
    max_retries=3,
)

CANCELLED_EMAIL_TEMPLATE = 'events/emails/event_cancelled.txt'
CONFIRMED_EMAIL_TEMPLATE = 'events/emails/reservation_confirmed.txt'
PROMOTED_EMAIL_TEMPLATE = 'events/emails/waitlist_promoted.txt'


@email_task
def send_reservation_confirmed_email(reservation_id: int) -> None:
    """Email the reservation's user that their seat is confirmed, unless it no longer is."""
    reservation = _get_reservation(reservation_id, Reservation.Status.CONFIRMED)
    if reservation is None:
        return
    _send(
        subject=_email_subject('Seat confirmed', reservation.event),
        template=CONFIRMED_EMAIL_TEMPLATE,
        context={'event': reservation.event, 'user': reservation.user},
        user=reservation.user,
    )


@email_task
def send_waitlist_promoted_email(reservation_id: int) -> None:
    """Email the reservation's user that a seat has opened for them: a hold from the waitlist, unless it is no longer
    held or has expired.

    The email links to the event's page, where they confirm the seat, and says when the hold expires.
    """
    reservation = _get_reservation(reservation_id, Reservation.Status.HELD)
    # A hold past its expires_at stays held until the expiry job marks it, but it can no longer be confirmed.
    if reservation is None or reservation.is_hold_expired(timezone.now()):
        return
    _send(
        subject=_email_subject('A seat opened up', reservation.event),
        template=PROMOTED_EMAIL_TEMPLATE,
        context={
            'event': reservation.event,
            'user': reservation.user,
            'reservation': reservation,
            'event_url': _event_url(reservation.event),
        },
        user=reservation.user,
    )


@email_task
def send_event_cancelled_email(event_id: int, user_id: int) -> None:
    """Email the user that the event is cancelled, unless it no longer is, or the event or the user has gone.

    One message for one person, so attendees never see each other's addresses, and one that can't be sent costs only
    its own task.
    """
    event = Event.objects.filter(pk=event_id, status=Event.Status.CANCELLED).first()
    user = User.objects.filter(pk=user_id).first()
    if event is None or user is None:
        return
    _send(
        subject=_email_subject('Cancelled', event),
        template=CANCELLED_EMAIL_TEMPLATE,
        context={'event': event, 'user': user},
        user=user,
    )


def _email_subject(prefix: str, event: Event) -> str:
    """'<prefix>: <event title>', on one line.

    Django rejects a newline in a header, and nothing stops a title from having one.
    """
    return ' '.join(f'{prefix}: {event.title}'.splitlines())


def _event_url(event: Event) -> str:
    """The absolute URL of the event's page, for an email, which has no request to build it from."""
    return settings.SITE_URL.rstrip('/') + reverse('events:event_detail', args=[event.slug])


def _get_reservation(reservation_id: int, status: str) -> Reservation | None:
    """The reservation with its event and user, or None if it has gone or has any other status than the one given."""
    return Reservation.objects.select_related('event', 'user').filter(pk=reservation_id, status=status).first()


def _send(*, subject: str, template: str, context: dict[str, object], user: User) -> None:
    body = render_to_string(template, context)
    # Opens a connection and closes it again, even when sending fails.
    mailers.default.send_messages([EmailMessage(subject=subject, body=body, to=[user.email])])
