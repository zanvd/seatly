from datetime import timedelta
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pytest_django import DjangoAssertNumQueries, Settings
from rest_framework.throttling import SimpleRateThrottle

from events.models import Event
from tests.factories import MakeEvent, MakeReservation, MakeUser

PUBLISHED = Event.Status.PUBLISHED


def titles(response: Any) -> list[str]:
    return [event['title'] for event in response.json()['results']]


@pytest.mark.django_db
class TestVisibility:
    def test_urls(self) -> None:
        assert reverse('events:api:event-list') == '/api/events/'
        assert reverse('events:api:event-detail', args=['jazz']) == '/api/events/jazz/'

    def test_lists_published_upcoming_events_soonest_first(self, client: Client, make_event: MakeEvent) -> None:
        now = timezone.now()
        make_event(title='Later', status=PUBLISHED, starts_at=now + timedelta(days=3))
        make_event(title='Sooner', status=PUBLISHED, starts_at=now + timedelta(days=1))
        make_event(title='Draft', status=Event.Status.DRAFT)
        make_event(title='Cancelled', status=Event.Status.CANCELLED)
        make_event(title='Started', status=PUBLISHED, starts_at=now - timedelta(hours=1))

        response = client.get('/api/events/')

        assert response.status_code == 200
        assert response['Content-Type'] == 'application/json'
        assert titles(response) == ['Sooner', 'Later']

    def test_event_fields(self, client: Client, make_event: MakeEvent) -> None:
        event = make_event(title='Jazz Night', venue='Blue Hall', capacity=10, status=PUBLISHED)

        data = client.get(f'/api/events/{event.slug}/').json()

        assert data == {
            'slug': 'jazz-night',
            'title': 'Jazz Night',
            'description': '',
            'venue': 'Blue Hall',
            'starts_at': data['starts_at'],
            'ends_at': data['ends_at'],
            'capacity': 10,
            'seats_left': 10,
        }

    def test_detail_of_a_hidden_event_is_404(self, client: Client, make_event: MakeEvent) -> None:
        draft = make_event(title='Draft')
        cancelled = make_event(title='Cancelled', status=Event.Status.CANCELLED)
        started = make_event(title='Started', status=PUBLISHED, starts_at=timezone.now() - timedelta(hours=1))

        for event in (draft, cancelled, started):
            assert client.get(f'/api/events/{event.slug}/').status_code == 404
        assert client.get('/api/events/nope/').status_code == 404

    def test_a_draft_stays_hidden_from_its_owner(self, client: Client, make_event: MakeEvent) -> None:
        draft = make_event(title='Draft')
        client.force_login(draft.organizer)

        assert titles(client.get('/api/events/')) == []
        assert client.get(f'/api/events/{draft.slug}/').status_code == 404

    def test_seats_left_is_live(self, client: Client, make_event: MakeEvent, make_reservation: MakeReservation) -> None:
        event = make_event(capacity=3, status=PUBLISHED)
        make_reservation(event=event)
        make_reservation(event=event, status='confirmed')

        assert client.get(f'/api/events/{event.slug}/').json()['seats_left'] == 1
        assert client.get('/api/events/').json()['results'][0]['seats_left'] == 1

        make_reservation(event=event)
        make_reservation(event=event)

        assert client.get(f'/api/events/{event.slug}/').json()['seats_left'] == 0

    def test_list_is_paginated(self, client: Client, make_event: MakeEvent) -> None:
        now = timezone.now()
        for n in range(21):
            make_event(title=f'Event {n}', status=PUBLISHED, starts_at=now + timedelta(days=1, minutes=n))

        data = client.get('/api/events/').json()

        assert data['count'] == 21
        assert len(data['results']) == 20
        assert data['next'] is not None
        assert len(client.get('/api/events/?page=2').json()['results']) == 1

    def test_list_runs_a_fixed_number_of_queries(
        self, client: Client, make_event: MakeEvent, django_assert_num_queries: DjangoAssertNumQueries
    ) -> None:
        for n in range(5):
            make_event(title=f'Event {n}', status=PUBLISHED)

        with django_assert_num_queries(2):  # the count and the page
            client.get('/api/events/')

    @pytest.mark.parametrize('method', ['post', 'put', 'patch', 'delete'])
    def test_it_is_read_only(self, client: Client, make_event: MakeEvent, method: str) -> None:
        event = make_event(status=PUBLISHED)
        organizer = event.organizer
        client.force_login(organizer)

        for url in ('/api/events/', f'/api/events/{event.slug}/'):
            assert getattr(client, method)(url, {}, content_type='application/json').status_code == 405
        assert Event.objects.filter(pk=event.pk).exists()


@pytest.fixture
def low_rates(monkeypatch: pytest.MonkeyPatch) -> None:
    # DRF reads the rates from this class attribute, which it takes from settings once, at import.
    monkeypatch.setattr(SimpleRateThrottle, 'THROTTLE_RATES', {'anon': '3/minute', 'user': '5/minute'})


@pytest.mark.django_db
@pytest.mark.usefixtures('memory_cache', 'low_rates')
class TestThrottling:
    def test_anonymous_clients_are_throttled(self, client: Client) -> None:
        statuses = [client.get('/api/events/').status_code for _ in range(4)]

        assert statuses == [200, 200, 200, 429]

    def test_a_throttled_response_says_when_to_retry(self, client: Client) -> None:
        for _ in range(3):
            client.get('/api/events/')

        response = client.get('/api/events/')

        assert response.status_code == 429
        assert int(response['Retry-After']) > 0

    def test_the_detail_shares_the_count_with_the_list(self, client: Client, make_event: MakeEvent) -> None:
        event = make_event(status=PUBLISHED)
        client.get('/api/events/')
        client.get(f'/api/events/{event.slug}/')
        client.get('/api/events/')

        assert client.get(f'/api/events/{event.slug}/').status_code == 429

    def test_each_logged_in_user_has_their_own_count(self, client: Client, make_user: MakeUser) -> None:
        first, second = make_user(), make_user()
        client.force_login(first)
        assert [client.get('/api/events/').status_code for _ in range(6)] == [200] * 5 + [429]

        client.force_login(second)
        assert client.get('/api/events/').status_code == 200

    def test_rotating_x_forwarded_for_does_not_give_a_new_count(self, client: Client) -> None:
        responses = [client.get('/api/events/', headers={'X-Forwarded-For': f'10.0.0.{n}'}) for n in range(4)]
        statuses = [response.status_code for response in responses]

        assert statuses == [200, 200, 200, 429]


# Apart from TestThrottling, whose memory_cache fixture would try to clear the dead Redis when the test ends.
@pytest.mark.django_db
@pytest.mark.usefixtures('low_rates')
def test_requests_go_through_uncounted_while_redis_is_down(client: Client, settings: Settings) -> None:
    # Nothing listens on port 1: each read and write fails at once, and TolerantRedisCache logs it and carries on.
    settings.CACHES = {
        'default': {'BACKEND': 'config.cache.TolerantRedisCache', 'LOCATION': 'redis://127.0.0.1:1/0'},
    }

    statuses = [client.get('/api/events/').status_code for _ in range(5)]

    assert statuses == [200] * 5
