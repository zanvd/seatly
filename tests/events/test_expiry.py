import logging
import sys
from collections.abc import Iterator
from datetime import datetime, timedelta
from itertools import count

import pytest
from django.core.mail import EmailMessage
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from pytest_django import DjangoCaptureOnCommitCallbacks, Settings

from accounts.models import User
from config import celery_app
from events import services
from events.models import Event, Reservation, WaitlistEntry
from events.services import expire_overdue_holds
from events.tasks import (
    expire_holds,
    send_event_cancelled_email,
    send_reservation_confirmed_email,
    send_waitlist_promoted_email,
)
from tests.factories import MakeEvent, MakeReservation, MakeWaitlistEntry

pytestmark = pytest.mark.django_db

PUBLISHED = Event.Status.PUBLISHED

HELD = Reservation.Status.HELD
CONFIRMED = Reservation.Status.CONFIRMED
CANCELLED = Reservation.Status.CANCELLED
EXPIRED = Reservation.Status.EXPIRED

EMAIL_TASKS = (send_event_cancelled_email, send_reservation_confirmed_email, send_waitlist_promoted_email)


def statuses() -> dict[int, str]:
    return dict(Reservation.objects.values_list('pk', 'status'))


# The schedule


def test_beat_runs_the_expiry_task_every_60_seconds(settings: Settings) -> None:
    [entry] = [entry for entry in settings.CELERY_BEAT_SCHEDULE.values() if entry['task'] == expire_holds.name]
    assert entry['schedule'] == 60.0
    # A run left queued past the next one is dropped, so a backlog doesn't build up while the worker is down.
    assert entry['options'] == {'expires': 60}
    assert celery_app.conf.beat_schedule == settings.CELERY_BEAT_SCHEDULE


def test_the_expiry_task_has_a_queue_of_its_own_and_the_email_tasks_keep_the_default() -> None:
    # Where the worker's router sends each task when it's queued.
    route = celery_app.amqp.router.route
    queues = {task.name: route({}, task.name)['queue'].name for task in (expire_holds, *EMAIL_TASKS)}

    assert queues.pop(expire_holds.name) == 'expiry'
    assert set(queues.values()) == {celery_app.conf.task_default_queue}


@pytest.fixture
def forget_tasks_module(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Forget the tasks module and the expiry task, so that only autodiscovery can bring them back.

    Puts both back after the test: expire_holds above is a proxy that looks the task up by name each time, so the
    tests after this one need it registered, and the tasks module left out, imported again by a later test's
    autodiscovery, would define a second expiry task, and Celery would warn.
    """
    monkeypatch.delitem(sys.modules, 'events.tasks')
    monkeypatch.delitem(celery_app.tasks, 'events.tasks.expire_holds')
    yield


@pytest.mark.usefixtures('forget_tasks_module')
def test_the_worker_registers_the_expiry_task() -> None:
    # As the worker does when it starts: it imports the tasks module of every installed app.
    celery_app.loader.import_default_modules()

    assert 'events.tasks' in sys.modules
    assert 'events.tasks.expire_holds' in celery_app.tasks


# expire_overdue_holds()


def test_only_holds_past_expires_at_are_expired_and_a_second_run_changes_nothing(
    frozen_now: datetime,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    event = make_event(status=PUBLISHED)
    overdue = make_reservation(event=event, expires_at=frozen_now - timedelta(minutes=1))
    due_now = make_reservation(event=event, expires_at=frozen_now)
    not_due = make_reservation(event=event, expires_at=frozen_now + timedelta(seconds=1))
    confirmed = make_reservation(event=event, status=CONFIRMED)
    cancelled = make_reservation(event=event, status=CANCELLED, expires_at=frozen_now - timedelta(minutes=1))

    expire_holds.delay()

    after_first = statuses()
    assert after_first == {
        overdue.pk: EXPIRED,
        due_now.pk: EXPIRED,
        not_due.pk: HELD,
        confirmed.pk: CONFIRMED,
        cancelled.pk: CANCELLED,
    }

    expire_holds.delay()

    assert statuses() == after_first


def test_expire_overdue_holds_returns_how_many_it_expired(
    frozen_now: datetime,
    make_reservation: MakeReservation,
) -> None:
    make_reservation(expires_at=frozen_now - timedelta(minutes=1))
    make_reservation(expires_at=frozen_now - timedelta(minutes=2))
    make_reservation(expires_at=frozen_now + timedelta(minutes=1))

    assert expire_overdue_holds() == 2
    assert expire_overdue_holds() == 0


def test_a_second_run_promotes_and_emails_no_one(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    frozen_now: datetime,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
) -> None:
    event = make_event(capacity=1, status=PUBLISHED)
    make_reservation(event=event, expires_at=frozen_now - timedelta(minutes=1))
    make_waitlist_entry(event=event)
    make_waitlist_entry(event=event)
    with django_capture_on_commit_callbacks(execute=True):
        expire_overdue_holds()
    after_first = (statuses(), list(WaitlistEntry.objects.values_list('pk', flat=True)), len(mailoutbox))

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        expire_overdue_holds()

    assert (statuses(), list(WaitlistEntry.objects.values_list('pk', flat=True)), len(mailoutbox)) == after_first
    assert callbacks == []


def test_expiring_a_hold_gives_its_seat_to_the_first_waitlist_entry_and_emails_them(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    frozen_now: datetime,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
) -> None:
    event = make_event(title='Jazz Night', capacity=1, status=PUBLISHED)
    hold = make_reservation(event=event, expires_at=frozen_now - timedelta(minutes=1))
    first = make_waitlist_entry(event=event)
    second = make_waitlist_entry(event=event)

    with django_capture_on_commit_callbacks(execute=True):
        expire_overdue_holds()

    hold.refresh_from_db()
    assert hold.status == EXPIRED
    [promoted] = Reservation.objects.filter(event=event, status=HELD)
    assert promoted.user == first.user
    assert list(WaitlistEntry.objects.all()) == [second]
    [message] = mailoutbox
    assert message.to == [first.user.email]


def test_each_affected_event_is_promoted_once_and_no_other(
    monkeypatch: pytest.MonkeyPatch,
    frozen_now: datetime,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    promoted: list[tuple[int, list[int]]] = []

    def record(event: Event) -> None:
        # The holds still held when its event is promoted: none of those that were overdue.
        overdue_held = Reservation.objects.filter(event=event, status=HELD, expires_at__lte=frozen_now)
        promoted.append((event.pk, list(overdue_held.values_list('pk', flat=True))))

    monkeypatch.setattr(services, 'promote_waitlist', record)
    one, two, untouched = make_event(status=PUBLISHED), make_event(status=PUBLISHED), make_event(status=PUBLISHED)
    make_reservation(event=one, expires_at=frozen_now - timedelta(minutes=1))
    make_reservation(event=one, expires_at=frozen_now - timedelta(minutes=2))
    make_reservation(event=two, expires_at=frozen_now - timedelta(minutes=1))
    make_reservation(event=untouched, expires_at=frozen_now + timedelta(minutes=1))

    expire_overdue_holds()

    assert sorted(promoted) == [(one.pk, []), (two.pk, [])]


def test_reads_the_events_then_expires_in_one_update_with_the_same_filter(
    monkeypatch: pytest.MonkeyPatch,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    event = make_event(status=PUBLISHED)
    start = timezone.now()
    make_reservation(event=event, expires_at=start - timedelta(minutes=1))
    make_reservation(event=event, expires_at=start - timedelta(minutes=2))
    # A clock that moves on at each call, so that a second now would show in the update's filter.
    ticks = count(1)
    monkeypatch.setattr(timezone, 'now', lambda: start + timedelta(microseconds=next(ticks)))

    with CaptureQueriesContext(connection) as queries:
        expire_overdue_holds()

    reservation_queries = [
        query['sql']
        for query in queries
        if query['sql'].startswith(('SELECT', 'UPDATE')) and '"events_reservation"' in query['sql'].split(' WHERE ')[0]
    ]
    read, update = reservation_queries[:2]
    assert read.startswith('SELECT')
    assert update.startswith('UPDATE "events_reservation"')
    # The same filter, and so the same now.
    assert read.split(' WHERE ', 1)[1] == update.split(' WHERE ', 1)[1]
    assert sum(sql.startswith('UPDATE "events_reservation"') for sql in reservation_queries) == 1


def test_the_filter_uses_the_index_on_held_reservations_expires_at(frozen_now: datetime, make_event: MakeEvent) -> None:
    # As a real table has it: mostly confirmed reservations, some holds, and few of those overdue. Without statistics,
    # the planner may as well take the other partial index on held reservations, reservation_active_unique.
    event = make_event(capacity=1000, status=PUBLISHED)
    users = User.objects.bulk_create(
        User(username=f'bulk{number}', email=f'bulk{number}@example.com') for number in range(600)
    )
    Reservation.objects.bulk_create(
        Reservation(event=event, user=user, status=CONFIRMED, confirmed_at=frozen_now) for user in users[:400]
    )
    Reservation.objects.bulk_create(
        Reservation(event=event, user=user, status=HELD, expires_at=frozen_now + timedelta(minutes=5))
        for user in users[400:598]
    )
    Reservation.objects.bulk_create(
        Reservation(event=event, user=user, status=HELD, expires_at=frozen_now - timedelta(minutes=1))
        for user in users[598:]
    )
    # The filter expire_overdue_holds() reads and updates by: the two share it, as a test above checks, so the update
    # uses the index wherever the read does.
    overdue = Reservation.objects.filter(status=HELD, expires_at__lte=frozen_now)

    with connection.cursor() as cursor:
        cursor.execute('ANALYZE events_reservation')
        # Even so, a sequential scan of a table this small costs less than any index.
        cursor.execute('SET LOCAL enable_seqscan = off')
        plan = overdue.explain()

    assert 'reservation_held_expires_idx' in plan


def test_a_failed_promotion_is_logged_and_the_other_events_are_still_promoted(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    frozen_now: datetime,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    failing, other = make_event(status=PUBLISHED), make_event(status=PUBLISHED)
    promoted: list[int] = []

    def promote(event: Event) -> None:
        if event.pk == failing.pk:
            raise RuntimeError('promotion failed')
        promoted.append(event.pk)

    monkeypatch.setattr(services, 'promote_waitlist', promote)
    make_reservation(event=failing, expires_at=frozen_now - timedelta(minutes=1))
    make_reservation(event=other, expires_at=frozen_now - timedelta(minutes=1))

    with caplog.at_level(logging.ERROR, logger='events.services'):
        assert expire_overdue_holds() == 2

    assert promoted == [other.pk]
    [record] = caplog.records
    assert record.getMessage() == f'Could not promote the waitlist of event {failing.pk}.'
    assert set(statuses().values()) == {EXPIRED}


def test_the_next_run_promotes_an_event_whose_promotion_failed(
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    frozen_now: datetime,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
) -> None:
    event = make_event(capacity=1, status=PUBLISHED)
    make_reservation(event=event, expires_at=frozen_now - timedelta(minutes=1))
    entry = make_waitlist_entry(event=event)

    def fail(event: Event) -> None:
        raise RuntimeError('promotion failed')

    with monkeypatch.context() as patch:
        patch.setattr(services, 'promote_waitlist', fail)
        expire_overdue_holds()
    # As a worker stopped before the promotion leaves it too: the hold expired, its seat free and the waitlist waiting.
    assert set(statuses().values()) == {EXPIRED}

    with django_capture_on_commit_callbacks(execute=True):
        assert expire_overdue_holds() == 0

    [promoted] = Reservation.objects.filter(event=event, status=HELD)
    assert promoted.user == entry.user
    assert not WaitlistEntry.objects.exists()
    [message] = mailoutbox
    assert message.to == [entry.user.email]


def test_only_published_events_yet_to_start_with_a_free_seat_and_a_waitlist_are_promoted_without_overdue_holds(
    monkeypatch: pytest.MonkeyPatch,
    frozen_now: datetime,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
) -> None:
    promoted: list[int] = []
    monkeypatch.setattr(services, 'promote_waitlist', lambda event: promoted.append(event.pk))
    free = make_event(capacity=2, status=PUBLISHED)
    empty = make_event(capacity=1, status=PUBLISHED)
    full = make_event(capacity=1, status=PUBLISHED)
    full_by_hold = make_event(capacity=1, status=PUBLISHED)
    no_waitlist = make_event(capacity=1, status=PUBLISHED)
    draft = make_event(capacity=1)
    started = make_event(capacity=1, status=PUBLISHED, starts_at=frozen_now - timedelta(minutes=1))
    make_reservation(event=free, status=CONFIRMED)
    make_reservation(event=full, status=CONFIRMED)
    # Not overdue, so it still takes the seat.
    make_reservation(event=full_by_hold, expires_at=frozen_now + timedelta(minutes=1))
    make_reservation(event=no_waitlist, expires_at=frozen_now + timedelta(minutes=1))
    for event in (free, empty, full, full_by_hold, draft, started):
        # Two each, so that an event isn't promoted twice for its two entries.
        make_waitlist_entry(event=event)
        make_waitlist_entry(event=event)

    assert expire_overdue_holds() == 0

    assert promoted == [free.pk, empty.pk]


def test_expire_overdue_holds_refuses_to_run_inside_a_transaction(
    frozen_now: datetime,
    make_reservation: MakeReservation,
) -> None:
    # The update's locks would be held through the promotions, which lock in the other order confirm() and cancel() do.
    hold = make_reservation(expires_at=frozen_now - timedelta(minutes=1))

    with pytest.raises(RuntimeError, match='durable'), transaction.atomic():
        expire_overdue_holds()

    assert statuses() == {hold.pk: HELD}
