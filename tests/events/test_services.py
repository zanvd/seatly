import logging
from collections.abc import Sequence
from datetime import timedelta
from smtplib import SMTPServerDisconnected
from typing import Any

import pytest
from django.conf import settings
from django.core.mail import EmailMessage
from django.core.mail.backends import locmem
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import dateformat, timezone
from pytest_django import DjangoCaptureOnCommitCallbacks

from accounts.models import User
from events import services
from events.models import Event, Reservation, WaitlistEntry
from events.services import (
    affected_attendees,
    cancel_event,
    count_cancellation_emails,
    is_cancellable,
    publish_event,
)
from tests.factories import MakeEvent, MakeReservation, MakeUser, MakeWaitlistEntry

pytestmark = pytest.mark.django_db

DRAFT = Event.Status.DRAFT
PUBLISHED = Event.Status.PUBLISHED
CANCELLED = Event.Status.CANCELLED

HELD = Reservation.Status.HELD
CONFIRMED = Reservation.Status.CONFIRMED


@pytest.fixture
def event(make_event: MakeEvent) -> Event:
    starts_at = timezone.now().replace(second=0, microsecond=0) + timedelta(days=2)
    return make_event(title='Jazz Night', venue='The Blue Room', starts_at=starts_at, status=PUBLISHED)


def recipients(outbox: list[EmailMessage]) -> list[list[str]]:
    return sorted(message.to for message in outbox)


def stored_status(reservation: Reservation) -> str:
    reservation.refresh_from_db()
    return reservation.status


# publish_event()


def test_publish_event_publishes_a_draft(make_event: MakeEvent) -> None:
    draft = make_event()
    before = draft.updated_at

    assert publish_event(draft) is True

    stored = Event.objects.get(pk=draft.pk)
    assert stored.status == PUBLISHED
    # Anything cached on the event is keyed on it.
    assert stored.updated_at > before
    # The instance passed in is up to date.
    assert (draft.status, draft.updated_at) == (stored.status, stored.updated_at)


@pytest.mark.parametrize('status', [PUBLISHED, CANCELLED])
def test_publish_event_leaves_published_and_cancelled_events_alone(make_event: MakeEvent, status: str) -> None:
    event = make_event(status=status)
    before = event.updated_at

    assert publish_event(event) is False

    event.refresh_from_db()
    assert event.status == status
    assert event.updated_at == before


def test_publish_event_goes_by_the_stored_status(make_event: MakeEvent) -> None:
    # Cancelled since the instance was read, such as in the admin.
    event = make_event()
    Event.objects.filter(pk=event.pk).update(status=CANCELLED)

    assert publish_event(event) is False

    assert event.status == CANCELLED
    assert Event.objects.get(pk=event.pk).status == CANCELLED


# affected_attendees()


def test_affected_attendees_are_those_with_an_active_reservation_or_a_waitlist_spot(
    make_user: MakeUser,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    event: Event,
) -> None:
    held, confirmed, waitlisted, both = make_user(), make_user(), make_user(), make_user()
    make_reservation(event=event, user=held)
    make_reservation(event=event, user=confirmed, status=CONFIRMED)
    make_waitlist_entry(event=event, user=waitlisted)
    make_reservation(event=event, user=both, status=CONFIRMED)
    make_waitlist_entry(event=event, user=both)
    # Not affected: inactive reservations, and other events' attendees.
    make_reservation(event=event, status=Reservation.Status.CANCELLED)
    make_reservation(event=event, status=Reservation.Status.EXPIRED)
    make_reservation()
    make_waitlist_entry()

    assert list(affected_attendees(event).order_by('pk')) == [held, confirmed, waitlisted, both]


# count_cancellation_emails()


def test_count_cancellation_emails_counts_the_emails_cancelling_sends(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_user: MakeUser,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    event: Event,
) -> None:
    other = make_event(status=PUBLISHED)
    held, both, at_each = make_user(), make_user(), make_user()
    make_reservation(event=event, user=held)
    # One email for both.
    make_reservation(event=event, user=both, status=CONFIRMED)
    make_waitlist_entry(event=event, user=both)
    # One for each event.
    make_reservation(event=event, user=at_each)
    make_waitlist_entry(event=other, user=at_each)
    # None: inactive reservations, and other events' attendees.
    make_reservation(event=event, status=Reservation.Status.CANCELLED)
    make_reservation(event=other, status=Reservation.Status.EXPIRED)
    make_reservation()
    make_waitlist_entry()

    count = count_cancellation_emails([event, other])

    with django_capture_on_commit_callbacks(execute=True):
        cancel_event(event)
        cancel_event(other)
    assert count == len(mailoutbox) == 4


def test_count_cancellation_emails_for_no_events_is_zero() -> None:
    assert count_cancellation_emails([]) == 0


# cancel_event()


def test_cancel_event_cancels_the_event(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    event: Event,
) -> None:
    before = event.updated_at

    with django_capture_on_commit_callbacks(execute=True):
        assert cancel_event(event) is True

    stored = Event.objects.get(pk=event.pk)
    assert stored.status == CANCELLED
    assert stored.updated_at > before
    assert (event.status, event.updated_at) == (stored.status, stored.updated_at)


def test_cancel_event_cancels_held_and_confirmed_reservations(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    held = make_reservation(event=event)
    confirmed = make_reservation(event=event, status=CONFIRMED)
    expired = make_reservation(event=event, status=Reservation.Status.EXPIRED)
    elsewhere = make_reservation()

    with django_capture_on_commit_callbacks(execute=True):
        cancel_event(event)

    assert stored_status(held) == Reservation.Status.CANCELLED
    assert stored_status(confirmed) == Reservation.Status.CANCELLED
    assert stored_status(expired) == Reservation.Status.EXPIRED
    assert stored_status(elsewhere) == HELD


def test_cancel_event_empties_the_waitlist(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    make_waitlist_entry: MakeWaitlistEntry,
    event: Event,
) -> None:
    make_waitlist_entry(event=event)
    make_waitlist_entry(event=event)
    elsewhere = make_waitlist_entry()

    with django_capture_on_commit_callbacks(execute=True):
        cancel_event(event)

    assert list(WaitlistEntry.objects.all()) == [elsewhere]


def test_cancel_event_emails_each_affected_attendee_once(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_user: MakeUser,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    event: Event,
) -> None:
    held, confirmed, waitlisted, both = make_user(), make_user(), make_user(), make_user()
    make_reservation(event=event, user=held)
    make_reservation(event=event, user=confirmed, status=CONFIRMED)
    make_waitlist_entry(event=event, user=waitlisted)
    make_reservation(event=event, user=both, status=CONFIRMED)
    make_waitlist_entry(event=event, user=both)
    # Nobody else gets one: not the organizer, inactive reservations or other events' attendees.
    make_reservation(event=event, status=Reservation.Status.CANCELLED)
    make_reservation(event=event, status=Reservation.Status.EXPIRED)
    make_reservation()
    make_waitlist_entry()

    with django_capture_on_commit_callbacks(execute=True):
        cancel_event(event)

    # One message per person, so attendees never see each other's addresses.
    assert recipients(mailoutbox) == sorted([user.email] for user in (held, confirmed, waitlisted, both))


def test_cancellation_email(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_user: MakeUser,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    make_reservation(event=event, user=make_user(username='casey'))

    with django_capture_on_commit_callbacks(execute=True):
        cancel_event(event)

    [message] = mailoutbox
    assert message.subject == 'Cancelled: Jazz Night'
    assert message.to == ['casey@example.com']
    assert message.from_email == settings.DEFAULT_FROM_EMAIL
    starts_at = dateformat.format(timezone.localtime(event.starts_at), 'D j M Y, H:i')
    assert message.body == (
        'Hi casey,\n'
        '\n'
        f'Jazz Night, on {starts_at} at The Blue Room, has been cancelled by its organizer.\n'
        '\n'
        "Any reservation or waitlist spot you had for it is cancelled too, so there's nothing you need to do.\n"
        '\n'
        'The Seatly team\n'
    )


def test_cancellation_email_is_plain_text(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    event = make_event(title='Rock & Roll <Live>', venue="Jo's Bar", status=PUBLISHED)
    make_reservation(event=event)

    with django_capture_on_commit_callbacks(execute=True):
        cancel_event(event)

    [message] = mailoutbox
    assert message.subject == 'Cancelled: Rock & Roll <Live>'
    assert 'Rock & Roll <Live>, on ' in message.body
    assert " at Jo's Bar, " in message.body


def test_cancellation_email_subject_has_no_line_breaks(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    # Django rejects a header with a line break in it, and nothing stops a title from having one.
    event = make_event(title='Jazz\r\nNight', status=PUBLISHED)
    make_reservation(event=event)

    with django_capture_on_commit_callbacks(execute=True):
        cancel_event(event)

    [message] = mailoutbox
    assert message.subject == 'Cancelled: Jazz Night'


def test_cancel_event_emails_only_once_the_transaction_commits(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    make_reservation(event=event)

    with django_capture_on_commit_callbacks() as callbacks:
        cancel_event(event)
        assert mailoutbox == []

    assert len(callbacks) == 1
    assert mailoutbox == []


def test_cancel_rolled_back_by_the_caller_changes_nothing_and_emails_nobody(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    event: Event,
) -> None:
    reservation = make_reservation(event=event)
    make_waitlist_entry(event=event)

    with django_capture_on_commit_callbacks(execute=True), pytest.raises(RuntimeError), transaction.atomic():
        cancel_event(event)
        raise RuntimeError

    assert Event.objects.get(pk=event.pk).status == PUBLISHED
    assert stored_status(reservation) == HELD
    assert WaitlistEntry.objects.filter(event=event).exists()
    assert mailoutbox == []


def test_cancel_event_is_all_or_nothing(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    monkeypatch: pytest.MonkeyPatch,
    mailoutbox: list[EmailMessage],
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    event: Event,
) -> None:
    reservation = make_reservation(event=event)
    make_waitlist_entry(event=event)

    def fail(self: Event, **kwargs: Any) -> None:
        raise RuntimeError('database went away')

    # The event's status is the last thing it saves, after the reservations and the waitlist.
    monkeypatch.setattr(Event, 'save', fail)

    with django_capture_on_commit_callbacks(execute=True), pytest.raises(RuntimeError):
        cancel_event(event)

    assert Event.objects.get(pk=event.pk).status == PUBLISHED
    assert stored_status(reservation) == HELD
    assert WaitlistEntry.objects.filter(event=event).exists()
    assert mailoutbox == []


def test_cancel_event_without_attendees_queues_no_email(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    event: Event,
) -> None:
    with django_capture_on_commit_callbacks() as callbacks:
        assert cancel_event(event) is True

    assert callbacks == []


@pytest.mark.parametrize('status', [DRAFT, CANCELLED])
def test_cancel_event_leaves_drafts_and_cancelled_events_alone(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    status: str,
) -> None:
    # A draft can't be booked, but the admin can still add reservations to one.
    event = make_event(status=status)
    reservation = make_reservation(event=event)
    make_waitlist_entry(event=event)
    before = event.updated_at

    with django_capture_on_commit_callbacks() as callbacks:
        assert cancel_event(event) is False

    event.refresh_from_db()
    assert event.status == status
    assert event.updated_at == before
    assert stored_status(reservation) == HELD
    assert WaitlistEntry.objects.filter(event=event).exists()
    assert callbacks == []


def test_cancel_event_leaves_ended_events_alone(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    # Its confirmed reservations record who came.
    now = timezone.now()
    event = make_event(starts_at=now - timedelta(hours=3), ends_at=now - timedelta(hours=1), status=PUBLISHED)
    reservation = make_reservation(event=event, status=CONFIRMED)

    with django_capture_on_commit_callbacks() as callbacks:
        assert cancel_event(event) is False

    assert Event.objects.get(pk=event.pk).status == PUBLISHED
    assert stored_status(reservation) == CONFIRMED
    assert callbacks == []


@pytest.mark.parametrize(
    ('ends_in', 'cancellable'),
    [(timedelta(microseconds=1), True), (timedelta(0), False)],
    ids=['under-way', 'at-its-end'],
)
def test_event_can_be_cancelled_until_it_ends(
    monkeypatch: pytest.MonkeyPatch,
    make_event: MakeEvent,
    ends_in: timedelta,
    cancellable: bool,
) -> None:
    now = timezone.now()
    event = make_event(starts_at=now - timedelta(hours=1), ends_at=now + ends_in, status=PUBLISHED)
    monkeypatch.setattr(timezone, 'now', lambda: now)

    assert is_cancellable(event) is cancellable
    assert cancel_event(event) is cancellable


def test_cancel_event_goes_by_the_stored_row(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    # Cancelled since the instance was read, such as from another tab.
    make_reservation(event=event)
    Event.objects.filter(pk=event.pk).update(status=CANCELLED)

    with django_capture_on_commit_callbacks() as callbacks:
        assert cancel_event(event) is False

    assert event.status == CANCELLED
    assert callbacks == []


def test_cancel_event_locks_the_event_before_reading_anything_else(
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    event: Event,
) -> None:
    # Without the lock, two cancels at once could both read the event as published, and email everyone twice.
    make_reservation(event=event)
    make_waitlist_entry(event=event)

    with CaptureQueriesContext(connection) as queries:
        cancel_event(event)

    first_read = next(query['sql'] for query in queries if query['sql'].startswith('SELECT'))
    assert first_read.startswith('SELECT "events_event"."id",')
    assert first_read.endswith(' FOR UPDATE')


@pytest.fixture
def mail_log(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the default mailer's opens, closes and sends, and act as an SMTP connection would.

    Each send needs an open connection, and a message to an address ending in @broken.example breaks it.
    """
    log: list[str] = []
    is_open = False

    def open_(self: locmem.EmailBackend) -> bool:
        nonlocal is_open
        if is_open:
            return False
        is_open = True
        log.append('open')
        return True

    def close(self: locmem.EmailBackend) -> None:
        nonlocal is_open
        if is_open:
            log.append('close')
        is_open = False

    def send_messages(self: locmem.EmailBackend, messages: Sequence[EmailMessage]) -> int:
        assert is_open
        for message in messages:
            [address] = message.to
            if address.endswith('@broken.example'):
                raise SMTPServerDisconnected('Connection unexpectedly closed')
            log.append(f'send {address}')
        return len(messages)

    monkeypatch.setattr(locmem.EmailBackend, 'open', open_)
    monkeypatch.setattr(locmem.EmailBackend, 'close', close)
    monkeypatch.setattr(locmem.EmailBackend, 'send_messages', send_messages)
    return log


def test_failed_email_is_logged_and_the_rest_still_go_out(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    caplog: pytest.LogCaptureFixture,
    mail_log: list[str],
    make_user: MakeUser,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    # Emailed in pk order, so the last one comes after the failure.
    first, broken, last = make_user(), make_user(email='sam@broken.example'), make_user()
    for user in (first, broken, last):
        make_reservation(event=event, user=user)

    with django_capture_on_commit_callbacks(execute=True):
        assert cancel_event(event) is True

    assert [entry for entry in mail_log if entry.startswith('send')] == [f'send {first.email}', f'send {last.email}']
    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    # Not a django logger, which drops errors with DEBUG off and no LOGGING setting.
    assert record.name == 'events.services'
    # The pk says whom to email again.
    assert record.getMessage() == f'Could not email user {broken.pk} that event {event.pk} is cancelled.'
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], SMTPServerDisconnected)


def test_emails_share_a_connection_that_is_reopened_after_a_failure(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mail_log: list[str],
    make_user: MakeUser,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    first, second, broken, last = make_user(), make_user(), make_user(email='sam@broken.example'), make_user()
    for user in (first, second, broken, last):
        make_reservation(event=event, user=user)

    with django_capture_on_commit_callbacks(execute=True):
        cancel_event(event)

    assert mail_log == [
        'open',
        f'send {first.email}',
        f'send {second.email}',
        'close',
        'open',
        f'send {last.email}',
        'close',
    ]


def test_error_in_the_email_callback_is_logged_without_listing_attendees(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    make_user: MakeUser,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    make_reservation(event=event, user=make_user(username='casey'))

    def fail(event: Event, attendees: list[User]) -> None:
        raise RuntimeError('no mailer configured')

    monkeypatch.setattr(services, 'send_cancelled_emails', fail)

    # The cancel has committed by then, so it still counts.
    with django_capture_on_commit_callbacks(execute=True):
        assert cancel_event(event) is True

    assert Event.objects.get(pk=event.pk).status == CANCELLED
    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record.getMessage() == (
        'Error calling cancel_event.<locals>.send_emails in on_commit() (no mailer configured).'
    )
    assert 'casey' not in caplog.text
