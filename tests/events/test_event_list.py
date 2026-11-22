from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pytest_django import DjangoAssertNumQueries
from pytest_django.asserts import assertContains, assertInHTML, assertNotContains, assertTemplateUsed
from pytest_django.fixtures import Settings

from events.models import Event, Reservation
from tests.factories import MakeEvent, MakeReservation

pytestmark = pytest.mark.django_db


@pytest.fixture
def make_published(make_event: MakeEvent) -> MakeEvent:
    """Create an event the list shows unless overridden: published, starting tomorrow."""

    def make(**fields: Any) -> Event:
        return make_event(**({'status': Event.Status.PUBLISHED} | fields))

    return make


def in_days(days: float) -> datetime:
    return timezone.now() + timedelta(days=days)


def listed(client: Client, **params: str) -> list[str]:
    """The titles of the events on the list page, in order."""
    response = client.get(reverse('events:event_list'), params)
    assert response.status_code == 200
    return [event.title for event in response.context['events']]


def fill(event: Event, make_reservation: MakeReservation, count: int) -> None:
    for _ in range(count):
        make_reservation(event=event)


def test_event_list_is_the_home_page(client: Client) -> None:
    assert reverse('events:event_list') == '/'

    response = client.get(reverse('events:event_list'))

    assert response.status_code == 200
    assertTemplateUsed(response, 'events/event_list.html')
    assertTemplateUsed(response, 'base.html')


def test_event_list_header_shows_tagline(client: Client) -> None:
    response = client.get(reverse('events:event_list'))

    assert response.status_code == 200
    assertInHTML(
        '<header class="page-header"><h1>Events</h1><p class="tagline">Grab a seat. We\'ll hold it.</p></header>',
        response.content.decode(),
    )


def test_lists_published_upcoming_events_soonest_first(client: Client, make_published: MakeEvent) -> None:
    make_published(title='Later', starts_at=in_days(3))
    make_published(title='Sooner', starts_at=in_days(1))
    make_published(title='Middle', starts_at=in_days(2))

    assert listed(client) == ['Sooner', 'Middle', 'Later']


@pytest.mark.parametrize(
    ('status', 'starts_in'),
    [
        (Event.Status.DRAFT, timedelta(days=1)),
        (Event.Status.CANCELLED, timedelta(days=1)),
        (Event.Status.PUBLISHED, timedelta(days=-2)),
        # Started an hour ago and runs for another: it isn't upcoming any more.
        (Event.Status.PUBLISHED, timedelta(hours=-1)),
    ],
    ids=['draft', 'cancelled', 'past', 'in-progress'],
)
def test_hides_events_that_are_not_published_or_have_started(
    client: Client,
    make_published: MakeEvent,
    status: Event.Status,
    starts_in: timedelta,
) -> None:
    make_published(title='Hidden', status=status, starts_at=timezone.now() + starts_in)
    make_published(title='Shown')

    assert listed(client) == ['Shown']


@pytest.mark.parametrize('login_required_by_default', [False, True])
def test_anonymous_visitor_sees_the_list(
    client: Client,
    settings: Settings,
    make_published: MakeEvent,
    login_required_by_default: bool,
) -> None:
    if login_required_by_default:
        settings.MIDDLEWARE = [*settings.MIDDLEWARE, 'django.contrib.auth.middleware.LoginRequiredMiddleware']
    make_published(title='Jazz Night')

    assert listed(client) == ['Jazz Night']


def test_row_shows_title_venue_start_time_and_seats_left(
    client: Client,
    settings: Settings,
    make_published: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    settings.TIME_ZONE = 'UTC'
    # Next year, so it's always upcoming; a fixed time of day, so the expected text is exact.
    starts_at = datetime(timezone.now().year + 1, 5, 17, 19, 30, tzinfo=UTC)
    event = make_published(title='Jazz Night', venue='Blue Room', starts_at=starts_at, capacity=40)
    fill(event, make_reservation, 27)
    make_reservation(event=event, status=Reservation.Status.CONFIRMED)
    make_reservation(event=event, status=Reservation.Status.CANCELLED)

    response = client.get(reverse('events:event_list'))

    assertContains(response, f'<h2><a href="/events/{event.slug}/">Jazz Night</a></h2>', html=True)
    assertContains(
        response,
        f'<time datetime="{starts_at.isoformat()}">{starts_at:%a} 17 May {starts_at.year}, 19:30</time>',
        html=True,
    )
    assertContains(response, 'Blue Room')
    assertContains(response, '<p class="event-seats">12 of 40 left</p>', html=True)


def test_seats_left_come_from_the_list_query(
    client: Client,
    make_published: MakeEvent,
    make_reservation: MakeReservation,
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    for seats_taken in range(3):
        event = make_published(capacity=5)
        fill(event, make_reservation, seats_taken)

    # One query counts the events for the paginator, one fetches the page with seats_left: none per event.
    with django_assert_num_queries(2):
        response = client.get(reverse('events:event_list'))

    for seats_left in (5, 4, 3):
        assertContains(response, f'{seats_left} of 5 left', count=1)


def test_shows_20_events_per_page(client: Client, make_published: MakeEvent) -> None:
    for n in range(1, 22):
        make_published(title=f'Event {n}', starts_at=in_days(n))

    assert listed(client) == [f'Event {n}' for n in range(1, 21)]
    assert listed(client, page='2') == ['Event 21']


@pytest.mark.parametrize(
    ('page', 'expected'),
    [('3', ['Event 21']), ('two', [f'Event {n}' for n in range(1, 21)])],
    ids=['past-the-end', 'not-a-number'],
)
def test_bad_page_number_shows_nearest_page_instead_of_404(
    client: Client,
    make_published: MakeEvent,
    page: str,
    expected: list[str],
) -> None:
    # A bookmarked page can fall past the end as events start and drop off the list.
    for n in range(1, 22):
        make_published(title=f'Event {n}', starts_at=in_days(n))

    assert listed(client, page=page) == expected


def test_search_matches_title_or_description_ignoring_case(client: Client, make_published: MakeEvent) -> None:
    make_published(title='Jazz Night', starts_at=in_days(1))
    make_published(title='Rock Show', description='Ends with a late-night JAZZ jam.', starts_at=in_days(2))
    make_published(title='Poetry Slam', description='Spoken word.', starts_at=in_days(3))

    assert listed(client, q='jazz') == ['Jazz Night', 'Rock Show']
    assert listed(client, q='  SLAM ') == ['Poetry Slam']


def test_search_ranks_best_match_first_and_title_beats_description(client: Client, make_published: MakeEvent) -> None:
    make_published(title='Rock Show', description='A jazz jam after the set.', starts_at=in_days(1))
    make_published(title='Jazz Night', description='Live music.', starts_at=in_days(2))
    make_published(title='Jazz Jazz Jazz', description='Jazz all night.', starts_at=in_days(3))

    assert listed(client, q='jazz') == ['Jazz Jazz Jazz', 'Jazz Night', 'Rock Show']


def test_search_matches_word_forms_and_ignores_unrelated_words(client: Client, make_published: MakeEvent) -> None:
    make_published(title='Dancing Evening', starts_at=in_days(1))
    make_published(title='Opera Gala', starts_at=in_days(2))

    assert listed(client, q='dance') == ['Dancing Evening']
    assert listed(client, q='the') == []


def test_search_supports_phrases_and_exclusions(client: Client, make_published: MakeEvent) -> None:
    make_published(title='Blue Jazz Night', starts_at=in_days(1))
    make_published(title='Jazz Blue Night', starts_at=in_days(2))
    make_published(title='Rock Night', starts_at=in_days(3))

    assert listed(client, q='"blue jazz"') == ['Blue Jazz Night']
    assert listed(client, q='night -jazz') == ['Rock Night']
    assert listed(client, q='blue or rock') == ['Blue Jazz Night', 'Jazz Blue Night', 'Rock Night']


def test_search_ties_break_by_start_time(client: Client, make_published: MakeEvent) -> None:
    make_published(title='Jazz B', starts_at=in_days(2))
    make_published(title='Jazz A', starts_at=in_days(1))

    assert listed(client, q='jazz') == ['Jazz A', 'Jazz B']


def test_search_ranks_before_has_seats_filter_applies(
    client: Client,
    make_published: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    full = make_published(title='Jazz Jazz', capacity=1, starts_at=in_days(1))
    fill(full, make_reservation, 1)
    make_published(title='Rock', description='jazz', starts_at=in_days(2))
    make_published(title='Jazz', starts_at=in_days(3))

    assert listed(client, q='jazz', has_seats='on') == ['Jazz', 'Rock']


def test_search_orders_by_rank_before_the_existing_order() -> None:
    order_by = str(Event.objects.published().upcoming().search('jazz').query).partition('ORDER BY')[2]

    assert order_by.index('ts_rank') < order_by.index('starts_at') < order_by.index('"id"')


def test_search_matches_with_the_index_operator() -> None:
    # A rank filter can't use the GIN index; only a match with @@ can.
    assert ' @@ ' in str(Event.objects.search('jazz').query)


def test_search_never_shows_hidden_events(client: Client, make_published: MakeEvent) -> None:
    make_published(title='Jazz Draft', status=Event.Status.DRAFT)
    make_published(title='Jazz Gone', starts_at=in_days(-2))
    make_published(title='Jazz Night')

    assert listed(client, q='jazz') == ['Jazz Night']


def test_has_seats_hides_full_events(
    client: Client,
    make_published: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    full = make_published(title='Full', capacity=2, starts_at=in_days(1))
    fill(full, make_reservation, 2)
    last_seat = make_published(title='Last seat', capacity=2, starts_at=in_days(2))
    fill(last_seat, make_reservation, 1)

    assert listed(client) == ['Full', 'Last seat']
    assert listed(client, has_seats='on') == ['Last seat']


def test_search_and_has_seats_combine(
    client: Client,
    make_published: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    full_jazz = make_published(title='Jazz Sold Out', capacity=1, starts_at=in_days(1))
    fill(full_jazz, make_reservation, 1)
    make_published(title='Jazz Night', starts_at=in_days(2))
    make_published(title='Rock Show', starts_at=in_days(3))

    assert listed(client, q='jazz', has_seats='on') == ['Jazz Night']


def test_filters_survive_pagination(
    client: Client,
    make_published: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    for n in range(1, 22):
        make_published(title=f'Jazz {n}', starts_at=in_days(n))
    make_published(title='Rock Show', starts_at=in_days(1.5))
    full_jazz = make_published(title='Jazz Sold Out', capacity=1, starts_at=in_days(2.5))
    fill(full_jazz, make_reservation, 1)

    first = client.get(reverse('events:event_list'), {'q': 'jazz', 'has_seats': 'on'})

    assertContains(first, '<a href="?q=jazz&has_seats=on&page=2" rel="next">Next</a>', html=True)
    # The form shows the filters the page was listed with.
    assertContains(first, 'value="jazz"')
    assertContains(first, '<input type="checkbox" name="has_seats" id="id_has_seats" checked>', html=True)

    second = client.get(reverse('events:event_list'), {'q': 'jazz', 'has_seats': 'on', 'page': '2'})

    assert [event.title for event in second.context['events']] == ['Jazz 21']
    assertContains(second, '<a href="?q=jazz&has_seats=on&page=1" rel="prev">Previous</a>', html=True)


@pytest.mark.parametrize(
    ('params', 'message'),
    [
        ({}, 'No upcoming events yet.'),
        ({'q': 'opera'}, 'No upcoming events match your search.'),
        ({'has_seats': 'on'}, 'No upcoming events match your search.'),
    ],
    ids=['no-filters', 'search', 'has-seats'],
)
def test_empty_list_says_why(client: Client, params: dict[str, str], message: str) -> None:
    response = client.get(reverse('events:event_list'), params)

    assertContains(response, message)
    assertNotContains(response, 'class="event-list"')


def test_search_with_null_character_shows_error_and_no_events(client: Client, make_published: MakeEvent) -> None:
    make_published(title='Jazz Night')

    response = client.get(reverse('events:event_list'), {'q': 'jazz\x00'})

    assert response.status_code == 200
    assert list(response.context['events']) == []
    assert response.context['filter_form'].has_error('q', code='null_characters_not_allowed')


def test_event_text_is_escaped(client: Client, make_published: MakeEvent) -> None:
    make_published(title='<script>alert(1)</script>', venue='<b>Blue</b> Room')

    response = client.get(reverse('events:event_list'))

    assertNotContains(response, '<script>alert(1)</script>')
    assertContains(response, '&lt;script&gt;alert(1)&lt;/script&gt;')
    assertContains(response, '&lt;b&gt;Blue&lt;/b&gt; Room')
