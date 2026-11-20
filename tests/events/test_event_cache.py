from datetime import datetime, timedelta
from typing import Any
from unittest import mock

import pytest
from django.core.cache import cache, caches
from django.core.cache.backends.redis import RedisCache
from django.core.cache.utils import make_template_fragment_key
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from pytest_django import DjangoCaptureOnCommitCallbacks
from redis.exceptions import ConnectionError as RedisConnectionError

from accounts.models import User
from events.cache import event_details_key
from events.models import Event, Reservation
from events.services import cancel_event, publish_event
from tests.factories import MakeEvent, MakeReservation, MakeUser

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures('memory_cache')]

DRAFT = Event.Status.DRAFT
PUBLISHED = Event.Status.PUBLISHED

CANCELLED_MESSAGE = 'This event has been cancelled.'
HOLD_MESSAGE = "We're holding a seat for you"


def key(event: Event) -> str:
    """The key the template's {% cache %} tag stores the details of this version of the event's row under.

    Written out as Django builds it, rather than taken from events.cache: the tests check the two agree.
    """
    return make_template_fragment_key('event_details', [event.pk, event.updated_at.timestamp()])


@pytest.fixture
def owner(make_organizer: MakeUser) -> User:
    return make_organizer()


@pytest.fixture
def event(make_event: MakeEvent, owner: User) -> Event:
    return make_event(
        organizer=owner,
        title='Jazz Night',
        venue='The Blue Room',
        capacity=3,
        starts_at=timezone.now() + timedelta(days=2),
        status=PUBLISHED,
    )


def detail_url(event: Event) -> str:
    return reverse('events:event_detail', args=[event.slug])


def edit_url(event: Event) -> str:
    return reverse('events:event_edit', args=[event.slug])


def edit_data(event: Event, **overrides: Any) -> dict[str, Any]:
    """POST data for the edit form, as a browser sends it after loading the page unchanged."""

    def local(value: datetime) -> str:
        return timezone.localtime(value).strftime('%Y-%m-%dT%H:%M')

    data: dict[str, Any] = {
        'title': event.title,
        'description': event.description,
        'venue': event.venue,
        'starts_at': local(event.starts_at),
        'ends_at': local(event.ends_at),
        'capacity': event.capacity,
        'status': event.status,
    }
    return data | overrides


def page(client: Client, event: Event) -> str:
    response = client.get(detail_url(event))
    assert response.status_code == 200
    return response.content.decode()


# The cache


def test_cache_key_is_the_one_the_template_stores_the_details_under(client: Client, event: Event) -> None:
    assert event_details_key(event) == key(event)

    page(client, event)

    assert 'Jazz Night' in cache.get(key(event))


def test_event_details_are_cached_for_60_seconds(client: Client, event: Event) -> None:
    default = caches['default']

    with mock.patch.object(default, 'set', wraps=default.set) as spy:
        page(client, event)

    (name, _, timeout), _ = spy.call_args
    assert (name, timeout) == (key(event), 60)


def test_event_details_come_from_the_cache_when_there_is_one(client: Client, event: Event) -> None:
    page(client, event)

    # Through update(), which leaves updated_at, so the page looks under the same key.
    Event.objects.filter(pk=event.pk).update(venue='Somewhere else')
    html = page(client, event)

    assert 'The Blue Room' in html
    assert 'Somewhere else' not in html


def test_each_event_is_cached_apart(client: Client, make_event: MakeEvent, event: Event) -> None:
    other = make_event(title='Rock Night', status=PUBLISHED)

    first, second = page(client, event), page(client, other)

    assert 'Jazz Night' in first
    assert 'Rock Night' not in first
    assert 'Rock Night' in second
    assert 'Jazz Night' not in second
    assert cache.get(key(event)) != cache.get(key(other))


def test_a_cached_draft_is_shown_to_nobody_but_its_owner(
    client: Client,
    make_event: MakeEvent,
    make_user: MakeUser,
    owner: User,
) -> None:
    draft = make_event(organizer=owner, title='Secret Gig', status=DRAFT)
    client.force_login(owner)
    assert 'Secret Gig' in page(client, draft)
    # The owner's visit has cached the draft's details.
    assert 'Secret Gig' in cache.get(key(draft))
    another_user = Client()
    another_user.force_login(make_user())

    for visitor in (Client(), another_user):
        response = visitor.get(detail_url(draft))

        assert response.status_code == 404
        assert 'Secret Gig' not in response.content.decode()


def test_the_cached_details_hold_nothing_only_the_owner_may_see(
    client: Client,
    make_event: MakeEvent,
    owner: User,
    event: Event,
) -> None:
    # The owner's visits cache the details, and their pages hold the owner's actions and a CSRF token.
    draft = make_event(organizer=owner, title='Secret Gig', status=DRAFT)
    client.force_login(owner)
    assert 'Edit event' in page(client, event)
    assert 'csrfmiddlewaretoken' in page(client, draft)
    assert 'Publish' in page(client, draft)

    for cached in (cache.get(key(event)), cache.get(key(draft))):
        assert cached is not None
        for owners_only in ('Edit event', 'Publish', 'Cancel event', 'csrfmiddlewaretoken'):
            assert owners_only not in cached
    # So a visitor who gets the owner's cached details sees no action of the owner's.
    html = page(Client(), event)
    assert 'The Blue Room' in html
    assert 'Edit event' not in html
    assert 'Cancel event' not in html


# Live on every request


def test_a_new_reservation_changes_seats_left_without_waiting_for_the_cache_to_expire(
    client: Client,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    assert '3 of 3 left' in page(client, event)
    cached = cache.get(key(event))
    assert cached is not None

    make_reservation(event=event, status=Reservation.Status.HELD)

    assert '2 of 3 left' in page(client, event)
    # The details are still the entry from before: only the seats were read again.
    assert cache.get(key(event)) == cached


def test_the_users_own_reservation_state_is_live_for_each_user(
    client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    make_user: MakeUser,
    event: Event,
) -> None:
    visitor = Client()
    client.force_login(make_user())
    assert 'Reserve a seat' in page(client, event)
    cached = cache.get(key(event))
    assert cached is not None

    with django_capture_on_commit_callbacks(execute=True):
        client.post(reverse('events:event_reserve', args=[event.slug]))

    # Theirs: a held seat, and no more offer to reserve one.
    mine = page(client, event)
    assert HOLD_MESSAGE in mine
    assert 'Reserve a seat' not in mine
    # Everyone else's: one seat fewer, and no hold.
    theirs = page(visitor, event)
    assert '2 of 3 left' in theirs
    assert HOLD_MESSAGE not in theirs
    assert cache.get(key(event)) == cached


# Invalidation


def test_an_edit_shows_up_immediately(
    client: Client,
    owner: User,
    event: Event,
) -> None:
    client.force_login(owner)
    assert 'The Blue Room' in page(client, event)

    response = client.post(edit_url(event), edit_data(event, venue='The Red Room', description='New lineup.'))

    assert response.status_code == 302
    html = page(client, event)
    assert 'The Red Room' in html
    assert 'New lineup.' in html
    assert 'The Blue Room' not in html


def test_an_edit_shows_up_for_a_visitor_who_read_the_page_before_it(
    client: Client,
    owner: User,
    event: Event,
) -> None:
    visitor = Client()
    assert 'The Blue Room' in page(visitor, event)
    client.force_login(owner)

    client.post(edit_url(event), edit_data(event, venue='The Red Room'))

    assert 'The Red Room' in page(visitor, event)


def test_saving_an_event_moves_its_details_to_a_new_key(client: Client, make_event: MakeEvent, event: Event) -> None:
    other = make_event(status=PUBLISHED)
    page(client, event)
    page(client, other)
    before, others = key(event), cache.get(key(other))

    event.venue = 'The Red Room'
    event.save()

    assert key(event) != before
    assert 'The Red Room' in page(client, event)
    # The old entry is left to expire, and the other event's is untouched.
    assert 'The Blue Room' in cache.get(before)
    assert cache.get(key(other)) == others


def test_old_details_cached_after_the_save_are_never_shown(client: Client, event: Event) -> None:
    # As a request does that read the row just before the save committed and stores what it rendered just after.
    before = key(event)
    event.venue = 'The Red Room'
    event.save()

    cache.set(before, '<p>The Blue Room</p>', 60)

    html = page(client, event)
    assert 'The Red Room' in html
    assert 'The Blue Room' not in html


def test_cancelling_an_event_shows_up_immediately(
    client: Client,
    event: Event,
) -> None:
    assert CANCELLED_MESSAGE not in page(client, event)

    assert cancel_event(event)

    assert CANCELLED_MESSAGE in page(client, event)


def test_cancelling_an_event_in_the_view_shows_up_immediately(
    client: Client,
    owner: User,
    event: Event,
) -> None:
    client.force_login(owner)
    assert CANCELLED_MESSAGE not in page(client, event)

    client.post(reverse('events:event_cancel', args=[event.slug]))

    assert CANCELLED_MESSAGE in page(client, event)


def test_publishing_an_event_shows_up_immediately(
    client: Client,
    make_event: MakeEvent,
    owner: User,
) -> None:
    draft = make_event(organizer=owner, status=DRAFT)
    client.force_login(owner)
    assert 'This event is a draft' in page(client, draft)

    assert publish_event(draft)

    assert 'This event is a draft' not in page(client, draft)


def test_publishing_an_event_that_is_published_already_keeps_its_details(client: Client, event: Event) -> None:
    page(client, event)
    before = key(event)

    assert not publish_event(event)

    # publish_event() changed nothing, so updated_at, and with it the key, stays.
    assert key(event) == before
    assert cache.get(before) is not None


def test_the_page_renders_when_redis_is_down(
    caplog: pytest.LogCaptureFixture,
    client: Client,
    event: Event,
) -> None:
    down = RedisConnectionError('Redis is down')
    caches_setting = {'default': {'BACKEND': 'config.cache.TolerantRedisCache', 'LOCATION': 'redis://redis:6379/0'}}

    # Not the settings fixture: it restores the setting after the memory_cache fixture has emptied the cache it set.
    with (
        override_settings(CACHES=caches_setting),
        mock.patch.object(RedisCache, 'get', side_effect=down),
        mock.patch.object(RedisCache, 'set', side_effect=down),
    ):
        html = page(client, event)

    assert 'The Blue Room' in html
    assert '3 of 3 left' in html
    assert 'Redis is down' in caplog.text
