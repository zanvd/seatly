from datetime import timedelta

import pytest
from django.contrib.staticfiles import finders
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pytest_django.asserts import assertContains, assertInHTML

from accounts.models import User
from events.models import Event
from tests.factories import MakeEvent, MakeReservation, MakeUser

pytestmark = pytest.mark.django_db

PUBLISHED = Event.Status.PUBLISHED


@pytest.fixture
def owner(make_organizer: MakeUser) -> User:
    return make_organizer()


@pytest.fixture
def event(make_event: MakeEvent, owner: User) -> Event:
    starts_at = timezone.now() + timedelta(days=2)
    return make_event(
        organizer=owner, starts_at=starts_at, ends_at=starts_at + timedelta(hours=2), capacity=3, status=PUBLISHED
    )


def seats_url(event: Event) -> str:
    return reverse('events:event_seats', args=[event.slug])


def test_fragment_is_only_the_seats_line(client: Client, event: Event) -> None:
    response = client.get(seats_url(event))

    assert response.status_code == 200
    assertInHTML('<p class="event-seats">3 of 3 left</p>', response.content.decode())
    assert '<html' not in response.content.decode()


def test_fragment_follows_reservations(client: Client, event: Event, make_reservation: MakeReservation) -> None:
    make_reservation(event=event)

    response = client.get(seats_url(event))

    assertContains(response, '2 of 3 left')


@pytest.mark.parametrize('user', ['visitor', 'organizer'])
def test_fragment_is_never_cached(client: Client, event: Event, owner: User, user: str) -> None:
    if user == 'organizer':
        client.force_login(owner)

    response = client.get(seats_url(event))

    cache_control = response['Cache-Control']
    assert 'no-store' in cache_control
    assert 'no-cache' in cache_control
    assert 'max-age=0' in cache_control


def test_fragment_is_not_taken_from_the_cache(
    client: Client, event: Event, make_reservation: MakeReservation, memory_cache: None
) -> None:
    client.get(seats_url(event))
    client.get(reverse('events:event_detail', args=[event.slug]))
    make_reservation(event=event)

    response = client.get(seats_url(event))

    assertContains(response, '2 of 3 left')


def test_page_shows_the_count_on_load_and_names_the_fragment(client: Client, event: Event) -> None:
    response = client.get(reverse('events:event_detail', args=[event.slug]))

    # The count is there without JavaScript, inside the element the script polls.
    assertInHTML('<p class="event-seats">3 of 3 left</p>', response.content.decode())
    assertContains(response, f'data-seats-url="{seats_url(event)}"')
    assertContains(response, 'js/seats.js')
    # Read out by screen readers when it changes.
    assertContains(response, 'aria-live="polite"')
    assert finders.find('js/seats.js')


def test_page_of_an_event_without_a_count_does_not_load_the_script(client: Client, make_event: MakeEvent) -> None:
    started = make_event(
        status=PUBLISHED,
        starts_at=timezone.now() - timedelta(hours=1),
        ends_at=timezone.now() + timedelta(hours=1),
    )

    response = client.get(reverse('events:event_detail', args=[started.slug]))

    assert 'seats.js' not in response.content.decode()
    assert 'data-seats-url' not in response.content.decode()


def test_fragment_of_a_started_event_is_empty(client: Client, make_event: MakeEvent) -> None:
    started = make_event(
        status=PUBLISHED,
        starts_at=timezone.now() - timedelta(hours=1),
        ends_at=timezone.now() + timedelta(hours=1),
    )

    response = client.get(seats_url(started))

    assert response.status_code == 200
    assert response.content.strip() == b''


def test_fragment_of_a_cancelled_event_is_empty(client: Client, event: Event) -> None:
    Event.objects.filter(pk=event.pk).update(status=Event.Status.CANCELLED)

    response = client.get(seats_url(event))

    assert response.content.strip() == b''


def test_fragment_of_a_draft_is_for_its_owner_only(
    client: Client, event: Event, owner: User, make_user: MakeUser
) -> None:
    Event.objects.filter(pk=event.pk).update(status=Event.Status.DRAFT)

    assert client.get(seats_url(event)).status_code == 404
    client.force_login(make_user())
    assert client.get(seats_url(event)).status_code == 404
    client.force_login(owner)
    assertContains(client.get(seats_url(event)), '3 of 3 left')


def test_fragment_of_a_missing_event_is_a_404(client: Client) -> None:
    assert client.get(reverse('events:event_seats', args=['nope'])).status_code == 404


def test_fragment_takes_no_writes(client: Client, event: Event, owner: User) -> None:
    client.force_login(owner)

    assert client.post(seats_url(event)).status_code == 405
