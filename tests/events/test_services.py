import logging
import pickle
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from smtplib import SMTPServerDisconnected
from typing import Any

import pytest
from django.core.mail import EmailMessage
from django.core.mail.backends import locmem
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import dateformat, timezone
from pytest_django import DjangoCaptureOnCommitCallbacks, Settings

from accounts.models import User
from events import services
from events.models import Event, Reservation, WaitlistEntry
from events.services import (
    AlreadyReserved,
    EventFull,
    EventNotOpen,
    EventStarted,
    HoldExpired,
    InvalidTransition,
    ReservationError,
    affected_attendees,
    cancel,
    cancel_event,
    confirm,
    count_cancellation_emails,
    is_cancellable,
    is_reservation_cancellable,
    publish_event,
    reserve,
)
from tests.factories import MakeEvent, MakeReservation, MakeUser, MakeWaitlistEntry

pytestmark = pytest.mark.django_db

DRAFT = Event.Status.DRAFT
PUBLISHED = Event.Status.PUBLISHED
CANCELLED = Event.Status.CANCELLED

HELD = Reservation.Status.HELD
CONFIRMED = Reservation.Status.CONFIRMED
EXPIRED = Reservation.Status.EXPIRED
RESERVATION_CANCELLED = Reservation.Status.CANCELLED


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
    settings: Settings,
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
    frozen_now: datetime,
    make_event: MakeEvent,
    ends_in: timedelta,
    cancellable: bool,
) -> None:
    event = make_event(starts_at=frozen_now - timedelta(hours=1), ends_at=frozen_now + ends_in, status=PUBLISHED)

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


# Reservations


@pytest.fixture
def promotions(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Event, int]]:
    """Record each promote_waitlist() call: the event, and the seats it had left at that moment."""
    calls: list[tuple[Event, int]] = []

    def record(event: Event) -> None:
        calls.append((event, Event.objects.with_seats_left().get(pk=event.pk).seats_left))

    monkeypatch.setattr(services, 'promote_waitlist', record)
    return calls


def lock_reads(queries: CaptureQueriesContext) -> list[str]:
    """The SELECTs run, in order, cut to the table read and whether it locks: 'events_event FOR UPDATE', ..."""
    reads = []
    for query in queries:
        sql = query['sql']
        if sql.startswith('SELECT'):
            table = sql.split(' FROM "', 1)[1].split('"', 1)[0]
            reads.append(f'{table} FOR UPDATE' if sql.endswith(' FOR UPDATE') else table)
    return reads


# reserve()


def test_reserve_holds_a_seat_for_seat_hold_minutes(
    settings: Settings,
    frozen_now: datetime,
    make_user: MakeUser,
    event: Event,
) -> None:
    settings.SEAT_HOLD_MINUTES = 7
    user = make_user()

    reservation = reserve(user, event)

    stored = Reservation.objects.get()
    assert stored == reservation
    assert (stored.event, stored.user, stored.status) == (event, user, HELD)
    assert stored.expires_at == frozen_now + timedelta(minutes=7)
    assert stored.confirmed_at is None


def test_reserve_holds_a_seat_only_until_the_event_starts_if_that_is_sooner(
    settings: Settings,
    frozen_now: datetime,
    make_user: MakeUser,
    make_event: MakeEvent,
) -> None:
    # It can't be confirmed from then on, so a longer hold would count down past the point it could be used.
    settings.SEAT_HOLD_MINUTES = 10
    event = make_event(starts_at=frozen_now + timedelta(minutes=3), status=PUBLISHED)

    reservation = reserve(make_user(), event)

    assert reservation.expires_at == event.starts_at
    assert Reservation.objects.get().expires_at == event.starts_at


def test_reserving_the_last_seat_succeeds_once_and_fails_for_the_next_user(
    make_user: MakeUser,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    event = make_event(capacity=2, status=PUBLISHED)
    make_reservation(event=event, status=CONFIRMED)
    last, next_user = make_user(), make_user()

    assert reserve(last, event).status == HELD
    with pytest.raises(EventFull):
        reserve(next_user, event)

    assert Reservation.objects.active().filter(event=event).count() == 2
    assert not Reservation.objects.filter(user=next_user).exists()


@pytest.mark.parametrize('status', [RESERVATION_CANCELLED, EXPIRED])
def test_inactive_reservation_takes_no_seat_and_does_not_block_its_user(
    make_user: MakeUser,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    status: str,
) -> None:
    event = make_event(capacity=1, status=PUBLISHED)
    user = make_user()
    make_reservation(event=event, user=user, status=status)

    assert reserve(user, event).status == HELD


def test_hold_past_its_expires_at_still_takes_its_seat(
    make_user: MakeUser,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    # Until it's marked expired, as the event page's seat count has it.
    event = make_event(capacity=1, status=PUBLISHED)
    make_reservation(event=event, expires_at=timezone.now() - timedelta(minutes=1))

    with pytest.raises(EventFull):
        reserve(make_user(), event)


@pytest.mark.parametrize('status', [HELD, CONFIRMED])
def test_reserving_twice_raises_already_reserved(
    make_user: MakeUser,
    make_reservation: MakeReservation,
    event: Event,
    status: str,
) -> None:
    user = make_user()
    existing = make_reservation(event=event, user=user, status=status)

    with pytest.raises(AlreadyReserved) as exc_info:
        reserve(user, event)

    # From the partial unique constraint.
    assert isinstance(exc_info.value.__cause__, IntegrityError)
    assert list(Reservation.objects.filter(user=user)) == [existing]
    assert stored_status(existing) == status


def test_reserving_twice_raises_already_reserved_on_a_full_event(
    make_user: MakeUser,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    # Their own seat is what fills it, so EventFull would offer them the waitlist.
    event = make_event(capacity=1, status=PUBLISHED)
    user = make_user()
    make_reservation(event=event, user=user)

    with pytest.raises(AlreadyReserved):
        reserve(user, event)


def test_reserving_takes_the_user_off_the_events_waitlist(
    make_user: MakeUser,
    make_waitlist_entry: MakeWaitlistEntry,
    event: Event,
) -> None:
    # The event page offers a waitlisted user a free seat, so a newcomer can't take it from under them.
    user = make_user()
    make_waitlist_entry(event=event, user=user)
    behind = make_waitlist_entry(event=event)
    elsewhere = make_waitlist_entry(user=user)

    reserve(user, event)

    assert set(WaitlistEntry.objects.all()) == {behind, elsewhere}


def test_reserving_a_full_event_keeps_the_users_waitlist_spot(
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
) -> None:
    event = make_event(capacity=1, status=PUBLISHED)
    make_reservation(event=event)
    entry = make_waitlist_entry(event=event)

    with pytest.raises(EventFull):
        reserve(entry.user, event)

    assert list(WaitlistEntry.objects.all()) == [entry]


@pytest.mark.parametrize(
    ('status', 'starts_in'),
    [
        (DRAFT, timedelta(days=1)),
        (CANCELLED, timedelta(days=1)),
        (PUBLISHED, timedelta(0)),
        (PUBLISHED, -timedelta(hours=1)),
        (PUBLISHED, -timedelta(hours=3)),
    ],
    ids=['draft', 'cancelled', 'starting-now', 'under-way', 'ended'],
)
def test_reserve_rejects_events_that_are_not_published_and_upcoming(
    frozen_now: datetime,
    make_user: MakeUser,
    make_event: MakeEvent,
    status: str,
    starts_in: timedelta,
) -> None:
    # make_event() ends it two hours after it starts.
    event = make_event(status=status, starts_at=frozen_now + starts_in)

    with pytest.raises(EventNotOpen):
        reserve(make_user(), event)

    assert not Reservation.objects.exists()


@pytest.mark.parametrize(
    ('change', 'error'),
    [({'status': CANCELLED}, EventNotOpen), ({'capacity': 1}, EventFull)],
    ids=['cancelled', 'capacity-lowered'],
)
def test_reserve_goes_by_the_stored_event(
    make_user: MakeUser,
    make_reservation: MakeReservation,
    event: Event,
    change: dict[str, Any],
    error: type[Exception],
) -> None:
    # Changed since the instance was read, such as by its organizer.
    make_reservation(event=event)
    Event.objects.filter(pk=event.pk).update(**change)

    with pytest.raises(error):
        reserve(make_user(), event)


def test_reserve_locks_the_event_before_counting_its_seats(make_user: MakeUser, event: Event) -> None:
    # Without the lock, two people could both count the last seat as free.
    user = make_user()

    with CaptureQueriesContext(connection) as queries:
        reserve(user, event)

    assert lock_reads(queries) == ['events_event FOR UPDATE', 'events_reservation']


# confirm()


def test_confirm_confirms_a_hold_before_its_expires_at(
    frozen_now: datetime,
    make_reservation: MakeReservation,
    promotions: list[tuple[Event, int]],
) -> None:
    reservation = make_reservation(expires_at=frozen_now + timedelta(microseconds=1))

    confirm(reservation)

    # The instance passed in is up to date.
    assert (reservation.status, reservation.confirmed_at) == (CONFIRMED, frozen_now)
    stored = Reservation.objects.get(pk=reservation.pk)
    assert (stored.status, stored.confirmed_at) == (CONFIRMED, frozen_now)
    # It frees no seat.
    assert promotions == []


@pytest.mark.parametrize('expired_for', [timedelta(0), timedelta(minutes=1)], ids=['at-expires-at', 'after'])
def test_confirming_after_expires_at_raises_hold_expired_and_leaves_the_hold_expired(
    frozen_now: datetime,
    make_reservation: MakeReservation,
    expired_for: timedelta,
) -> None:
    reservation = make_reservation(expires_at=frozen_now - expired_for)

    with pytest.raises(HoldExpired):
        confirm(reservation)

    assert reservation.status == EXPIRED
    # Raised inside the atomic block, the exception would have rolled the expiry back. Under pytest-django that block is
    # a savepoint, so this shows the raise comes after it, not that it commits.
    stored = Reservation.objects.get(pk=reservation.pk)
    assert (stored.status, stored.confirmed_at) == (EXPIRED, None)


def test_expiring_a_hold_on_confirm_gives_its_seat_to_the_waitlist(
    frozen_now: datetime,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    promotions: list[tuple[Event, int]],
) -> None:
    event = make_event(capacity=1, status=PUBLISHED)
    reservation = make_reservation(event=event, expires_at=frozen_now)

    with pytest.raises(HoldExpired):
        confirm(reservation)

    # Once, with the seat already freed.
    assert promotions == [(event, 1)]


def test_confirming_a_hold_already_marked_expired_raises_hold_expired(
    make_reservation: MakeReservation,
    promotions: list[tuple[Event, int]],
) -> None:
    # Marked by the expiry job, which gave its seat to the waitlist then.
    reservation = make_reservation(status=EXPIRED)

    with pytest.raises(HoldExpired):
        confirm(reservation)

    assert stored_status(reservation) == EXPIRED
    assert promotions == []


@pytest.mark.parametrize('status', [CONFIRMED, RESERVATION_CANCELLED])
def test_confirm_rejects_confirmed_and_cancelled_reservations(
    make_reservation: MakeReservation,
    promotions: list[tuple[Event, int]],
    status: str,
) -> None:
    reservation = make_reservation(status=status)
    confirmed_at = reservation.confirmed_at

    with pytest.raises(InvalidTransition) as exc_info:
        confirm(reservation)

    assert str(exc_info.value) == f'Reservation {reservation.pk} cannot go from {status} to confirmed.'
    stored = Reservation.objects.get(pk=reservation.pk)
    assert (stored.status, stored.confirmed_at) == (status, confirmed_at)
    assert promotions == []


def test_confirm_goes_by_the_stored_reservation(make_reservation: MakeReservation) -> None:
    # Cancelled since the instance was read, such as from another tab.
    reservation = make_reservation()
    Reservation.objects.filter(pk=reservation.pk).update(status=RESERVATION_CANCELLED)

    with pytest.raises(InvalidTransition):
        confirm(reservation)

    assert reservation.status == RESERVATION_CANCELLED


def test_confirm_refuses_to_run_inside_a_transaction(frozen_now: datetime, make_reservation: MakeReservation) -> None:
    # The caller's transaction would roll the expiry back as HoldExpired passed through it.
    reservation = make_reservation(expires_at=frozen_now)

    with pytest.raises(RuntimeError, match='durable'), transaction.atomic():
        confirm(reservation)

    assert stored_status(reservation) == HELD


# The confirmation email


def test_confirm_emails_the_user_only_once_it_commits(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    reservation = make_reservation(event=event)

    with django_capture_on_commit_callbacks() as callbacks:
        confirm(reservation)
        assert mailoutbox == []

    assert len(callbacks) == 1
    assert mailoutbox == []


def test_confirmation_email(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    settings: Settings,
    make_user: MakeUser,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    reservation = make_reservation(event=event, user=make_user(username='casey'))

    with django_capture_on_commit_callbacks(execute=True):
        confirm(reservation)

    [message] = mailoutbox
    assert message.subject == 'Seat confirmed: Jazz Night'
    assert message.to == ['casey@example.com']
    assert message.from_email == settings.DEFAULT_FROM_EMAIL
    starts_at = dateformat.format(timezone.localtime(event.starts_at), 'D j M Y, H:i')
    assert message.body == (
        'Hi casey,\n'
        '\n'
        f'Your seat at Jazz Night, on {starts_at} at The Blue Room, is confirmed.\n'
        '\n'
        "If you can't make it after all, please cancel your reservation on the event's page, so someone else can have "
        'the seat.\n'
        '\n'
        'The Seatly team\n'
    )


def test_confirmation_email_is_plain_text(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    event = make_event(title='Rock & Roll <Live>', venue="Jo's Bar", status=PUBLISHED)
    reservation = make_reservation(event=event)

    with django_capture_on_commit_callbacks(execute=True):
        confirm(reservation)

    [message] = mailoutbox
    assert message.subject == 'Seat confirmed: Rock & Roll <Live>'
    assert 'Your seat at Rock & Roll <Live>, on ' in message.body
    assert " at Jo's Bar, " in message.body


def test_confirmation_email_subject_has_no_line_breaks(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    # Django rejects a header with a line break in it, and nothing stops a title from having one.
    event = make_event(title='Jazz\r\nNight', status=PUBLISHED)
    reservation = make_reservation(event=event)

    with django_capture_on_commit_callbacks(execute=True):
        confirm(reservation)

    [message] = mailoutbox
    assert message.subject == 'Seat confirmed: Jazz Night'


@pytest.mark.parametrize('status', [HELD, EXPIRED, CONFIRMED, RESERVATION_CANCELLED])
def test_confirm_that_fails_queues_no_email(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    make_reservation: MakeReservation,
    status: str,
) -> None:
    # The hold is past its expires_at, so confirm() marks it expired instead.
    expires_at = timezone.now() - timedelta(minutes=1) if status == HELD else None
    reservation = make_reservation(status=status, expires_at=expires_at)

    with django_capture_on_commit_callbacks() as callbacks, pytest.raises((HoldExpired, InvalidTransition)):
        confirm(reservation)

    assert callbacks == []


def test_failed_confirmation_email_is_logged_and_the_seat_stays_confirmed(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    make_user: MakeUser,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    def disconnect(self: locmem.EmailBackend, messages: Sequence[EmailMessage]) -> int:
        raise SMTPServerDisconnected('Connection unexpectedly closed')

    monkeypatch.setattr(locmem.EmailBackend, 'send_messages', disconnect)
    user = make_user()
    reservation = make_reservation(event=event, user=user)

    with django_capture_on_commit_callbacks(execute=True):
        confirm(reservation)

    assert stored_status(reservation) == CONFIRMED
    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    # Not a django logger, which drops errors with DEBUG off and no LOGGING setting.
    assert record.name == 'events.services'
    # The pks say whom to email again, and about what.
    assert record.getMessage() == f'Could not email user {user.pk} that their seat at event {event.pk} is confirmed.'
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], SMTPServerDisconnected)


def test_error_in_the_confirmation_email_callback_is_logged_without_naming_the_user(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    make_user: MakeUser,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    reservation = make_reservation(event=event, user=make_user(username='casey'))

    def fail(event: Event, user: User) -> None:
        raise RuntimeError('no mailer configured')

    monkeypatch.setattr(services, 'send_confirmed_email', fail)

    # The confirmation has committed by then, so it still counts.
    with django_capture_on_commit_callbacks(execute=True):
        confirm(reservation)

    assert stored_status(reservation) == CONFIRMED
    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record.getMessage() == 'Error calling confirm.<locals>.send_email in on_commit() (no mailer configured).'
    assert 'casey' not in caplog.text


# cancel()


@pytest.mark.parametrize('status', [HELD, CONFIRMED])
def test_cancel_cancels_held_and_confirmed_reservations(make_reservation: MakeReservation, status: str) -> None:
    reservation = make_reservation(status=status)
    confirmed_at = reservation.confirmed_at

    cancel(reservation)

    assert reservation.status == RESERVATION_CANCELLED
    stored = Reservation.objects.get(pk=reservation.pk)
    assert stored.status == RESERVATION_CANCELLED
    # Kept, as a record of when it was confirmed.
    assert stored.confirmed_at == confirmed_at


@pytest.mark.parametrize('status', [HELD, CONFIRMED])
def test_cancel_gives_the_seat_to_the_waitlist(
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    promotions: list[tuple[Event, int]],
    status: str,
) -> None:
    event = make_event(capacity=1, status=PUBLISHED)
    reservation = make_reservation(event=event, status=status)

    cancel(reservation)

    # Once, with the seat already freed.
    assert promotions == [(event, 1)]


def test_cancel_rejects_cancelled_reservations(
    make_reservation: MakeReservation,
    promotions: list[tuple[Event, int]],
) -> None:
    reservation = make_reservation(status=RESERVATION_CANCELLED)

    with pytest.raises(InvalidTransition) as exc_info:
        cancel(reservation)

    assert str(exc_info.value) == f'Reservation {reservation.pk} cannot go from cancelled to cancelled.'
    assert stored_status(reservation) == RESERVATION_CANCELLED
    assert promotions == []


@pytest.mark.parametrize('expired_for', [timedelta(0), timedelta(minutes=1)], ids=['at-expires-at', 'after'])
def test_cancelling_after_expires_at_raises_hold_expired_and_leaves_the_hold_expired(
    frozen_now: datetime,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    promotions: list[tuple[Event, int]],
    expired_for: timedelta,
) -> None:
    # The expiry job hasn't marked it yet. Cancelled, it would read as the user's choice rather than a lapsed hold.
    event = make_event(capacity=1, status=PUBLISHED)
    reservation = make_reservation(event=event, expires_at=frozen_now - expired_for)

    with pytest.raises(HoldExpired):
        cancel(reservation)

    assert reservation.status == EXPIRED
    # As for confirm(): under pytest-django this shows the raise comes after the atomic block, not that it commits.
    assert stored_status(reservation) == EXPIRED
    # Once, with the seat already freed.
    assert promotions == [(event, 1)]


def test_cancelling_a_hold_already_marked_expired_raises_hold_expired(
    make_reservation: MakeReservation,
    promotions: list[tuple[Event, int]],
) -> None:
    # Marked by the expiry job, which gave its seat to the waitlist then.
    reservation = make_reservation(status=EXPIRED)

    with pytest.raises(HoldExpired):
        cancel(reservation)

    assert stored_status(reservation) == EXPIRED
    assert promotions == []


def test_cancel_refuses_to_run_inside_a_transaction(frozen_now: datetime, make_reservation: MakeReservation) -> None:
    # The caller's transaction would roll the expiry back as HoldExpired passed through it.
    reservation = make_reservation(expires_at=frozen_now)

    with pytest.raises(RuntimeError, match='durable'), transaction.atomic():
        cancel(reservation)

    assert stored_status(reservation) == HELD


def test_invalid_transition_survives_pickling(make_reservation: MakeReservation) -> None:
    # As it must to reach a Celery result backend from a task that raised it.
    reservation = make_reservation(status=RESERVATION_CANCELLED)

    with pytest.raises(InvalidTransition) as exc_info:
        cancel(reservation)

    unpickled = pickle.loads(pickle.dumps(exc_info.value))
    assert type(unpickled) is InvalidTransition
    assert str(unpickled) == str(exc_info.value)


def test_cancel_goes_by_the_stored_reservation(
    make_reservation: MakeReservation,
    promotions: list[tuple[Event, int]],
) -> None:
    # Marked expired since the instance was read, by the expiry job.
    reservation = make_reservation()
    Reservation.objects.filter(pk=reservation.pk).update(status=EXPIRED)

    with pytest.raises(HoldExpired):
        cancel(reservation)

    assert reservation.status == EXPIRED
    assert promotions == []


@pytest.mark.parametrize('change', [confirm, cancel])
def test_confirm_and_cancel_lock_the_event_then_the_reservation(
    make_reservation: MakeReservation,
    change: Callable[[Reservation], None],
) -> None:
    # The event first, as cancel_event() does, so the two can't deadlock. The reservation too, so a change made to it
    # since it was read, such as by the expiry job, is seen rather than overwritten.
    reservation = make_reservation()

    with CaptureQueriesContext(connection) as queries:
        change(reservation)

    assert lock_reads(queries)[:2] == ['events_event FOR UPDATE', 'events_reservation FOR UPDATE']


@pytest.mark.parametrize('change', [confirm, cancel])
@pytest.mark.parametrize(
    ('status', 'starts_in', 'ends_in'),
    [
        (HELD, timedelta(0), timedelta(hours=2)),
        (HELD, -timedelta(hours=1), timedelta(hours=1)),
        (CONFIRMED, -timedelta(hours=1), timedelta(hours=1)),
        (CONFIRMED, -timedelta(hours=3), -timedelta(hours=1)),
    ],
    ids=['held-starts-now', 'held-under-way', 'confirmed-under-way', 'confirmed-ended'],
)
def test_confirm_and_cancel_refuse_once_the_event_has_started(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    frozen_now: datetime,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    promotions: list[tuple[Event, int]],
    change: Callable[[Reservation], None],
    status: str,
    starts_in: timedelta,
    ends_in: timedelta,
) -> None:
    # The event's page offers no actions then, and a confirmed reservation records who came.
    event = make_event(starts_at=frozen_now + starts_in, ends_at=frozen_now + ends_in, status=PUBLISHED)
    reservation = make_reservation(event=event, status=status)
    confirmed_at = reservation.confirmed_at

    with django_capture_on_commit_callbacks() as callbacks, pytest.raises(EventStarted) as exc_info:
        change(reservation)

    assert str(exc_info.value) == f'Event {event.pk} has started, so reservation {reservation.pk} can no longer change.'
    stored = Reservation.objects.get(pk=reservation.pk)
    assert (stored.status, stored.confirmed_at) == (status, confirmed_at)
    assert promotions == []
    assert callbacks == []


@pytest.mark.parametrize('change', [confirm, cancel])
def test_hold_past_its_expires_at_is_left_to_the_expiry_job_once_the_event_has_started(
    frozen_now: datetime,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    promotions: list[tuple[Event, int]],
    change: Callable[[Reservation], None],
) -> None:
    event = make_event(starts_at=frozen_now - timedelta(minutes=5), status=PUBLISHED)
    reservation = make_reservation(event=event, expires_at=frozen_now - timedelta(minutes=1))

    with pytest.raises(EventStarted):
        change(reservation)

    assert stored_status(reservation) == HELD
    assert promotions == []


@pytest.mark.parametrize(
    ('status', 'expires_in', 'starts_in', 'cancellable'),
    [
        (HELD, timedelta(microseconds=1), timedelta(days=1), True),
        (CONFIRMED, None, timedelta(days=1), True),
        (HELD, timedelta(0), timedelta(days=1), False),
        (EXPIRED, None, timedelta(days=1), False),
        (RESERVATION_CANCELLED, None, timedelta(days=1), False),
        (CONFIRMED, None, timedelta(0), False),
        (HELD, timedelta(minutes=10), -timedelta(minutes=1), False),
    ],
    ids=['held', 'confirmed', 'hold-at-expires-at', 'expired', 'cancelled', 'event-starts-now', 'event-under-way'],
)
def test_is_reservation_cancellable_says_whether_cancel_would_cancel(
    frozen_now: datetime,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    status: str,
    expires_in: timedelta | None,
    starts_in: timedelta,
    cancellable: bool,
) -> None:
    event = make_event(starts_at=frozen_now + starts_in, status=PUBLISHED)
    expires_at = frozen_now + expires_in if expires_in is not None else None
    reservation = make_reservation(event=event, status=status, expires_at=expires_at)

    assert is_reservation_cancellable(reservation) is cancellable

    # It agrees with cancel() itself.
    if cancellable:
        cancel(reservation)
        assert reservation.status == RESERVATION_CANCELLED
    else:
        with pytest.raises(ReservationError):
            cancel(reservation)
