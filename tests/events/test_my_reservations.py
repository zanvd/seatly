import re
from datetime import datetime, timedelta

import pytest
from django.db import connection
from django.templatetags.static import static
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import dateformat, timezone
from pytest_django import Settings
from pytest_django.asserts import assertInHTML, assertRedirects, assertTemplateUsed

from accounts.models import User
from events.booking import my_reservations, my_waitlist_spots, waitlist_position
from events.models import Event, Reservation, WaitlistEntry
from events.services import confirm, reserve
from tests.factories import MakeEvent, MakeReservation, MakeUser, MakeWaitlistEntry

pytestmark = pytest.mark.django_db

URL = '/me/reservations/'

PUBLISHED = Event.Status.PUBLISHED
HELD = Reservation.Status.HELD
CONFIRMED = Reservation.Status.CONFIRMED
CANCELLED = Reservation.Status.CANCELLED
EXPIRED = Reservation.Status.EXPIRED


@pytest.fixture
def attendee(make_user: MakeUser) -> User:
    return make_user()


@pytest.fixture
def event(make_event: MakeEvent) -> Event:
    return make_event(title='Jazz Night', venue='The Blue Room', capacity=3, status=PUBLISHED)


def page(client: Client) -> str:
    response = client.get(URL)
    assert response.status_code == 200
    return response.content.decode()


def section(html: str, name: str) -> str:
    """The page's my-reservations or my-waitlist section, or '' if it has none."""
    match = re.search(rf'<section class="{name}".*?</section>', html, re.DOTALL)
    return match.group() if match else ''


def cards(html: str, name: str = 'my-reservations') -> list[str]:
    return re.findall(r'<li class="event-card">.*?</li>', section(html, name), re.DOTALL)


def only_card(html: str, name: str = 'my-reservations') -> str:
    [card] = cards(html, name)
    return card


def shown_time(value: datetime) -> str:
    local = timezone.localtime(value)
    return f'<time datetime="{local.isoformat()}">{local:%H:%M}</time>'


def shown_date_and_time(value: datetime) -> str:
    local = timezone.localtime(value)
    return f'<time datetime="{local.isoformat()}">{dateformat.format(local, "D j M Y, H:i")}</time>'


def confirm_form(reservation: Reservation) -> str:
    return f'<form method="post" action="{reverse("events:reservation_confirm", args=[reservation.pk])}">'


def cancel_link(reservation: Reservation) -> str:
    """The URL of the page that asks to confirm cancelling the reservation, then comes back here."""
    return f'{reverse("events:reservation_cancel", args=[reservation.pk])}?back=my_reservations'


def submit(client: Client, form: str) -> str:
    """Submit the form as a browser would: to its action, with its hidden fields, the CSRF token among them.

    Return the URL it redirects to.
    """
    [action] = re.findall(r'<form[^>]* method="post" action="([^"]+)">', form)
    response = client.post(action, dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form)))
    assert response.status_code == 302
    return str(response['Location'])


def countdown_script() -> str:
    return f'<script src="{static("js/countdown.js")}" defer></script>'


# The page


def test_my_reservations_url() -> None:
    assert reverse('events:my_reservations') == URL


def test_page_renders(client: Client, attendee: User) -> None:
    client.force_login(attendee)

    response = client.get(URL)

    assert response.status_code == 200
    assertTemplateUsed(response, 'events/my_reservations.html')
    html = response.content.decode()
    assertInHTML('<title>My reservations · Seatly</title>', html)
    assertInHTML('<h1>My reservations</h1>', html)


def test_visitor_is_sent_to_log_in_and_back(client: Client, login_url: str) -> None:
    response = client.get(URL)

    assertRedirects(response, f'{login_url}?next={URL}', fetch_redirect_response=False)


def test_visitor_is_sent_to_log_in_when_login_is_required_by_default(
    client: Client,
    settings: Settings,
    login_url: str,
) -> None:
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, 'django.contrib.auth.middleware.LoginRequiredMiddleware']

    response = client.get(URL)

    assertRedirects(response, f'{login_url}?next={URL}', fetch_redirect_response=False)


def test_attendee_without_reservations_is_pointed_to_the_events(client: Client, attendee: User) -> None:
    client.force_login(attendee)

    html = page(client)

    events_url = reverse('events:event_list')
    assertInHTML(
        f'<p>You have no reservations for upcoming events. <a href="{events_url}">Find an event</a>.</p>',
        section(html, 'my-reservations'),
    )
    assert section(html, 'my-waitlist') == ''


def test_card_shows_the_event(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    make_reservation(event=event, user=attendee, status=CONFIRMED)
    client.force_login(attendee)

    card = only_card(page(client))

    detail_url = reverse('events:event_detail', args=[event.slug])
    assert f'<a href="{detail_url}">Jazz Night</a>' in card
    starts_at = timezone.localtime(event.starts_at)
    shown = dateformat.format(starts_at, 'D j M Y, H:i')
    assertInHTML(
        f'<p class="event-meta"><time datetime="{starts_at.isoformat()}">{shown}</time> · The Blue Room</p>',
        card,
    )


def test_page_escapes_the_title(
    client: Client,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    attendee: User,
) -> None:
    event = make_event(title='<script>alert(1)</script>', status=PUBLISHED)
    make_reservation(event=event, user=attendee)
    client.force_login(attendee)

    html = page(client)

    assert '<script>alert(1)</script>' not in html
    assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html


# Which reservations


def test_lists_reservations_soonest_event_first(
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    attendee: User,
) -> None:
    now = timezone.now()
    later = make_event(starts_at=now + timedelta(days=3), status=PUBLISHED)
    soonest = make_event(starts_at=now + timedelta(hours=1), status=PUBLISHED)
    middle = make_event(starts_at=now + timedelta(days=1), status=PUBLISHED)
    for event in (later, soonest, middle):
        make_reservation(event=event, user=attendee)

    rows = my_reservations(attendee)

    assert [row.reservation.event for row in rows] == [soonest, middle, later]


def test_leaves_out_other_users_reservations(
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    mine = make_reservation(event=event, user=attendee)
    make_reservation(event=event)
    # Published, so only its user leaves it out.
    make_reservation(event=make_event(status=PUBLISHED))

    assert [row.reservation for row in my_reservations(attendee)] == [mine]


@pytest.mark.parametrize(
    ('starts_in', 'listed'),
    [
        (timedelta(microseconds=1), True),
        (timedelta(0), False),
        (-timedelta(hours=1), False),
    ],
    ids=['not-started', 'at-start', 'under-way'],
)
def test_lists_only_events_that_have_not_started(
    frozen_now: datetime,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    attendee: User,
    starts_in: timedelta,
    listed: bool,
) -> None:
    event = make_event(starts_at=frozen_now + starts_in, ends_at=frozen_now + timedelta(hours=2), status=PUBLISHED)
    make_reservation(event=event, user=attendee, status=CONFIRMED)

    assert bool(my_reservations(attendee)) is listed


def test_leaves_out_drafts(make_event: MakeEvent, make_reservation: MakeReservation, attendee: User) -> None:
    # Only possible from the admin: a draft's page is a 404 for its attendees, so the page would link to one.
    make_reservation(event=make_event(status=Event.Status.DRAFT), user=attendee, status=CONFIRMED)

    assert my_reservations(attendee) == []


def test_keeps_cancelled_events(
    client: Client,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    attendee: User,
) -> None:
    event = make_event(status=Event.Status.CANCELLED)
    make_reservation(event=event, user=attendee, status=CANCELLED)
    client.force_login(attendee)

    card = only_card(page(client))

    assertInHTML('<p class="reservation-status reservation-status-cancelled">Cancelled</p>', card)
    assertInHTML('<p>This event has been cancelled.</p>', card)
    assert 'reservation-actions' not in card


@pytest.mark.parametrize('status', [HELD, CONFIRMED])
def test_active_reservation_for_a_cancelled_event_shows_as_cancelled(
    client: Client,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    attendee: User,
    status: str,
) -> None:
    # Cancelling the event would have cancelled it, but the admin can set an event's status alone.
    event = make_event(status=Event.Status.CANCELLED)
    reservation = make_reservation(event=event, user=attendee, status=status)
    client.force_login(attendee)

    response = client.get(URL)

    html = response.content.decode()
    card = only_card(html)
    assertInHTML('<p class="reservation-status reservation-status-cancelled">Cancelled</p>', card)
    assertInHTML('<p>This event has been cancelled.</p>', card)
    assert "We're holding" not in card
    assert 'reservation-actions' not in card
    assert 'role="timer"' not in card
    assert 'countdown.js' not in html
    assert 'no-store' not in response.get('Cache-Control', '')
    reservation.refresh_from_db()
    assert reservation.status == status


def test_shows_the_active_reservation_over_older_ones(
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    make_reservation(event=event, user=attendee, status=EXPIRED)
    make_reservation(event=event, user=attendee, status=CANCELLED)
    active = make_reservation(event=event, user=attendee, status=HELD)

    assert [row.reservation for row in my_reservations(attendee)] == [active]


def test_shows_the_active_reservation_over_a_later_inactive_one(
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    # Such as one added in the admin.
    active = make_reservation(event=event, user=attendee, status=CONFIRMED)
    later = make_reservation(event=event, user=attendee, status=CANCELLED)
    Reservation.objects.filter(pk=later.pk).update(created_at=active.created_at + timedelta(minutes=1))

    assert [row.reservation for row in my_reservations(attendee)] == [active]


def test_shows_the_latest_of_inactive_reservations(
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    newest = make_reservation(event=event, user=attendee, status=CANCELLED)
    older = make_reservation(event=event, user=attendee, status=EXPIRED)
    Reservation.objects.filter(pk=older.pk).update(created_at=newest.created_at - timedelta(minutes=1))

    assert [row.reservation for row in my_reservations(attendee)] == [newest]


def test_breaks_created_at_ties_by_pk(
    frozen_now: datetime,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    # The clock is stopped, so both have the same created_at.
    make_reservation(event=event, user=attendee, status=EXPIRED)
    later = make_reservation(event=event, user=attendee, status=CANCELLED)

    assert [row.reservation for row in my_reservations(attendee)] == [later]


def test_reads_reservations_in_one_query(
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    attendee: User,
) -> None:
    for _ in range(3):
        make_reservation(event=make_event(status=PUBLISHED), user=attendee)

    with CaptureQueriesContext(connection) as queries:
        rows = my_reservations(attendee)
        titles = [row.reservation.event.title for row in rows]

    assert len(titles) == 3
    assert len(queries) == 1


# Each status


def test_held_reservation_counts_down_with_confirm_and_cancel(
    client: Client,
    frozen_now: datetime,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    expires_at = frozen_now + timedelta(minutes=10)
    reservation = make_reservation(event=event, user=attendee, expires_at=expires_at)
    client.force_login(attendee)

    card = only_card(page(client))

    assertInHTML('<p class="reservation-status reservation-status-held">Held</p>', card)
    assertInHTML(f"<p>We're holding your seat until {shown_time(expires_at)}.</p>", card)
    assertInHTML(
        '<p class="hold-countdown">Time left: <span role="timer" data-seconds-left="600">10:00</span></p>',
        card,
    )
    assert confirm_form(reservation) in card
    assert card.count('name="csrfmiddlewaretoken"') == 1
    # So the user comes back here, rather than to the event's page.
    assertInHTML('<input type="hidden" name="back" value="my_reservations">', card)
    describedby = f'aria-describedby="reservation-{reservation.pk}"'
    assertInHTML(f'<button type="submit" {describedby}>Confirm</button>', card)
    # A link, to a page that asks to confirm first, as on the event page. Not just Cancel: beside Confirm, that could
    # read as never mind, and it gives up the seat.
    assertInHTML(f'<a href="{cancel_link(reservation)}" {describedby}>Cancel reservation</a>', card)
    assert f'<h3 id="reservation-{reservation.pk}">' in card


@pytest.mark.parametrize(
    ('expires_in', 'seconds_left', 'shown'),
    [
        (timedelta(minutes=9, seconds=4, microseconds=200_000), 545, '9:05'),
        (timedelta(microseconds=1), 1, '0:01'),
    ],
    ids=['minutes', 'last-second'],
)
def test_countdown_rounds_the_time_left_up(
    client: Client,
    frozen_now: datetime,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    expires_in: timedelta,
    seconds_left: int,
    shown: str,
) -> None:
    # So it reaches 0:00 only once the hold has expired, and the page it reloads shows that.
    make_reservation(event=event, user=attendee, expires_at=frozen_now + expires_in)
    client.force_login(attendee)

    card = only_card(page(client))

    assertInHTML(f'<span role="timer" data-seconds-left="{seconds_left}">{shown}</span>', card)


@pytest.mark.parametrize('expired_for', [timedelta(0), timedelta(minutes=1)], ids=['at-expiry', 'after-expiry'])
def test_hold_past_its_expiry_shows_as_expired_before_the_job_marks_it(
    client: Client,
    frozen_now: datetime,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    expired_for: timedelta,
) -> None:
    expires_at = frozen_now - expired_for
    reservation = make_reservation(event=event, user=attendee, expires_at=expires_at)
    client.force_login(attendee)

    html = page(client)

    card = only_card(html)
    assertInHTML('<p class="reservation-status reservation-status-expired">Expired</p>', card)
    assertInHTML(f'<p>Your hold on this seat expired on {shown_date_and_time(expires_at)}.</p>', card)
    assert 'Held' not in card
    assert 'role="timer"' not in card
    assert 'reservation-actions' not in card
    assert 'countdown.js' not in html
    # Showing it changes nothing: marking it expired is the expiry job's.
    reservation.refresh_from_db()
    assert reservation.status == HELD


def test_confirmed_reservation_can_be_cancelled(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    reservation = make_reservation(event=event, user=attendee, status=CONFIRMED)
    client.force_login(attendee)

    card = only_card(page(client))

    assertInHTML('<p class="reservation-status reservation-status-confirmed">Confirmed</p>', card)
    assert f'<a href="{cancel_link(reservation)}"' in card
    assert '<form' not in card
    assert '/confirm/' not in card
    assert 'role="timer"' not in card


def test_confirmed_hold_stays_confirmed_once_its_hold_time_has_passed(
    client: Client,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    frozen_now: datetime,
    attendee: User,
    event: Event,
) -> None:
    settings.SEAT_HOLD_MINUTES = 1
    reservation = reserve(attendee, event)
    confirm(reservation)
    # The point: confirm() keeps the hold's expires_at, so every confirmed reservation's soon lies in the past.
    assert reservation.expires_at == frozen_now + timedelta(minutes=1)
    monkeypatch.setattr(timezone, 'now', lambda: frozen_now + timedelta(minutes=2))
    client.force_login(attendee)

    card = only_card(page(client))

    assertInHTML('<p class="reservation-status reservation-status-confirmed">Confirmed</p>', card)
    assert f'<a href="{cancel_link(reservation)}"' in card
    assert 'Expired' not in card
    assert 'role="timer"' not in card


@pytest.mark.parametrize(('status', 'label'), [(CANCELLED, 'Cancelled'), (EXPIRED, 'Expired')])
def test_inactive_reservation_has_no_actions(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    status: str,
    label: str,
) -> None:
    make_reservation(event=event, user=attendee, status=status, expires_at=timezone.now() - timedelta(minutes=1))
    client.force_login(attendee)

    card = only_card(page(client))

    assertInHTML(f'<p class="reservation-status reservation-status-{status}">{label}</p>', card)
    assert 'reservation-actions' not in card
    assert 'role="timer"' not in card


def test_expired_reservation_says_when_it_expired(
    client: Client,
    frozen_now: datetime,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    # Marked by the expiry job, it stays on the page until the event starts, so the time alone could be any day's.
    expires_at = frozen_now - timedelta(days=3)
    make_reservation(event=event, user=attendee, status=EXPIRED, expires_at=expires_at)
    client.force_login(attendee)

    card = only_card(page(client))

    assertInHTML(f'<p>Your hold on this seat expired on {shown_date_and_time(expires_at)}.</p>', card)


def test_held_seat_visibly_expires_with_a_one_minute_hold(
    client: Client,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    frozen_now: datetime,
    attendee: User,
    event: Event,
) -> None:
    # The story's definition of done, with SEAT_HOLD_MINUTES=1 and no expiry job.
    settings.SEAT_HOLD_MINUTES = 1
    reserve(attendee, event)
    client.force_login(attendee)

    before = only_card(page(client))
    monkeypatch.setattr(timezone, 'now', lambda: frozen_now + timedelta(minutes=1))
    after = only_card(page(client))

    assertInHTML('<p class="reservation-status reservation-status-held">Held</p>', before)
    assertInHTML('<span role="timer" data-seconds-left="60">1:00</span>', before)
    assertInHTML('<p class="reservation-status reservation-status-expired">Expired</p>', after)
    assert 'role="timer"' not in after


# Confirming and cancelling from the page


def test_confirm_on_the_page_confirms_and_comes_back_here(
    frozen_now: datetime,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    hold = make_reservation(event=event, user=attendee, expires_at=frozen_now + timedelta(minutes=10))
    client = Client(enforce_csrf_checks=True)
    client.force_login(attendee)

    assert submit(client, only_card(page(client))) == URL

    hold.refresh_from_db()
    assert hold.status == CONFIRMED
    html = page(client)
    assertInHTML('<p class="reservation-status reservation-status-confirmed">Confirmed</p>', only_card(html))
    assert 'Seat confirmed.' in html


def test_cancel_link_on_the_page_asks_then_cancels_and_comes_back_here(
    frozen_now: datetime,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    hold = make_reservation(event=event, user=attendee, expires_at=frozen_now + timedelta(minutes=10))
    client = Client(enforce_csrf_checks=True)
    client.force_login(attendee)
    [link] = re.findall(r'<a href="([^"]+)"[^>]*>Cancel reservation</a>', only_card(page(client)))

    asked = client.get(link).content.decode()

    hold.refresh_from_db()
    assert hold.status == HELD
    # Keeping it comes back here too.
    assertInHTML(f'<a href="{URL}">Keep it</a>', asked)
    [form] = re.findall(r'<form class="confirm-actions".*?</form>', asked, re.DOTALL)
    assert submit(client, form) == URL
    hold.refresh_from_db()
    assert hold.status == CANCELLED
    html = page(client)
    assertInHTML('<p class="reservation-status reservation-status-cancelled">Cancelled</p>', only_card(html))
    assert 'Reservation cancelled.' in html


# The countdown


def test_page_loads_the_countdown_script_and_is_not_stored_while_a_hold_is_running(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    # A copy the browser kept, such as the one it shows on Back, would start the countdown again from the old count.
    make_reservation(event=event, user=attendee)
    client.force_login(attendee)

    response = client.get(URL)

    assertInHTML(countdown_script(), response.content.decode())
    assert 'no-store' in response['Cache-Control']


def test_running_hold_counts_down_beside_an_expired_one(
    client: Client,
    frozen_now: datetime,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    attendee: User,
) -> None:
    stale = make_reservation(
        event=make_event(starts_at=frozen_now + timedelta(days=1), status=PUBLISHED),
        user=attendee,
        expires_at=frozen_now - timedelta(minutes=1),
    )
    running = make_reservation(
        event=make_event(starts_at=frozen_now + timedelta(days=2), status=PUBLISHED),
        user=attendee,
        expires_at=frozen_now + timedelta(minutes=5),
    )
    client.force_login(attendee)

    response = client.get(URL)

    html = response.content.decode()
    stale_card, running_card = cards(html)
    assertInHTML('<p class="reservation-status reservation-status-expired">Expired</p>', stale_card)
    assert 'role="timer"' not in stale_card
    assert 'reservation-actions' not in stale_card
    assertInHTML('<span role="timer" data-seconds-left="300">5:00</span>', running_card)
    assert confirm_form(running) in running_card
    assert f'/reservations/{stale.pk}/' not in html
    assertInHTML(countdown_script(), html)
    assert 'no-store' in response['Cache-Control']


@pytest.mark.parametrize('reservation', ['none', 'confirmed', 'hold-expired'])
def test_page_has_no_countdown_and_may_be_stored_without_a_running_hold(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    reservation: str,
) -> None:
    if reservation == 'confirmed':
        make_reservation(event=event, user=attendee, status=CONFIRMED)
    elif reservation == 'hold-expired':
        make_reservation(event=event, user=attendee, expires_at=timezone.now() - timedelta(minutes=1))
    client.force_login(attendee)

    response = client.get(URL)

    html = response.content.decode()
    assert 'countdown.js' not in html
    assert 'role="timer"' not in html
    assert 'no-store' not in response.get('Cache-Control', '')


# Waitlist spots


def fill(event: Event, make_reservation: MakeReservation) -> None:
    for _ in range(event.capacity):
        make_reservation(event=event, status=CONFIRMED)


def test_waitlist_spot_shows_its_position_and_a_leave_link(
    client: Client,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    event: Event,
) -> None:
    fill(event, make_reservation)
    make_waitlist_entry()  # earlier, but for another event
    make_waitlist_entry(event=event)
    entry = make_waitlist_entry(event=event, user=attendee)
    make_waitlist_entry(event=event)
    client.force_login(attendee)

    html = page(client)

    assertInHTML('<h2 id="waitlist-heading">Waitlist</h2>', section(html, 'my-waitlist'))
    card = only_card(html, 'my-waitlist')
    assert f'<a href="{reverse("events:event_detail", args=[event.slug])}">Jazz Night</a>' in card
    assertInHTML("<p>You're number 2 on the waitlist.</p>", card)
    # A link to the page that asks to confirm, as cancelling a reservation is: leaving gives up the place. With back,
    # so that page and the leaving go back here.
    assert '<form' not in card
    assertInHTML(
        f'<a href="/events/{event.slug}/waitlist/?back=my_reservations" aria-describedby="waitlist-{entry.pk}">'
        'Leave the waitlist</a>',
        card,
    )
    # The spot isn't a reservation.
    assert cards(html) == []


def test_lists_waitlist_spots_soonest_event_first(
    make_event: MakeEvent,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
) -> None:
    now = timezone.now()
    later = make_event(starts_at=now + timedelta(days=3), status=PUBLISHED)
    soonest = make_event(starts_at=now + timedelta(hours=1), status=PUBLISHED)
    for event in (later, soonest):
        make_waitlist_entry(event=event, user=attendee)

    spots = my_waitlist_spots(attendee)

    assert [spot.entry.event for spot in spots] == [soonest, later]
    assert [spot.position for spot in spots] == [1, 1]


def test_reads_waitlist_spots_and_positions_in_one_query(
    frozen_now: datetime,
    make_event: MakeEvent,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
) -> None:
    now = frozen_now
    first = make_event(starts_at=now + timedelta(days=1), status=PUBLISHED)
    second = make_event(starts_at=now + timedelta(days=2), status=PUBLISHED)
    third = make_event(starts_at=now + timedelta(days=3), status=PUBLISHED)
    # The clock is stopped, so every entry has the same created_at, and pk decides, except for one made earlier.
    make_waitlist_entry(event=first)
    make_waitlist_entry(event=first)
    make_waitlist_entry(event=first, user=attendee)
    make_waitlist_entry(event=second, user=attendee)
    make_waitlist_entry(event=second)
    make_waitlist_entry(event=third, user=attendee)
    earlier = make_waitlist_entry(event=third)
    WaitlistEntry.objects.filter(pk=earlier.pk).update(created_at=now - timedelta(minutes=1))

    with CaptureQueriesContext(connection) as queries:
        spots = my_waitlist_spots(attendee)
        titles = [spot.entry.event.title for spot in spots]

    assert len(titles) == 3
    assert len(queries) == 1
    assert [spot.position for spot in spots] == [3, 1, 2]
    # The same as the event page counts.
    assert [spot.position for spot in spots] == [waitlist_position(spot.entry) for spot in spots]


@pytest.mark.parametrize('which', ['someone-else', 'started', 'draft', 'cancelled'])
def test_leaves_out_waitlist_spots_that_mean_nothing(
    client: Client,
    make_event: MakeEvent,
    make_waitlist_entry: MakeWaitlistEntry,
    make_user: MakeUser,
    attendee: User,
    which: str,
) -> None:
    now = timezone.now()
    user = make_user() if which == 'someone-else' else attendee
    if which == 'started':
        event = make_event(starts_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=1), status=PUBLISHED)
    elif which == 'draft':
        event = make_event(status=Event.Status.DRAFT)
    elif which == 'cancelled':
        # Cancelling empties the waitlist, but the admin can still add to it.
        event = make_event(status=Event.Status.CANCELLED)
    else:
        event = make_event(status=PUBLISHED)
    make_waitlist_entry(event=event, user=user)
    client.force_login(attendee)

    html = page(client)

    assert my_waitlist_spots(attendee) == []
    assert section(html, 'my-waitlist') == ''
    assert WaitlistEntry.objects.count() == 1


@pytest.mark.parametrize(('status', 'listed'), [(HELD, False), (CONFIRMED, False), (CANCELLED, True), (EXPIRED, True)])
def test_reservation_is_shown_rather_than_waitlist_spot(
    client: Client,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    event: Event,
    status: str,
    listed: bool,
) -> None:
    # As on the event page. Only the admin can make both for an active one, as reserve() takes the user off the
    # waitlist, but a user can join after cancelling.
    make_reservation(event=event, user=attendee, status=status)
    entry = make_waitlist_entry(event=event, user=attendee)
    client.force_login(attendee)

    html = page(client)

    assert len(cards(html)) == 1
    assert [spot.entry for spot in my_waitlist_spots(attendee)] == ([entry] if listed else [])
    assert len(cards(html, 'my-waitlist')) == listed
