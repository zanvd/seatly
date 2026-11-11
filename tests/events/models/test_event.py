from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.utils import timezone
from psycopg.errors import CheckViolation, UniqueViolation

from events.models import Event
from events.models.event import SLUG_SAVE_ATTEMPTS
from tests.factories import MakeUser

type MakeEvent = Callable[..., Event]


@pytest.fixture
def make_event(make_user: MakeUser) -> MakeEvent:
    """Create a valid event; keyword arguments override the defaults."""
    organizer = make_user()

    def make(**fields: Any) -> Event:
        starts_at = fields.pop('starts_at', timezone.now() + timedelta(days=1))
        defaults: dict[str, Any] = {
            'organizer': organizer,
            'title': 'Event Title',
            'venue': 'Event venue',
            'capacity': 100,
            'ends_at': starts_at + timedelta(hours=2),
        }
        return Event.objects.create(starts_at=starts_at, **(defaults | fields))

    return make


def violated_constraint(exc_info: pytest.ExceptionInfo[IntegrityError]) -> str | None:
    cause = exc_info.value.__cause__
    assert isinstance(cause, CheckViolation)
    return cause.diag.constraint_name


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
    cause = exc_info.value.__cause__
    assert isinstance(cause, UniqueViolation)
    assert cause.diag.constraint_name == 'event_slug_unique'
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
