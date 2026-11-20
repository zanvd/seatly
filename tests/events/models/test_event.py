from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.utils import timezone
from pytest_django import DjangoAssertNumQueries

from events.models import Event, Reservation
from events.models.event import SLUG_SAVE_ATTEMPTS
from tests.factories import MakeEvent, MakeReservation, MakeUser, MakeWaitlistEntry
from tests.helpers import violated_constraint


@pytest.mark.parametrize('duration', [timedelta(0), timedelta(hours=-1)], ids=['ends-at-start', 'ends-at-before-start'])
def test_ends_at_must_be_after_starts_at(make_event: MakeEvent, duration: timedelta) -> None:
    starts_at = timezone.now() + timedelta(days=1)
    with pytest.raises(IntegrityError) as exc_info:
        make_event(starts_at=starts_at, ends_at=starts_at + duration)
    assert violated_constraint(exc_info) == 'event_ends_after_starts'


def test_capacity_must_be_at_least_one(make_event: MakeEvent) -> None:
    # 0, not -1: PositiveIntegerField's own >= 0 check allows 0, so only this constraint can reject it.
    with pytest.raises(IntegrityError) as exc_info:
        make_event(capacity=0)
    assert violated_constraint(exc_info) == 'event_capacity_at_least_one'


@pytest.mark.parametrize(
    ('title', 'slug'),
    [
        ('Some Title', 'some-title'),
        ('Spešal Title', 'spesal-title'),
        ('!!!', 'event'),
    ],
)
def test_slug_is_generated_from_title(make_event: MakeEvent, title: str, slug: str) -> None:
    assert make_event(title=title).slug == slug


def test_title_new_does_not_get_reserved_slug(make_event: MakeEvent) -> None:
    assert make_event(title='New').slug == 'new-1'


def test_title_new_skips_taken_numbered_slug(make_event: MakeEvent) -> None:
    slugs = [make_event(title='New').slug for _ in range(2)]
    assert slugs == ['new-1', 'new-2']


def test_duplicate_titles_get_numbered_slugs(make_event: MakeEvent) -> None:
    slugs = [make_event(title='Numbered Title').slug for _ in range(3)]
    assert slugs == ['numbered-title', 'numbered-title-1', 'numbered-title-2']


def test_slug_survives_title_change(make_event: MakeEvent) -> None:
    event = make_event(title='Same Slug')
    event.title = 'New Title'
    event.save()
    event.refresh_from_db()
    assert event.slug == 'same-slug'


def test_slug_retries_when_taken_between_check_and_insert(
    make_event: MakeEvent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_event(title='Race Title')
    # Simulate a concurrent insert: the first pick is taken by the time the INSERT runs.
    picks = iter(['race-title', 'race-title-1'])
    monkeypatch.setattr(Event, '_free_slug', lambda self: next(picks))

    assert make_event(title='Race Title').slug == 'race-title-1'
    # The failed insert rolled back only its savepoint, so the test's transaction still works.
    assert Event.objects.count() == 2


def test_non_slug_integrity_error_is_not_retried(make_user: MakeUser, monkeypatch: pytest.MonkeyPatch) -> None:
    picks: list[str] = []
    free_slug = Event._free_slug

    def recording_free_slug(self: Event) -> str:
        picks.append(free_slug(self))
        return picks[-1]

    monkeypatch.setattr(Event, '_free_slug', recording_free_slug)
    starts_at = timezone.now() + timedelta(days=1)
    event = Event(
        organizer=make_user(),
        title='Error Event',
        venue='Code',
        capacity=5,
        starts_at=starts_at,
        ends_at=starts_at,
    )

    with pytest.raises(IntegrityError) as exc_info:
        event.save()
    assert violated_constraint(exc_info) == 'event_ends_after_starts'
    assert picks == ['error-event']  # one attempt: only slug collisions are retried
    assert event.slug == ''  # reset, so the next save() generates the slug again


def test_slug_gives_up_after_max_attempts(make_event: MakeEvent, monkeypatch: pytest.MonkeyPatch) -> None:
    make_event(title='Taken')
    picks: list[str] = []

    def always_taken(self: Event) -> str:
        picks.append('taken')
        return 'taken'

    monkeypatch.setattr(Event, '_free_slug', always_taken)
    with pytest.raises(IntegrityError) as exc_info:
        make_event(title='Taken')
    assert violated_constraint(exc_info) == 'event_slug_unique'
    assert len(picks) == SLUG_SAVE_ATTEMPTS
    assert Event.objects.count() == 1


def test_reserved_slug_is_rejected_by_db(make_event: MakeEvent) -> None:
    # An explicit slug skips _free_slug(), so only the constraint stops it.
    with pytest.raises(IntegrityError) as exc_info:
        make_event(slug='new')
    assert violated_constraint(exc_info) == 'event_slug_valid'


def test_empty_slug_is_rejected_by_db(make_event: MakeEvent) -> None:
    # update() and bulk_create() skip save(), so an empty slug can reach the DB.
    event = make_event()
    with pytest.raises(IntegrityError) as exc_info:
        Event.objects.filter(pk=event.pk).update(slug='')
    assert violated_constraint(exc_info) == 'event_slug_valid'


def test_full_clean_accepts_blank_slug(make_user: MakeUser) -> None:
    starts_at = timezone.now() + timedelta(days=1)
    event = Event(
        organizer=make_user(),
        title='Cleaning',
        venue='Attic',
        capacity=5,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(hours=2),
    )
    event.full_clean()
    event.save()
    assert event.slug == 'cleaning'


def test_full_clean_rejects_explicit_reserved_slug(make_user: MakeUser) -> None:
    starts_at = timezone.now() + timedelta(days=1)
    event = Event(
        organizer=make_user(),
        title='Reject Cleaning',
        venue='Basement',
        capacity=10,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(hours=2),
        slug='new',
    )
    with pytest.raises(ValidationError) as exc_info:
        event.full_clean()
    assert exc_info.value.messages == ['The slug must not be empty or reserved.']


def test_published_returns_only_published_events(make_event: MakeEvent) -> None:
    published = make_event(status=Event.Status.PUBLISHED)
    make_event(status=Event.Status.DRAFT)
    make_event(status=Event.Status.CANCELLED)
    assert list(Event.objects.published()) == [published]


def test_upcoming_returns_future_events_soonest_first(make_event: MakeEvent) -> None:
    now = timezone.now()
    later = make_event(starts_at=now + timedelta(days=2))
    sooner = make_event(starts_at=now + timedelta(days=1))
    make_event(starts_at=now - timedelta(hours=1))
    assert [e.pk for e in Event.objects.upcoming()] == [sooner.pk, later.pk]


def test_upcoming_breaks_start_time_ties_by_pk(make_event: MakeEvent) -> None:
    starts_at = timezone.now() + timedelta(days=1)
    events = [make_event(starts_at=starts_at) for _ in range(3)]
    # Postgres returns tied rows in storage order, and right after inserting that's already PK order, so the test
    # would pass even without the tie-breaker. Re-saving in reverse stores the rows in reverse PK order,
    # so only the PK tie-breaker can return them in PK order.
    for event in reversed(events):
        event.save()
    assert [e.pk for e in Event.objects.upcoming()] == [e.pk for e in events]


def test_attendance_counts_are_counted_per_event_in_one_query(
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    busy, partial, empty = [make_event() for _ in range(3)]
    for status in [Reservation.Status.CONFIRMED] * 2 + [Reservation.Status.HELD] * 3:
        make_reservation(event=busy, status=status)
    # Ignored, as are reservations of other events.
    make_reservation(event=busy, status=Reservation.Status.CANCELLED)
    make_reservation(event=busy, status=Reservation.Status.EXPIRED)
    for _ in range(4):
        make_waitlist_entry(event=busy)
    make_waitlist_entry(event=partial)
    with django_assert_num_queries(1):
        events = Event.objects.with_attendance_counts()
        counts = {e.pk: (e.confirmed_count, e.held_count, e.waitlisted_count) for e in events}
    # busy has two kinds of reservation and a waitlist, so a join counted without distinct=True would multiply them:
    # empty has no rows to join, so it checks they count as 0, not NULL.
    assert counts == {busy.pk: (2, 3, 4), partial.pk: (0, 0, 1), empty.pk: (0, 0, 0)}


def seats_left(event: Event) -> int:
    return Event.objects.with_seats_left().get(pk=event.pk).seats_left


@pytest.mark.parametrize('status', [Reservation.Status.HELD, Reservation.Status.CONFIRMED])
def test_held_and_confirmed_reservations_take_a_seat(
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    status: str,
) -> None:
    e = make_event(capacity=5)
    make_reservation(event=e, status=status)
    assert seats_left(e) == 4


def test_held_reservation_past_its_expiry_still_takes_a_seat(
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    e = make_event(capacity=5)
    make_reservation(event=e, expires_at=timezone.now() - timedelta(minutes=1))
    assert seats_left(e) == 4


@pytest.mark.parametrize('status', [Reservation.Status.CANCELLED, Reservation.Status.EXPIRED])
def test_cancelled_and_expired_reservations_do_not_count_against_capacity(
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    status: str,
) -> None:
    e = make_event(capacity=5)
    make_reservation(event=e, status=status)
    assert seats_left(e) == 5


def test_seats_left_is_counted_per_event_in_one_query(
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    full, partial, empty = [make_event(capacity=2) for _ in range(3)]
    for e in [full, full, partial]:
        make_reservation(event=e)
    with django_assert_num_queries(1):
        seats = {e.pk: e.seats_left for e in Event.objects.with_seats_left()}
    # empty has no reservations, so its subquery finds no row: this checks the Coalesce.
    assert seats == {full.pk: 0, partial.pk: 1, empty.pk: 2}


def test_seats_left_is_never_negative(make_event: MakeEvent, make_reservation: MakeReservation) -> None:
    e = make_event(capacity=2)
    make_reservation(event=e)
    make_reservation(event=e)
    # Lowering capacity below the active reservations overbooks the event.
    Event.objects.filter(pk=e.pk).update(capacity=1)
    assert seats_left(e) == 0
