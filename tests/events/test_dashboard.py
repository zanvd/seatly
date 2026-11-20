import re
from datetime import timedelta
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pytest_django import DjangoAssertNumQueries
from pytest_django.asserts import assertInHTML, assertRedirects, assertTemplateUsed

from accounts.models import User
from events.models import Event, Reservation
from tests.factories import MakeEvent, MakeReservation, MakeUser, MakeWaitlistEntry

pytestmark = pytest.mark.django_db

URL = '/dashboard/'

DRAFT = Event.Status.DRAFT
PUBLISHED = Event.Status.PUBLISHED
CANCELLED = Event.Status.CANCELLED
HELD = Reservation.Status.HELD
CONFIRMED = Reservation.Status.CONFIRMED


@pytest.fixture
def owner(make_organizer: MakeUser) -> User:
    return make_organizer()


@pytest.fixture
def make_owned_event(make_event: MakeEvent, owner: User) -> MakeEvent:
    def make(**fields: Any) -> Event:
        return make_event(**{'organizer': owner, 'status': PUBLISHED} | fields)

    return make


def page(client: Client) -> str:
    response = client.get(URL)
    assert response.status_code == 200
    return response.content.decode()


def listed(client: Client) -> list[Event]:
    """The events on the dashboard, in order."""
    response = client.get(URL)
    assert response.status_code == 200
    return [row.event for row in response.context['rows']]


def card(html: str, event: Event) -> str:
    """The event's card."""
    cards: list[str] = re.findall(r'<li class="event-card">.*?</li>', html, re.DOTALL)
    [found] = [c for c in cards if f'id="event-{event.pk}"' in c]
    return found


def edit_link(event: Event) -> str:
    return f'href="{reverse("events:event_edit", args=[event.slug])}"'


def cancel_link(event: Event) -> str:
    return f'href="{reverse("events:event_cancel", args=[event.slug])}"'


def csv_link(event: Event) -> str:
    return f'href="{reverse("events:event_attendees_csv", args=[event.slug])}"'


def stats(*, confirmed: int, held: int, waitlisted: int) -> str:
    return (
        '<dl class="event-stats">'
        f'<div><dt>Confirmed</dt><dd>{confirmed}</dd></div>'
        f'<div><dt>Held</dt><dd>{held}</dd></div>'
        f'<div><dt>Waitlisted</dt><dd>{waitlisted}</dd></div>'
        '</dl>'
    )


# Who gets in


def test_dashboard_is_at_dashboard() -> None:
    assert reverse('events:dashboard') == URL


def test_anonymous_user_is_sent_to_login(client: Client, login_url: str) -> None:
    response = client.get(URL)

    assertRedirects(response, f'{login_url}?next={URL}', fetch_redirect_response=False)


@pytest.mark.parametrize(
    'flags',
    [{}, {'is_staff': True}, {'is_staff': True, 'is_superuser': True}],
    ids=['attendee', 'staff', 'superuser'],
)
def test_users_outside_the_organizers_group_get_403(
    client: Client,
    make_user: MakeUser,
    flags: dict[str, bool],
) -> None:
    user = make_user()
    for name, value in flags.items():
        setattr(user, name, value)
    user.save()
    client.force_login(user)

    response = client.get(URL)

    assert response.status_code == 403


def test_organizer_removed_from_the_organizers_group_gets_403(
    client: Client,
    make_owned_event: MakeEvent,
    owner: User,
) -> None:
    # Their events are still theirs, but the dashboard is for organizers.
    make_owned_event()
    owner.groups.clear()
    client.force_login(owner)

    response = client.get(URL)

    assert response.status_code == 403


def test_organizer_sees_the_dashboard(client: Client, owner: User) -> None:
    client.force_login(owner)

    response = client.get(URL)

    assert response.status_code == 200
    assertTemplateUsed(response, 'events/dashboard.html')
    assertTemplateUsed(response, 'base.html')
    assertInHTML(
        '<header class="page-header"><h1>Dashboard</h1><p class="tagline">How your events are filling up.</p></header>',
        response.content.decode(),
    )


def test_organizer_without_events_is_pointed_to_creating_one(client: Client, owner: User) -> None:
    client.force_login(owner)

    html = page(client)

    assertInHTML(
        f'<p>You haven\'t created any events yet. <a href="{reverse("events:event_create")}">Create one</a>.</p>',
        html,
    )


# Which events


def test_lists_only_the_organizers_own_events_in_any_status(
    client: Client,
    make_organizer: MakeUser,
    make_event: MakeEvent,
    make_owned_event: MakeEvent,
    owner: User,
) -> None:
    mine = [make_owned_event(status=status) for status in (DRAFT, PUBLISHED, CANCELLED)]
    other = make_organizer()
    make_event(organizer=other, status=PUBLISHED, title='Not mine')
    make_event(organizer=other, status=DRAFT, title='Not mine either')
    client.force_login(owner)

    events = listed(client)

    assert sorted(e.pk for e in events) == sorted(e.pk for e in mine)


def test_another_organizers_dashboard_shows_theirs_instead(
    client: Client,
    make_organizer: MakeUser,
    make_event: MakeEvent,
    make_owned_event: MakeEvent,
) -> None:
    make_owned_event(title='Jazz Night')
    other = make_organizer()
    theirs = make_event(organizer=other, status=PUBLISHED, title='Brass Band')
    client.force_login(other)

    assert listed(client) == [theirs]
    assert 'Jazz Night' not in page(client)


def test_events_are_listed_latest_start_first(client: Client, make_owned_event: MakeEvent, owner: User) -> None:
    now = timezone.now()
    soon = make_owned_event(starts_at=now + timedelta(days=1))
    later = make_owned_event(starts_at=now + timedelta(days=30))
    past = make_owned_event(starts_at=now - timedelta(days=10))
    client.force_login(owner)

    assert listed(client) == [later, soon, past]


def test_events_that_start_together_are_listed_latest_created_first(
    client: Client,
    make_owned_event: MakeEvent,
    owner: User,
) -> None:
    starts_at = timezone.now() + timedelta(days=1)
    first, second, third = [make_owned_event(starts_at=starts_at) for _ in range(3)]
    client.force_login(owner)

    assert listed(client) == [third, second, first]


def test_the_page_shows_each_events_details(client: Client, make_owned_event: MakeEvent, owner: User) -> None:
    event = make_owned_event(title='Jazz Night', venue='The Blue Room', status=DRAFT)
    client.force_login(owner)

    html = card(page(client), event)

    assert f'<a href="{reverse("events:event_detail", args=[event.slug])}">Jazz Night</a>' in html
    assert 'The Blue Room' in html
    assert 'Draft' in html


# Counts


def test_counts_each_events_confirmed_held_and_waitlisted(
    client: Client,
    make_owned_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    owner: User,
) -> None:
    busy = make_owned_event(title='Busy')
    quiet = make_owned_event(title='Quiet')
    empty = make_owned_event(title='Empty')
    # Both relations have more than one row, so a join that isn't counted distinctly would multiply them: 2 confirmed
    # and 3 waitlisted would give 6 of each.
    for _ in range(2):
        make_reservation(event=busy, status=CONFIRMED)
    make_reservation(event=busy, status=HELD)
    for _ in range(3):
        make_waitlist_entry(event=busy)
    # Not counted: they hold no seat and wait for none.
    make_reservation(event=busy, status=Reservation.Status.CANCELLED)
    make_reservation(event=busy, status=Reservation.Status.EXPIRED)
    make_reservation(event=quiet, status=CONFIRMED)
    client.force_login(owner)

    html = page(client)

    assertInHTML(stats(confirmed=2, held=1, waitlisted=3), card(html, busy))
    assertInHTML(stats(confirmed=1, held=0, waitlisted=0), card(html, quiet))
    assertInHTML(stats(confirmed=0, held=0, waitlisted=0), card(html, empty))


def test_counts_are_available_on_the_rows(
    client: Client,
    make_owned_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    owner: User,
) -> None:
    event = make_owned_event()
    make_reservation(event=event, status=CONFIRMED)
    make_reservation(event=event, status=HELD)
    make_reservation(event=event, status=HELD)
    make_waitlist_entry(event=event)
    client.force_login(owner)

    [row] = client.get(URL).context['rows']

    assert (row.confirmed, row.held, row.waitlisted) == (1, 2, 1)


def test_a_hold_past_its_expiry_counts_as_held_until_the_job_expires_it(
    client: Client,
    make_owned_event: MakeEvent,
    make_reservation: MakeReservation,
    owner: User,
) -> None:
    event = make_owned_event()
    make_reservation(event=event, status=HELD, expires_at=timezone.now() - timedelta(minutes=1))
    client.force_login(owner)

    assertInHTML(stats(confirmed=0, held=1, waitlisted=0), card(page(client), event))


def test_another_organizers_reservations_are_not_counted(
    client: Client,
    make_organizer: MakeUser,
    make_event: MakeEvent,
    make_owned_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    owner: User,
) -> None:
    mine = make_owned_event()
    theirs = make_event(organizer=make_organizer(), status=PUBLISHED)
    make_reservation(event=theirs, status=CONFIRMED)
    make_waitlist_entry(event=theirs)
    client.force_login(owner)

    assertInHTML(stats(confirmed=0, held=0, waitlisted=0), card(page(client), mine))


# Links


@pytest.mark.parametrize(
    ('fields', 'can_edit', 'can_cancel'),
    [
        ({'status': DRAFT}, True, False),
        ({'status': PUBLISHED}, True, True),
        # Under way: it has started but not ended, and can still be cancelled, such as when it has to stop early.
        (
            {
                'status': PUBLISHED,
                'starts_at': timezone.now() - timedelta(hours=1),
                'ends_at': timezone.now() + timedelta(hours=1),
            },
            True,
            True,
        ),
        # Over, so not cancellable, as on the event's page.
        (
            {'status': PUBLISHED, 'starts_at': timezone.now() - timedelta(hours=3)},
            True,
            False,
        ),
        ({'status': CANCELLED}, False, False),
    ],
    ids=['draft', 'published', 'under-way', 'ended', 'cancelled'],
)
def test_each_event_links_to_the_actions_its_page_offers(
    client: Client,
    make_owned_event: MakeEvent,
    owner: User,
    fields: dict[str, Any],
    can_edit: bool,
    can_cancel: bool,
) -> None:
    event = make_owned_event(**fields)
    client.force_login(owner)

    html = card(page(client), event)

    assert (edit_link(event) in html) is can_edit
    assert (cancel_link(event) in html) is can_cancel
    # Every event has its attendee list, whatever its status.
    assert csv_link(event) in html


def test_a_published_event_links_to_edit_cancel_and_its_csv(
    client: Client,
    make_owned_event: MakeEvent,
    owner: User,
) -> None:
    event = make_owned_event(title='Jazz Night')
    client.force_login(owner)

    html = card(page(client), event)

    assert re.findall(r'<a href="([^"]+)"[^>]*>(Edit|Cancel|Attendee CSV)</a>', html) == [
        (reverse('events:event_edit', args=[event.slug]), 'Edit'),
        (reverse('events:event_cancel', args=[event.slug]), 'Cancel'),
        (reverse('events:event_attendees_csv', args=[event.slug]), 'Attendee CSV'),
    ]


def test_the_navigation_links_to_the_dashboard(client: Client, owner: User) -> None:
    client.force_login(owner)

    assert f'<a href="{URL}">Dashboard</a>' in page(client)


# Queries

# The session, the user, the organizers group and the events with their counts.
DASHBOARD_QUERIES = 4


@pytest.mark.parametrize('events', [1, 10])
def test_dashboard_renders_in_a_fixed_number_of_queries(
    client: Client,
    make_owned_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    owner: User,
    django_assert_num_queries: DjangoAssertNumQueries,
    events: int,
) -> None:
    for _ in range(events):
        event = make_owned_event()
        make_reservation(event=event, status=CONFIRMED)
        make_reservation(event=event, status=HELD)
        make_waitlist_entry(event=event)
    client.force_login(owner)

    with django_assert_num_queries(DASHBOARD_QUERIES):
        response = client.get(URL)

    assert response.status_code == 200
    assert len(response.context['rows']) == events
