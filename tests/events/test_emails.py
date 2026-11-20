import ast
import importlib
import inspect
import sys
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from smtplib import SMTPRecipientsRefused, SMTPSenderRefused, SMTPServerDisconnected

import pytest
from celery import Task
from celery.exceptions import Retry
from django.core.mail import EmailMessage
from django.core.mail.backends import locmem
from django.utils import dateformat, timezone
from pytest_django import Settings

import events
from config import celery_app
from events import emails
from events.emails import (
    send_event_cancelled_email,
    send_reservation_confirmed_email,
    send_waitlist_promoted_email,
)
from events.models import Event, Reservation
from tests.factories import MakeEvent, MakeReservation, MakeUser

pytestmark = pytest.mark.django_db

HELD = Reservation.Status.HELD
CONFIRMED = Reservation.Status.CONFIRMED
EXPIRED = Reservation.Status.EXPIRED
RESERVATION_CANCELLED = Reservation.Status.CANCELLED

TASKS: list[Task[..., None]] = [
    send_event_cancelled_email,
    send_reservation_confirmed_email,
    send_waitlist_promoted_email,
]


@pytest.fixture
def event(make_event: MakeEvent) -> Event:
    starts_at = timezone.now().replace(second=0, microsecond=0) + timedelta(days=2)
    return make_event(title='Jazz Night', venue='The Blue Room', starts_at=starts_at, status=Event.Status.PUBLISHED)


@pytest.fixture
def cancelled_event(make_event: MakeEvent) -> Event:
    return make_event(title='Jazz Night', venue='The Blue Room', status=Event.Status.CANCELLED)


def local(moment: datetime) -> str:
    return dateformat.format(timezone.localtime(moment), 'D j M Y, H:i T')


# Registration


@pytest.fixture
def forget_email_tasks(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Forget the emails and tasks modules, the email tasks and the expiry task, so that only events/tasks.py can bring
    them back.

    Puts all of them back after the test. The original tasks module is put back, not forgotten: imported again by a
    later test's autodiscovery, it would define a second expiry task, and Celery would warn.
    """
    monkeypatch.setattr(events, 'emails', emails)
    monkeypatch.delitem(sys.modules, 'events.emails')
    for registered in TASKS:
        monkeypatch.delitem(celery_app.tasks, registered.name)
    importlib.import_module('events.tasks')
    monkeypatch.delitem(sys.modules, 'events.tasks')
    monkeypatch.delitem(celery_app.tasks, 'events.tasks.expire_holds')
    yield


@pytest.mark.usefixtures('forget_email_tasks')
@pytest.mark.parametrize('task', TASKS, ids=lambda task: task.name)
def test_the_worker_registers_the_email_tasks(task: Task[..., None]) -> None:
    # As the worker does when it starts: it imports the tasks module of every installed app.
    celery_app.loader.import_default_modules()

    assert 'events.tasks' in sys.modules
    assert task.name in celery_app.tasks


def test_email_tasks_are_defined_in_the_emails_module() -> None:
    assert [task.name for task in TASKS] == [
        'events.emails.send_event_cancelled_email',
        'events.emails.send_reservation_confirmed_email',
        'events.emails.send_waitlist_promoted_email',
    ]


# send_reservation_confirmed_email()


def test_confirmed_email_is_sent_to_the_user(
    mailoutbox: list[EmailMessage],
    settings: Settings,
    make_user: MakeUser,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    reservation = make_reservation(event=event, user=make_user(username='casey'), status=CONFIRMED)

    send_reservation_confirmed_email.delay(reservation.pk)

    [message] = mailoutbox
    assert message.subject == 'Seat confirmed: Jazz Night'
    assert message.to == ['casey@example.com']
    assert message.from_email == settings.DEFAULT_FROM_EMAIL
    assert message.body.startswith(
        f'Hi casey,\n\nYour seat at Jazz Night, on {local(event.starts_at)} at The Blue Room'
    )


def test_confirmed_email_reads_the_event_as_it_is_when_the_task_runs(
    mailoutbox: list[EmailMessage],
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    reservation = make_reservation(event=event, status=CONFIRMED)
    # The organizer renames the event after the task was queued.
    Event.objects.filter(pk=event.pk).update(title='Blues Night')

    send_reservation_confirmed_email.delay(reservation.pk)

    [message] = mailoutbox
    assert message.subject == 'Seat confirmed: Blues Night'


@pytest.mark.parametrize('status', [HELD, EXPIRED, RESERVATION_CANCELLED])
def test_confirmed_email_is_not_sent_for_a_reservation_that_is_no_longer_confirmed(
    mailoutbox: list[EmailMessage],
    make_reservation: MakeReservation,
    status: str,
) -> None:
    # Cancelled between queueing and running, say.
    reservation = make_reservation(status=status)

    send_reservation_confirmed_email.delay(reservation.pk)

    assert mailoutbox == []


def test_confirmed_email_for_a_reservation_that_has_gone_sends_nothing(mailoutbox: list[EmailMessage]) -> None:
    send_reservation_confirmed_email.delay(123456)

    assert mailoutbox == []


def test_confirmed_email_subject_has_no_line_breaks(
    mailoutbox: list[EmailMessage],
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    # Django rejects a header with a line break in it, and nothing stops a title from having one.
    reservation = make_reservation(event=make_event(title='Jazz\r\nNight'), status=CONFIRMED)

    send_reservation_confirmed_email.delay(reservation.pk)

    [message] = mailoutbox
    assert message.subject == 'Seat confirmed: Jazz Night'


def test_confirmed_email_is_plain_text(
    mailoutbox: list[EmailMessage],
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    event = make_event(title='Rock & Roll <Live>', venue="Jo's Bar")
    reservation = make_reservation(event=event, status=CONFIRMED)

    send_reservation_confirmed_email.delay(reservation.pk)

    [message] = mailoutbox
    assert message.subject == 'Seat confirmed: Rock & Roll <Live>'
    assert 'Your seat at Rock & Roll <Live>, on ' in message.body
    assert " at Jo's Bar, " in message.body


# send_waitlist_promoted_email()


def test_promoted_email_has_the_event_link_and_the_hold_expiry(
    mailoutbox: list[EmailMessage],
    settings: Settings,
    make_user: MakeUser,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    settings.SITE_URL = 'https://seatly.example.com'
    expires_at = timezone.now().replace(second=0, microsecond=0) + timedelta(minutes=10)
    reservation = make_reservation(event=event, user=make_user(username='casey'), expires_at=expires_at)

    send_waitlist_promoted_email.delay(reservation.pk)

    [message] = mailoutbox
    assert message.subject == 'A seat opened up: Jazz Night'
    assert message.to == ['casey@example.com']
    assert message.from_email == settings.DEFAULT_FROM_EMAIL
    assert message.body == (
        'Hi casey,\n'
        '\n'
        f"Good news: a seat has opened up at Jazz Night, on {local(event.starts_at)} at The Blue Room, and you're next "
        'on the waitlist.\n'
        '\n'
        f"We're holding it for you until {local(expires_at)}. To keep it, confirm it on the event's page before "
        'then:\n'
        '\n'
        f'https://seatly.example.com/events/{event.slug}/\n'
        '\n'
        "If you don't confirm in time, the seat goes to the next person on the waitlist.\n"
        '\n'
        'The Seatly team\n'
    )


def test_promoted_email_links_to_the_site_url_whether_or_not_it_ends_in_a_slash(
    mailoutbox: list[EmailMessage],
    settings: Settings,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    settings.SITE_URL = 'http://localhost:8000/'
    reservation = make_reservation(event=event)

    send_waitlist_promoted_email.delay(reservation.pk)

    [message] = mailoutbox
    assert f'\nhttp://localhost:8000/events/{event.slug}/\n' in message.body


def test_promoted_email_link_keeps_the_path_of_the_site_url(
    mailoutbox: list[EmailMessage],
    settings: Settings,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    # Seatly served under a path, such as behind a reverse proxy.
    settings.SITE_URL = 'https://example.com/seatly/'
    reservation = make_reservation(event=event)

    send_waitlist_promoted_email.delay(reservation.pk)

    [message] = mailoutbox
    assert f'\nhttps://example.com/seatly/events/{event.slug}/\n' in message.body


def test_promoted_email_is_plain_text(
    mailoutbox: list[EmailMessage],
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    event = make_event(title='Rock & Roll <Live>', venue="Jo's Bar")
    reservation = make_reservation(event=event)

    send_waitlist_promoted_email.delay(reservation.pk)

    [message] = mailoutbox
    assert message.subject == 'A seat opened up: Rock & Roll <Live>'
    assert 'a seat has opened up at Rock & Roll <Live>, on ' in message.body
    assert " at Jo's Bar, " in message.body


@pytest.mark.parametrize('status', [CONFIRMED, EXPIRED, RESERVATION_CANCELLED])
def test_promoted_email_is_not_sent_once_the_hold_is_no_longer_held(
    mailoutbox: list[EmailMessage],
    make_reservation: MakeReservation,
    status: str,
) -> None:
    # The hold expired or was cancelled before the task ran, so the link would lead nowhere useful.
    reservation = make_reservation(status=status)

    send_waitlist_promoted_email.delay(reservation.pk)

    assert mailoutbox == []


def test_promoted_email_is_not_sent_once_the_hold_is_past_its_expiry(
    mailoutbox: list[EmailMessage],
    make_reservation: MakeReservation,
) -> None:
    # Still held, as the expiry job hasn't marked it yet, but it can no longer be confirmed.
    reservation = make_reservation(expires_at=timezone.now() - timedelta(seconds=1))

    send_waitlist_promoted_email.delay(reservation.pk)

    assert mailoutbox == []


def test_promoted_email_for_a_reservation_that_has_gone_sends_nothing(mailoutbox: list[EmailMessage]) -> None:
    send_waitlist_promoted_email.delay(123456)

    assert mailoutbox == []


# send_event_cancelled_email()


def test_cancelled_email_is_sent_to_the_user(
    mailoutbox: list[EmailMessage],
    settings: Settings,
    make_user: MakeUser,
    cancelled_event: Event,
) -> None:
    user = make_user(username='casey')

    send_event_cancelled_email.delay(cancelled_event.pk, user.pk)

    [message] = mailoutbox
    assert message.subject == 'Cancelled: Jazz Night'
    assert message.to == ['casey@example.com']
    assert message.from_email == settings.DEFAULT_FROM_EMAIL
    assert message.body == (
        'Hi casey,\n'
        '\n'
        f'Jazz Night, on {local(cancelled_event.starts_at)} at The Blue Room, has been cancelled by its organizer.\n'
        '\n'
        "Any reservation or waitlist spot you had for it is cancelled too, so there's nothing you need to do.\n"
        '\n'
        'The Seatly team\n'
    )


def test_cancelled_email_subject_has_no_line_breaks(mailoutbox: list[EmailMessage], make_event: MakeEvent) -> None:
    event = make_event(title='Jazz\r\nNight', status=Event.Status.CANCELLED)
    user = event.organizer

    send_event_cancelled_email.delay(event.pk, user.pk)

    [message] = mailoutbox
    assert message.subject == 'Cancelled: Jazz Night'


def test_cancelled_email_is_plain_text(mailoutbox: list[EmailMessage], make_event: MakeEvent) -> None:
    event = make_event(title='Rock & Roll <Live>', venue="Jo's Bar", status=Event.Status.CANCELLED)

    send_event_cancelled_email.delay(event.pk, event.organizer.pk)

    [message] = mailoutbox
    assert message.subject == 'Cancelled: Rock & Roll <Live>'
    assert 'Rock & Roll <Live>, on ' in message.body
    assert " at Jo's Bar, " in message.body


@pytest.mark.parametrize('status', [Event.Status.DRAFT, Event.Status.PUBLISHED])
def test_cancelled_email_is_not_sent_for_an_event_that_is_not_cancelled(
    mailoutbox: list[EmailMessage],
    make_event: MakeEvent,
    status: str,
) -> None:
    event = make_event(status=status)

    send_event_cancelled_email.delay(event.pk, event.organizer.pk)

    assert mailoutbox == []


def test_cancelled_email_for_an_event_or_a_user_that_has_gone_sends_nothing(
    mailoutbox: list[EmailMessage],
    cancelled_event: Event,
) -> None:
    send_event_cancelled_email.delay(123456, cancelled_event.organizer.pk)
    send_event_cancelled_email.delay(cancelled_event.pk, 123456)

    assert mailoutbox == []


def test_times_are_in_the_time_zone_of_the_site_and_say_which(
    mailoutbox: list[EmailMessage],
    settings: Settings,
    make_event: MakeEvent,
) -> None:
    settings.TIME_ZONE = 'Europe/Ljubljana'
    starts_at = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
    event = make_event(starts_at=starts_at, status=Event.Status.CANCELLED)

    send_event_cancelled_email.delay(event.pk, event.organizer.pk)

    [message] = mailoutbox
    assert ', on Tue 1 Dec 2026, 19:00 CET at ' in message.body


# Failures


@pytest.fixture(params=TASKS, ids=lambda task: task.name)
def task_with_args(
    request: pytest.FixtureRequest,
    make_reservation: MakeReservation,
    event: Event,
    cancelled_event: Event,
) -> tuple[Task[..., None], tuple[int, ...]]:
    """Each email task, with arguments that make it send an email, so a test of failures covers all three."""
    task: Task[..., None] = request.param
    if task is send_event_cancelled_email:
        return task, (cancelled_event.pk, cancelled_event.organizer.pk)
    status = CONFIRMED if task is send_reservation_confirmed_email else HELD
    return task, (make_reservation(event=event, status=status).pk,)


@pytest.mark.parametrize(('retries_so_far', 'retried'), [(0, True), (2, True), (3, False)])
def test_email_that_cannot_be_sent_is_retried_three_times_and_then_fails_the_task(
    monkeypatch: pytest.MonkeyPatch,
    task_with_args: tuple[Task[..., None], tuple[int, ...]],
    retries_so_far: int,
    retried: bool,
) -> None:
    def disconnect(self: locmem.EmailBackend, messages: Sequence[EmailMessage]) -> int:
        raise SMTPServerDisconnected('Connection unexpectedly closed')

    monkeypatch.setattr(locmem.EmailBackend, 'send_messages', disconnect)
    task, args = task_with_args

    # Eagerly, a retry is raised, not run again: it's what the worker would put back on the queue. Once the retries are
    # used up the error itself is raised, so Celery marks the task failed and the worker logs it with its ids.
    expected = Retry if retried else SMTPServerDisconnected
    with pytest.raises(expected):
        task.apply(args=args, retries=retries_so_far)


@pytest.mark.parametrize(
    'refusal',
    [
        SMTPRecipientsRefused({'ann@example.com': (550, b'No such user')}),
        SMTPSenderRefused(553, b'Sender not allowed', 'noreply@example.com'),
    ],
    ids=['recipient', 'sender'],
)
def test_email_that_the_mail_server_refuses_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
    task_with_args: tuple[Task[..., None], tuple[int, ...]],
    refusal: Exception,
) -> None:
    def refuse(self: locmem.EmailBackend, messages: Sequence[EmailMessage]) -> int:
        raise refusal

    monkeypatch.setattr(locmem.EmailBackend, 'send_messages', refuse)
    task, args = task_with_args

    # Sending it again would be refused again, so the first error fails the task.
    with pytest.raises(type(refusal)):
        task.apply(args=args, retries=0)


def test_email_that_cannot_be_rendered_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    attempts = 0

    def broken(template: str, context: dict[str, object]) -> str:
        nonlocal attempts
        attempts += 1
        raise ValueError('bad template')

    monkeypatch.setattr(emails, 'render_to_string', broken)
    reservation = make_reservation(event=event, status=CONFIRMED)

    with pytest.raises(ValueError, match='bad template'):
        send_reservation_confirmed_email.delay(reservation.pk)

    assert attempts == 1


@pytest.mark.parametrize('task', TASKS, ids=lambda task: task.name)
def test_tasks_take_ids_not_model_instances(task: Task[..., None]) -> None:
    parameters = inspect.signature(task.run).parameters.values()

    assert parameters
    assert all(parameter.annotation is int for parameter in parameters)


def test_emails_module_imports_neither_services_nor_tasks() -> None:
    # So services.py can import it to queue the tasks, and tasks.py to register them, without a cycle.
    tree = ast.parse(Path(emails.__file__ or '').read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.add(f'{"." * node.level}{node.module or ""}')
            imported.update(f'{"." * node.level}{node.module or ""}.{alias.name}' for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)

    assert not {'.services', '.tasks', 'events.services', 'events.tasks'} & imported
