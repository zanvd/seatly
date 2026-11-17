import re
from collections.abc import Callable
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.messages import get_messages
from django.core.mail import EmailMessage
from django.http import HttpRequest
from django.test import Client
from django.urls import reverse
from pytest_django import DjangoCaptureOnCommitCallbacks, Settings
from pytest_django.asserts import assertInHTML, assertRedirects, assertTemplateUsed

from accounts.models import User
from events import services, views
from events.models import Event, Reservation
from events.services import cancel, confirm
from tests.factories import MakeEvent, MakeReservation, MakeUser

pytestmark = pytest.mark.django_db

PUBLISHED = Event.Status.PUBLISHED
HELD = Reservation.Status.HELD
CONFIRMED = Reservation.Status.CONFIRMED
CANCELLED = Reservation.Status.CANCELLED
EXPIRED = Reservation.Status.EXPIRED

EXPIRED_MESSAGE = ('error', 'Sorry, your hold expired before you confirmed it, so the seat is no longer yours.')
STARTED_MESSAGE = ('error', "This event has already started, so your reservation can't be changed.")


@pytest.fixture
def owner(make_organizer: MakeUser) -> User:
    return make_organizer()


@pytest.fixture
def attendee(make_user: MakeUser) -> User:
    return make_user()


@pytest.fixture
def event(make_event: MakeEvent, owner: User) -> Event:
    return make_event(organizer=owner, title='Jazz Night', capacity=2, status=PUBLISHED)


@pytest.fixture
def promotions(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Event, int]]:
    """Record each promote_waitlist() call: the event, and the seats it had left at that moment."""
    calls: list[tuple[Event, int]] = []

    def record(event: Event) -> None:
        calls.append((event, Event.objects.with_seats_left().get(pk=event.pk).seats_left))

    monkeypatch.setattr(services, 'promote_waitlist', record)
    return calls


@pytest.fixture
def hold(frozen_now: datetime, make_reservation: MakeReservation, attendee: User, event: Event) -> Reservation:
    """The attendee's hold on a seat, with 10 minutes left."""
    return make_reservation(event=event, user=attendee, expires_at=frozen_now + timedelta(minutes=10))


def detail_url(event: Event) -> str:
    return reverse('events:event_detail', args=[event.slug])


def confirm_url(reservation: Reservation | int) -> str:
    return reverse('events:reservation_confirm', args=[getattr(reservation, 'pk', reservation)])


def cancel_url(reservation: Reservation | int) -> str:
    return reverse('events:reservation_cancel', args=[getattr(reservation, 'pk', reservation)])


URLS = {'confirm': confirm_url, 'cancel': cancel_url}


def flashed(request: HttpRequest) -> list[tuple[str, str]]:
    return [(message.level_tag, str(message)) for message in get_messages(request)]


def booking_section(html: str) -> str:
    """The page's booking section, or '' if it has none."""
    match = re.search(r'<section class="event-booking".*?</section>', html, re.DOTALL)
    return match.group() if match else ''


def main_content(html: str) -> str:
    """The page's main element, without the header and its Log out form."""
    match = re.search(r'<main id="content">.*?</main>', html, re.DOTALL)
    assert match is not None
    return match.group()


def stored(reservation: Reservation) -> Reservation:
    return Reservation.objects.get(pk=reservation.pk)


def test_confirm_and_cancel_urls() -> None:
    assert reverse('events:reservation_confirm', args=[5]) == '/reservations/5/confirm/'
    assert reverse('events:reservation_cancel', args=[5]) == '/reservations/5/cancel/'


# Confirming


def test_attendee_confirms_their_hold(
    client: Client,
    frozen_now: datetime,
    attendee: User,
    event: Event,
    hold: Reservation,
) -> None:
    client.force_login(attendee)

    response = client.post(confirm_url(hold))

    assertRedirects(response, detail_url(event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [('success', "Seat confirmed. We're emailing you a confirmation.")]
    confirmed = stored(hold)
    assert (confirmed.status, confirmed.confirmed_at) == (CONFIRMED, frozen_now)


def test_confirming_emails_the_attendee(
    client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    attendee: User,
    hold: Reservation,
) -> None:
    client.force_login(attendee)

    with django_capture_on_commit_callbacks(execute=True):
        client.post(confirm_url(hold))

    [message] = mailoutbox
    assert message.to == [attendee.email]
    assert message.subject == 'Seat confirmed: Jazz Night'


def test_event_page_shows_the_confirmed_seat(client: Client, attendee: User, hold: Reservation) -> None:
    client.force_login(attendee)

    response = client.post(confirm_url(hold), follow=True)

    html = response.content.decode()
    assertInHTML(
        '<div class="message message-success" role="status">Seat confirmed. We\'re emailing you a confirmation.</div>',
        html,
    )
    section = booking_section(html)
    assertInHTML('<p>Your seat is confirmed.</p>', section)
    assert 'Confirm my seat' not in section
    assertInHTML(f'<a href="{cancel_url(hold)}">Cancel reservation</a>', section)


@pytest.mark.parametrize('expired_for', [timedelta(0), timedelta(minutes=1)], ids=['at-expires-at', 'after'])
def test_confirming_after_expires_at_shows_an_error_and_the_seat_is_gone(
    client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    frozen_now: datetime,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    expired_for: timedelta,
) -> None:
    # The expiry job hasn't marked it expired yet.
    reservation = make_reservation(event=event, user=attendee, expires_at=frozen_now - expired_for)
    client.force_login(attendee)

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(confirm_url(reservation), follow=True)

    assertRedirects(response, detail_url(event))
    assert flashed(response.wsgi_request) == [EXPIRED_MESSAGE]
    assert stored(reservation).status == EXPIRED
    # The seat counts as free again, and the attendee can try for one like anyone else.
    section = booking_section(response.content.decode())
    assertInHTML('<p class="event-seats">2 of 2 left</p>', section)
    assertInHTML('<button type="submit">Reserve a seat</button>', section)
    assert mailoutbox == []


def test_confirming_after_expires_at_gives_the_seat_to_the_waitlist(
    client: Client,
    promotions: list[tuple[Event, int]],
    frozen_now: datetime,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    reservation = make_reservation(event=event, user=attendee, expires_at=frozen_now)
    client.force_login(attendee)

    client.post(confirm_url(reservation))

    # Once, with the seat already freed.
    assert promotions == [(event, 2)]


def test_confirming_a_hold_marked_expired_shows_the_error(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    # By the expiry job.
    reservation = make_reservation(event=event, user=attendee, status=EXPIRED)
    client.force_login(attendee)

    response = client.post(confirm_url(reservation))

    assertRedirects(response, detail_url(event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [EXPIRED_MESSAGE]
    assert stored(reservation).status == EXPIRED


def test_confirming_twice_says_so(
    client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    attendee: User,
    event: Event,
    hold: Reservation,
) -> None:
    # Such as from a second click on the button.
    client.force_login(attendee)

    with django_capture_on_commit_callbacks(execute=True):
        client.post(confirm_url(hold))
        response = client.post(confirm_url(hold))

    assertRedirects(response, detail_url(event), fetch_redirect_response=False)
    # After the first's message, which no page has shown yet.
    assert flashed(response.wsgi_request)[-1] == ('info', 'Your seat is already confirmed.')
    assert stored(hold).status == CONFIRMED
    assert len(mailoutbox) == 1


def test_confirming_a_cancelled_reservation_says_so(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    # Such as from a page left open in another tab.
    reservation = make_reservation(event=event, user=attendee, status=CANCELLED)
    client.force_login(attendee)

    response = client.post(confirm_url(reservation))

    assert flashed(response.wsgi_request) == [('error', "This reservation was cancelled, so it can't be confirmed.")]
    assert stored(reservation).status == CANCELLED


# Cancelling


@pytest.mark.parametrize('status', [HELD, CONFIRMED])
def test_attendee_cancels_their_reservation_and_frees_the_seat(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    status: str,
) -> None:
    reservation = make_reservation(event=event, user=attendee, status=status)
    client.force_login(attendee)

    response = client.post(cancel_url(reservation), follow=True)

    assertRedirects(response, detail_url(event))
    assert flashed(response.wsgi_request) == [('success', 'Reservation cancelled.')]
    assert stored(reservation).status == CANCELLED
    section = booking_section(response.content.decode())
    assertInHTML('<p class="event-seats">2 of 2 left</p>', section)
    assertInHTML('<button type="submit">Reserve a seat</button>', section)


@pytest.mark.parametrize('status', [HELD, CONFIRMED])
def test_cancelling_gives_the_seat_to_the_waitlist(
    client: Client,
    promotions: list[tuple[Event, int]],
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    status: str,
) -> None:
    make_reservation(event=event, status=CONFIRMED)  # someone else's
    reservation = make_reservation(event=event, user=attendee, status=status)
    client.force_login(attendee)

    client.post(cancel_url(reservation))

    # Once, with the seat already freed.
    assert promotions == [(event, 1)]


def test_cancelling_twice_says_so(client: Client, attendee: User, event: Event, hold: Reservation) -> None:
    # Such as from a second click on the button.
    client.force_login(attendee)

    client.post(cancel_url(hold))
    response = client.post(cancel_url(hold))

    assertRedirects(response, detail_url(event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request)[-1] == ('info', 'This reservation was already cancelled.')
    assert stored(hold).status == CANCELLED


@pytest.mark.parametrize('marked', [True, False], ids=['marked-expired', 'past-expires-at'])
def test_cancelling_an_expired_hold_says_so_and_leaves_it_expired(
    client: Client,
    promotions: list[tuple[Event, int]],
    frozen_now: datetime,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    marked: bool,
) -> None:
    # Whether or not the expiry job has marked it yet: the seat went when the hold ran out, not by the user's choice.
    if marked:
        reservation = make_reservation(event=event, user=attendee, status=EXPIRED)
    else:
        reservation = make_reservation(event=event, user=attendee, expires_at=frozen_now - timedelta(minutes=1))
    client.force_login(attendee)

    response = client.post(cancel_url(reservation), follow=True)

    assert flashed(response.wsgi_request) == [
        ('info', 'Your hold had already expired, so there was nothing to cancel.'),
    ]
    assert stored(reservation).status == EXPIRED
    assertInHTML('<p class="event-seats">2 of 2 left</p>', booking_section(response.content.decode()))
    # Given to the waitlist once: here if it wasn't marked yet, and by the expiry job otherwise.
    assert promotions == ([] if marked else [(event, 2)])


def test_cancelling_sends_no_confirmation_email(
    client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    attendee: User,
    hold: Reservation,
) -> None:
    client.force_login(attendee)

    with django_capture_on_commit_callbacks(execute=True):
        client.post(cancel_url(hold))

    assert mailoutbox == []


# Once the event has started


@pytest.fixture
def started(make_event: MakeEvent, frozen_now: datetime, owner: User) -> Event:
    """An event under way."""
    return make_event(
        organizer=owner,
        starts_at=frozen_now - timedelta(hours=1),
        ends_at=frozen_now + timedelta(hours=1),
        status=PUBLISHED,
    )


@pytest.mark.parametrize(('action', 'status'), [('confirm', HELD), ('cancel', HELD), ('cancel', CONFIRMED)])
def test_reservation_cannot_change_once_the_event_has_started(
    client: Client,
    promotions: list[tuple[Event, int]],
    make_reservation: MakeReservation,
    attendee: User,
    started: Event,
    action: str,
    status: str,
) -> None:
    # Such as from a page left open since before it started. The page offers no actions by now, and a confirmed
    # reservation records who came.
    reservation = make_reservation(event=started, user=attendee, status=status)
    client.force_login(attendee)

    response = client.post(URLS[action](reservation))

    assertRedirects(response, detail_url(started), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [STARTED_MESSAGE]
    assert stored(reservation).status == status
    assert promotions == []


def test_reservation_cannot_change_once_the_event_has_ended(
    client: Client,
    make_event: MakeEvent,
    frozen_now: datetime,
    make_reservation: MakeReservation,
    attendee: User,
) -> None:
    # A confirmed reservation for it records that they came.
    event = make_event(
        starts_at=frozen_now - timedelta(hours=3),
        ends_at=frozen_now - timedelta(hours=1),
        status=PUBLISHED,
    )
    reservation = make_reservation(event=event, user=attendee, status=CONFIRMED)
    client.force_login(attendee)

    response = client.post(cancel_url(reservation))

    assert flashed(response.wsgi_request) == [STARTED_MESSAGE]
    assert stored(reservation).status == CONFIRMED


# The page that asks to confirm a cancel


@pytest.mark.parametrize(
    ('status', 'says'),
    [
        (HELD, "The seat we're holding for you goes to someone else."),
        (CONFIRMED, 'Your confirmed seat goes to someone else.'),
    ],
)
def test_cancel_page_asks_to_confirm(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    status: str,
    says: str,
) -> None:
    reservation = make_reservation(event=event, user=attendee, status=status)
    client.force_login(attendee)

    response = client.get(cancel_url(reservation))

    assert response.status_code == 200
    assertTemplateUsed(response, 'events/reservation_cancel.html')
    html = response.content.decode()
    assertInHTML('<h1>Cancel your reservation for Jazz Night?</h1>', html)
    assert ' '.join(says.split()) in ' '.join(html.split())
    assert f'<form class="confirm-actions" method="post" action="{cancel_url(reservation)}">' in html
    assertInHTML('<button type="submit">Cancel reservation</button>', html)
    assertInHTML(f'<a href="{detail_url(event)}">Keep it</a>', html)
    # Asking changes nothing.
    assert stored(reservation).status == status


def test_cancel_page_answers_head_and_options(client: Client, attendee: User, hold: Reservation) -> None:
    # As a TemplateView's page does, such as the page that asks to confirm cancelling an event.
    client.force_login(attendee)

    head = client.head(cancel_url(hold))
    options = client.options(cancel_url(hold))

    assert (head.status_code, head.content) == (200, b'')
    assert (options.status_code, options.headers['Allow']) == (200, 'GET, POST, HEAD, OPTIONS')
    assert stored(hold).status == HELD


def test_cancel_page_escapes_the_title(
    client: Client,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    attendee: User,
) -> None:
    event = make_event(title='<b>Jazz</b> Night', status=PUBLISHED)
    reservation = make_reservation(event=event, user=attendee)
    client.force_login(attendee)

    html = client.get(cancel_url(reservation)).content.decode()

    assert '&lt;b&gt;Jazz&lt;/b&gt; Night' in html
    assert '<b>Jazz</b>' not in html


@pytest.mark.parametrize('back', [None, 'my_reservations'], ids=['no-back', 'back'])
@pytest.mark.parametrize('state', ['cancelled', 'expired', 'hold-past-expires-at', 'event-started'])
def test_cancel_page_for_a_reservation_that_cannot_be_cancelled_goes_back_to_the_event(
    client: Client,
    frozen_now: datetime,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    started: Event,
    state: str,
    back: str | None,
) -> None:
    # Nothing to confirm: the event's page says why, so it goes there even from a page that names itself in back.
    if state == 'cancelled':
        reservation = make_reservation(event=event, user=attendee, status=CANCELLED)
    elif state == 'expired':
        reservation = make_reservation(event=event, user=attendee, status=EXPIRED)
    elif state == 'hold-past-expires-at':
        reservation = make_reservation(event=event, user=attendee, expires_at=frozen_now)
    else:
        reservation = make_reservation(event=started, user=attendee, status=CONFIRMED)
    status = reservation.status
    client.force_login(attendee)

    response = client.get(cancel_url(reservation), {} if back is None else {'back': back})

    assertRedirects(response, detail_url(reservation.event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == []
    # A GET changes nothing, not even a hold past its expires_at.
    assert stored(reservation).status == status


# Going back to the page named in back


def my_reservations_url() -> str:
    return reverse('events:my_reservations')


@pytest.mark.parametrize('action', URLS)
@pytest.mark.parametrize(
    ('back', 'to_my_reservations'),
    [('my_reservations', True), (None, False), ('https://example.com/', False), ('/me/reservations/', False)],
    ids=['my-reservations', 'none', 'url', 'path'],
)
def test_change_goes_back_to_the_page_back_names_else_to_the_event(
    client: Client,
    attendee: User,
    event: Event,
    hold: Reservation,
    action: str,
    back: str | None,
    to_my_reservations: bool,
) -> None:
    # Only a name from a closed set counts, not a URL or path, so the field can't send anyone to another site.
    client.force_login(attendee)

    response = client.post(URLS[action](hold), {} if back is None else {'back': back})

    expected = my_reservations_url() if to_my_reservations else detail_url(event)
    assertRedirects(response, expected, fetch_redirect_response=False)


def test_refused_change_goes_back_too(
    client: Client,
    frozen_now: datetime,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    # Such as confirming a hold that has expired since My reservations was shown, which then shows it as expired.
    hold = make_reservation(event=event, user=attendee, expires_at=frozen_now)
    client.force_login(attendee)

    response = client.post(confirm_url(hold), {'back': 'my_reservations'})

    assertRedirects(response, my_reservations_url(), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [EXPIRED_MESSAGE]


def test_cancel_page_passes_back_on(client: Client, attendee: User, hold: Reservation) -> None:
    client.force_login(attendee)

    html = client.get(cancel_url(hold), {'back': 'my_reservations'}).content.decode()

    assertInHTML('<input type="hidden" name="back" value="my_reservations">', html)
    # Keeping it goes back there too.
    assertInHTML(f'<a href="{my_reservations_url()}">Keep it</a>', html)


@pytest.mark.parametrize('back', ['https://example.com/', '/me/reservations/'], ids=['url', 'path'])
def test_cancel_page_ignores_a_back_it_does_not_know(
    client: Client,
    attendee: User,
    event: Event,
    hold: Reservation,
    back: str,
) -> None:
    client.force_login(attendee)

    html = client.get(cancel_url(hold), {'back': back}).content.decode()

    assert 'name="back"' not in html
    assertInHTML(f'<a href="{detail_url(event)}">Keep it</a>', html)


def test_visitor_comes_back_to_the_cancel_page_with_its_back(client: Client, login_url: str, hold: Reservation) -> None:
    response = client.get(cancel_url(hold), {'back': 'my_reservations'})

    assert response.status_code == 302
    location = urlsplit(response['Location'])
    assert location.path == login_url
    assert parse_qs(location.query) == {'next': [f'{cancel_url(hold)}?back=my_reservations']}


# Access


@pytest.mark.parametrize(('action', 'method'), [('confirm', 'post'), ('cancel', 'post'), ('cancel', 'get')])
@pytest.mark.parametrize('role', ['another_attendee', 'event_owner', 'superuser'])
def test_someone_elses_reservation_is_404_like_a_missing_one(
    client: Client,
    make_user: MakeUser,
    owner: User,
    hold: Reservation,
    action: str,
    method: str,
    role: str,
) -> None:
    # Anything else would tell them the reservation exists.
    if role == 'event_owner':
        user = owner
    else:
        user = make_user()
        user.is_staff = user.is_superuser = role == 'superuser'
        user.save(update_fields=['is_staff', 'is_superuser'])
    client.force_login(user)
    url, send = URLS[action], getattr(client, method)

    missing = send(url(hold.pk + 1000))
    hidden = send(url(hold))

    assert hidden.status_code == missing.status_code == 404
    assert hidden.content == missing.content
    unchanged = stored(hold)
    assert (unchanged.status, unchanged.confirmed_at) == (HELD, None)


def test_confirm_is_post_only(client: Client, attendee: User, hold: Reservation) -> None:
    client.force_login(attendee)

    response = client.get(confirm_url(hold))

    assert response.status_code == 405
    assert stored(hold).status == HELD


def after_login(login_url: str, action: str, reservation: Reservation | int) -> str:
    """Where a visitor is sent: to log in, and then to the cancel page, or, from confirm, the default page."""
    # Confirm only takes a POST, which a GET after logging in would get a 405 from.
    return f'{login_url}?next={cancel_url(reservation)}' if action == 'cancel' else login_url


@pytest.mark.parametrize('method', ['get', 'post'])
@pytest.mark.parametrize('action', URLS)
def test_visitor_is_sent_to_log_in_without_the_reservation_being_looked_up(
    client: Client,
    login_url: str,
    hold: Reservation,
    action: str,
    method: str,
) -> None:
    # The same for a missing reservation, so a visitor can't tell them apart.
    url = URLS[action]

    existing = getattr(client, method)(url(hold))
    missing = getattr(client, method)(url(hold.pk + 1000))

    assertRedirects(existing, after_login(login_url, action, hold), fetch_redirect_response=False)
    assertRedirects(missing, after_login(login_url, action, hold.pk + 1000), fetch_redirect_response=False)
    assert stored(hold).status == HELD


@pytest.mark.parametrize('action', URLS)
def test_visitor_is_sent_to_log_in_when_login_is_required_by_default(
    client: Client,
    settings: Settings,
    login_url: str,
    hold: Reservation,
    action: str,
) -> None:
    # The middleware leaves the view to its own login check, so it doesn't send the visitor back to the confirm URL.
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, 'django.contrib.auth.middleware.LoginRequiredMiddleware']

    response = client.post(URLS[action](hold))

    assertRedirects(response, after_login(login_url, action, hold), fetch_redirect_response=False)
    assert stored(hold).status == HELD


@pytest.mark.parametrize('action', URLS)
def test_needs_csrf_token(attendee: User, hold: Reservation, action: str) -> None:
    client = Client(enforce_csrf_checks=True)
    client.force_login(attendee)

    response = client.post(URLS[action](hold))

    assert response.status_code == 403
    assert stored(hold).status == HELD


@pytest.mark.parametrize(('action', 'change'), [('confirm', confirm), ('cancel', cancel)])
def test_reservation_deleted_after_its_lookup_is_404(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    attendee: User,
    hold: Reservation,
    action: str,
    change: Callable[[Reservation], None],
) -> None:
    # Such as in the admin, between the view's lookup and the change.
    def deleted_first(reservation: Reservation) -> None:
        Reservation.objects.filter(pk=reservation.pk).delete()
        change(reservation)

    monkeypatch.setattr(views, action, deleted_first)
    client.force_login(attendee)

    response = client.post(URLS[action](hold))

    assert response.status_code == 404


def submit_form(client: Client, html: str) -> str:
    """Submit the page's only form as a browser would: to its action, with the token from the page and its cookie.

    Return the URL it redirects to.
    """
    [(action, token)] = re.findall(
        r'<form[^>]* method="post" action="([^"]+)">.*?name="csrfmiddlewaretoken" value="([^"]+)"',
        html,
        re.DOTALL,
    )
    response = client.post(action, {'csrfmiddlewaretoken': token})
    assert response.status_code == 302
    return str(response['Location'])


def test_confirm_form_on_the_event_page_confirms(attendee: User, event: Event, hold: Reservation) -> None:
    client = Client(enforce_csrf_checks=True)
    client.force_login(attendee)

    section = booking_section(client.get(detail_url(event)).content.decode())

    assert submit_form(client, section) == detail_url(event)
    assert stored(hold).status == CONFIRMED


def test_cancel_link_on_the_event_page_asks_then_cancels(attendee: User, event: Event, hold: Reservation) -> None:
    client = Client(enforce_csrf_checks=True)
    client.force_login(attendee)
    section = booking_section(client.get(detail_url(event)).content.decode())
    [link] = re.findall(r'<a href="([^"]+)">Cancel reservation</a>', section)

    page = client.get(link)

    assert stored(hold).status == HELD
    assert submit_form(client, main_content(page.content.decode())) == detail_url(event)
    assert stored(hold).status == CANCELLED
