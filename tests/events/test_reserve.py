import re
from datetime import datetime, timedelta

import pytest
from django.contrib.messages import get_messages
from django.http import HttpRequest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pytest_django import Settings
from pytest_django.asserts import assertInHTML, assertRedirects

from accounts.models import User
from events import views
from events.models import Event, Reservation, WaitlistEntry
from events.services import reserve
from tests.factories import MakeEvent, MakeReservation, MakeUser, MakeWaitlistEntry

pytestmark = pytest.mark.django_db

PUBLISHED = Event.Status.PUBLISHED
HELD = Reservation.Status.HELD
CONFIRMED = Reservation.Status.CONFIRMED

FULL_MESSAGE = ('warning', 'Sorry, this event is full. You can join the waitlist instead.')
NOT_OPEN_MESSAGE = ('error', "This event can't be reserved.")


@pytest.fixture
def owner(make_organizer: MakeUser) -> User:
    return make_organizer()


@pytest.fixture
def attendee(make_user: MakeUser) -> User:
    return make_user()


@pytest.fixture
def event(make_event: MakeEvent, owner: User) -> Event:
    return make_event(organizer=owner, title='Jazz Night', capacity=2, status=PUBLISHED)


def detail_url(event: Event) -> str:
    return reverse('events:event_detail', args=[event.slug])


def reserve_url(event: Event) -> str:
    return reverse('events:event_reserve', args=[event.slug])


def flashed(request: HttpRequest) -> list[tuple[str, str]]:
    return [(message.level_tag, str(message)) for message in get_messages(request)]


def booking_section(html: str) -> str:
    """The page's booking section, or '' if it has none."""
    match = re.search(r'<section class="event-booking".*?</section>', html, re.DOTALL)
    return match.group() if match else ''


def fill(event: Event, make_reservation: MakeReservation) -> None:
    for _ in range(event.capacity):
        make_reservation(event=event, status=CONFIRMED)


def test_reserve_url() -> None:
    assert reverse('events:event_reserve', args=['jazz-night']) == '/events/jazz-night/reserve/'


# Reserving


def test_attendee_reserves_a_seat(
    client: Client,
    settings: Settings,
    frozen_now: datetime,
    attendee: User,
    event: Event,
) -> None:
    settings.SEAT_HOLD_MINUTES = 10
    client.force_login(attendee)

    response = client.post(reserve_url(event))

    assertRedirects(response, detail_url(event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [('success', 'Seat held for 10 minutes.')]
    reservation = Reservation.objects.get()
    assert (reservation.event, reservation.user, reservation.status) == (event, attendee, HELD)
    assert reservation.expires_at == frozen_now + timedelta(minutes=10)


def test_event_page_shows_the_message_and_the_countdown(
    client: Client,
    settings: Settings,
    frozen_now: datetime,
    attendee: User,
    event: Event,
) -> None:
    # As in the definition-of-done check, with SEAT_HOLD_MINUTES=1.
    settings.SEAT_HOLD_MINUTES = 1
    client.force_login(attendee)

    response = client.post(reserve_url(event), follow=True)

    html = response.content.decode()
    assertInHTML('<div class="message message-success" role="status">Seat held for 1 minute.</div>', html)
    assertInHTML(
        '<p class="hold-countdown">Time left: <span role="timer" data-seconds-left="60">1:00</span></p>',
        booking_section(html),
    )
    assertInHTML('<p class="event-seats">1 of 2 left</p>', html)


def test_hold_made_shortly_before_the_event_starts_ends_as_it_starts(
    client: Client,
    settings: Settings,
    frozen_now: datetime,
    make_event: MakeEvent,
    owner: User,
    attendee: User,
) -> None:
    # From then on the hold can't be confirmed, so the page counts down to the start rather than past it.
    settings.SEAT_HOLD_MINUTES = 10
    event = make_event(organizer=owner, capacity=2, starts_at=frozen_now + timedelta(minutes=3), status=PUBLISHED)
    client.force_login(attendee)

    response = client.post(reserve_url(event), follow=True)

    html = response.content.decode()
    assertInHTML('<div class="message message-success" role="status">Seat held until the event starts.</div>', html)
    assertInHTML(
        '<p class="hold-countdown">Time left: <span role="timer" data-seconds-left="180">3:00</span></p>',
        booking_section(html),
    )
    assert Reservation.objects.get().expires_at == event.starts_at


def test_reserving_takes_the_attendee_off_the_waitlist(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    event: Event,
) -> None:
    # A seat freed up while they were on the waitlist.
    make_waitlist_entry(event=event, user=attendee)
    client.force_login(attendee)

    response = client.post(reserve_url(event))

    assert flashed(response.wsgi_request)[0][0] == 'success'
    assert Reservation.objects.filter(event=event, user=attendee, status=HELD).exists()
    assert not WaitlistEntry.objects.filter(event=event, user=attendee).exists()


def test_owner_can_reserve_a_seat_at_their_own_event(client: Client, owner: User, event: Event) -> None:
    client.force_login(owner)

    response = client.post(reserve_url(event))

    assert flashed(response.wsgi_request)[0][0] == 'success'
    assert Reservation.objects.filter(event=event, user=owner, status=HELD).exists()


# A full event


def test_full_event_offers_the_waitlist(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    fill(event, make_reservation)
    client.force_login(attendee)

    response = client.post(reserve_url(event), follow=True)

    assertRedirects(response, detail_url(event))
    assert flashed(response.wsgi_request) == [FULL_MESSAGE]
    section = booking_section(response.content.decode())
    assertInHTML('<button type="submit">Join the waitlist</button>', section)
    assert 'Reserve' not in section
    assert not Reservation.objects.filter(user=attendee).exists()


def test_full_event_keeps_the_waitlisted_attendees_place(
    client: Client,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    event: Event,
) -> None:
    # The page offered them a free seat, and someone else took it first.
    make_waitlist_entry(event=event, user=attendee)
    fill(event, make_reservation)
    client.force_login(attendee)

    response = client.post(reserve_url(event), follow=True)

    assert flashed(response.wsgi_request) == [
        ('warning', 'Sorry, this event is full. You keep your place on the waitlist.'),
    ]
    assertInHTML("<p>You're number 1 on the waitlist.</p>", booking_section(response.content.decode()))
    assert WaitlistEntry.objects.filter(event=event, user=attendee).exists()


# Reserving twice


@pytest.mark.parametrize('status', [HELD, CONFIRMED])
def test_reserving_twice_says_so(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    status: str,
) -> None:
    # Such as from a second click on the button.
    reservation = make_reservation(event=event, user=attendee, status=status)
    client.force_login(attendee)

    response = client.post(reserve_url(event))

    assertRedirects(response, detail_url(event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [('info', 'You already have a reservation for this event.')]
    assert list(Reservation.objects.filter(user=attendee)) == [reservation]


def test_reserving_twice_says_so_when_the_attendees_seat_is_the_last(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    # Their own hold fills the event: they're told they have a seat, not offered the waitlist.
    make_reservation(event=event, status=CONFIRMED)
    make_reservation(event=event, user=attendee)
    client.force_login(attendee)

    response = client.post(reserve_url(event))

    assert flashed(response.wsgi_request) == [('info', 'You already have a reservation for this event.')]


def test_second_reserve_in_a_row_says_so(client: Client, attendee: User, event: Event) -> None:
    client.force_login(attendee)

    client.post(reserve_url(event))
    response = client.post(reserve_url(event))

    assert response.status_code == 302
    # After the first's message, which no page has shown yet.
    assert flashed(response.wsgi_request)[-1] == ('info', 'You already have a reservation for this event.')
    assert Reservation.objects.filter(user=attendee).count() == 1


# Events that can't be reserved


@pytest.mark.parametrize(
    ('status', 'starts_in', 'ends_in'),
    [
        (Event.Status.DRAFT, timedelta(days=1), timedelta(days=1, hours=2)),
        (Event.Status.CANCELLED, timedelta(days=1), timedelta(days=1, hours=2)),
        (PUBLISHED, -timedelta(hours=1), timedelta(hours=1)),
        (PUBLISHED, -timedelta(hours=3), -timedelta(hours=1)),
    ],
    ids=['draft', 'cancelled', 'under-way', 'ended'],
)
def test_event_that_is_not_open_cannot_be_reserved(
    client: Client,
    make_event: MakeEvent,
    owner: User,
    status: str,
    starts_in: timedelta,
    ends_in: timedelta,
) -> None:
    # The owner, so that their draft isn't a 404.
    now = timezone.now()
    event = make_event(organizer=owner, status=status, starts_at=now + starts_in, ends_at=now + ends_in)
    client.force_login(owner)

    response = client.post(reserve_url(event))

    assertRedirects(response, detail_url(event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [NOT_OPEN_MESSAGE]
    assert not Reservation.objects.exists()


def test_event_that_starts_now_cannot_be_reserved(
    client: Client,
    frozen_now: datetime,
    make_event: MakeEvent,
    attendee: User,
) -> None:
    event = make_event(starts_at=frozen_now, status=PUBLISHED)
    client.force_login(attendee)

    response = client.post(reserve_url(event))

    assert flashed(response.wsgi_request) == [NOT_OPEN_MESSAGE]
    assert not Reservation.objects.exists()


def test_event_cancelled_since_the_page_was_shown_cannot_be_reserved(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    attendee: User,
    event: Event,
) -> None:
    # reserve() goes by the stored event, not the one the view looked up.
    def cancelled_first(user: User, event: Event) -> Reservation:
        Event.objects.filter(pk=event.pk).update(status=Event.Status.CANCELLED)
        return reserve(user, event)

    monkeypatch.setattr(views, 'reserve', cancelled_first)
    client.force_login(attendee)

    response = client.post(reserve_url(event))

    assert flashed(response.wsgi_request) == [NOT_OPEN_MESSAGE]
    assert not Reservation.objects.exists()


@pytest.mark.parametrize('role', ['attendee', 'another_organizer'])
def test_someone_elses_draft_is_404_like_a_missing_event(
    client: Client,
    make_user: MakeUser,
    make_organizer: MakeUser,
    make_event: MakeEvent,
    owner: User,
    role: str,
) -> None:
    # Anything else would confirm that a draft with that slug exists, which its event page hides.
    draft = make_event(organizer=owner)
    client.force_login(make_organizer() if role == 'another_organizer' else make_user())

    missing = client.post(reverse('events:event_reserve', args=['no-such-event']))
    hidden = client.post(reserve_url(draft))

    assert hidden.status_code == missing.status_code == 404
    assert hidden.content == missing.content
    assert not Reservation.objects.exists()


def test_draft_is_404_for_owner_no_longer_an_organizer(client: Client, make_event: MakeEvent, owner: User) -> None:
    draft = make_event(organizer=owner)
    owner.groups.clear()
    client.force_login(owner)

    response = client.post(reserve_url(draft))

    assert response.status_code == 404
    assert not Reservation.objects.exists()


def test_reserving_event_deleted_after_its_lookup_is_404(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    attendee: User,
    event: Event,
) -> None:
    # Such as in the admin, between the view's lookup and the reservation.
    def deleted_first(user: User, event: Event) -> Reservation:
        Event.objects.filter(pk=event.pk).delete()
        return reserve(user, event)

    monkeypatch.setattr(views, 'reserve', deleted_first)
    client.force_login(attendee)

    response = client.post(reserve_url(event))

    assert response.status_code == 404


# Access


def test_reserve_is_post_only(client: Client, attendee: User, event: Event) -> None:
    client.force_login(attendee)

    response = client.get(reserve_url(event))

    assert response.status_code == 405
    assert not Reservation.objects.exists()


@pytest.mark.parametrize('method', ['get', 'post'])
def test_visitor_is_sent_to_log_in_and_back_to_the_event(
    client: Client,
    login_url: str,
    event: Event,
    method: str,
) -> None:
    # Back to the event's page, not to the reserve URL, which a GET after logging in would get a 405 from.
    response = getattr(client, method)(reserve_url(event))

    assertRedirects(response, f'{login_url}?next={detail_url(event)}', fetch_redirect_response=False)
    assert not Reservation.objects.exists()


def test_visitor_is_sent_back_to_the_event_when_login_is_required_by_default(
    client: Client,
    settings: Settings,
    login_url: str,
    event: Event,
) -> None:
    # The middleware leaves the view to its own login check, so the redirect still comes back to the event's page.
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, 'django.contrib.auth.middleware.LoginRequiredMiddleware']

    response = client.post(reserve_url(event))

    assertRedirects(response, f'{login_url}?next={detail_url(event)}', fetch_redirect_response=False)
    assert not Reservation.objects.exists()


def test_visitor_is_sent_to_log_in_without_the_event_being_looked_up(client: Client, login_url: str) -> None:
    # So a visitor can't tell a draft or a missing slug from an event.
    response = client.post(reverse('events:event_reserve', args=['no-such-event']))

    assertRedirects(response, f'{login_url}?next=/events/no-such-event/', fetch_redirect_response=False)


def test_reserve_needs_csrf_token(attendee: User, event: Event) -> None:
    client = Client(enforce_csrf_checks=True)
    client.force_login(attendee)

    response = client.post(reserve_url(event))

    assert response.status_code == 403
    assert not Reservation.objects.exists()


def test_reserve_form_on_the_event_page_reserves(attendee: User, event: Event) -> None:
    # Submitted as a browser would: to the form's action, with the token from the page and the cookie it set.
    client = Client(enforce_csrf_checks=True)
    client.force_login(attendee)
    section = booking_section(client.get(detail_url(event)).content.decode())
    form = re.search(
        r'<form method="post" action="([^"]+)">.*?name="csrfmiddlewaretoken" value="([^"]+)"',
        section,
        re.DOTALL,
    )
    assert form is not None

    response = client.post(form[1], {'csrfmiddlewaretoken': form[2]})

    assertRedirects(response, detail_url(event), fetch_redirect_response=False)
    assert Reservation.objects.filter(event=event, user=attendee, status=HELD).exists()
