import copy
import re
from datetime import datetime, timedelta

import pytest
from django.contrib.staticfiles import finders
from django.db import connection
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import dateformat, timezone
from pytest_django.asserts import assertContains, assertInHTML, assertTemplateUsed
from pytest_django.fixtures import Settings

from accounts.models import User
from events.booking import Action, Booking, Past
from events.models import Event, Reservation, WaitlistEntry
from events.views import EventDetailView
from tests.factories import MakeEvent, MakeReservation, MakeUser, MakeWaitlistEntry

pytestmark = pytest.mark.django_db

PUBLISHED = Event.Status.PUBLISHED


@pytest.fixture
def owner(make_organizer: MakeUser) -> User:
    return make_organizer()


@pytest.fixture
def attendee(make_user: MakeUser) -> User:
    return make_user()


@pytest.fixture
def starts_at() -> datetime:
    return timezone.now().replace(second=0, microsecond=0) + timedelta(days=2)


@pytest.fixture
def event(make_event: MakeEvent, owner: User, starts_at: datetime) -> Event:
    return make_event(
        organizer=owner,
        title='Jazz Night',
        description='Live music.\n<b>Bring</b> a friend.',
        venue='The Blue Room',
        starts_at=starts_at,
        ends_at=starts_at + timedelta(hours=3),
        capacity=3,
        status=PUBLISHED,
    )


def detail_url(event: Event) -> str:
    return reverse('events:event_detail', args=[event.slug])


def edit_url(event: Event) -> str:
    return reverse('events:event_edit', args=[event.slug])


def confirm_url(reservation: Reservation) -> str:
    return reverse('events:reservation_confirm', args=[reservation.pk])


def cancel_url(reservation: Reservation) -> str:
    return reverse('events:reservation_cancel', args=[reservation.pk])


def page(client: Client, event: Event) -> str:
    response = client.get(detail_url(event))
    assert response.status_code == 200
    return response.content.decode()


def booking_section(html: str) -> str:
    """The page's booking section, or '' if it has none."""
    match = re.search(r'<section class="event-booking".*?</section>', html, re.DOTALL)
    return match.group() if match else ''


def assert_no_actions(html: str) -> None:
    section = booking_section(html)
    assert '<form' not in section
    assert '<a ' not in section
    assert 'Your seat' not in section
    assert "We're holding" not in section
    assert 'waitlist' not in section


def shown_time(value: datetime) -> str:
    local = timezone.localtime(value)
    return f'<time datetime="{local.isoformat()}">{dateformat.format(local, "D j M Y, H:i")}</time>'


def fill(event: Event, make_reservation: MakeReservation) -> None:
    for _ in range(event.capacity):
        make_reservation(event=event, status=Reservation.Status.CONFIRMED)


# Everyone but a draft's owner.
OTHER_ROLES = ['visitor', 'attendee', 'another_organizer', 'staff', 'superuser']


def log_in_as(client: Client, role: str, make_user: MakeUser, make_organizer: MakeUser) -> None:
    """Log in as a new user in the role; a visitor stays logged out."""
    if role == 'visitor':
        return
    user = make_organizer() if role == 'another_organizer' else make_user()
    if role in ('staff', 'superuser'):
        user.is_staff = True
        user.is_superuser = role == 'superuser'
        user.save(update_fields=['is_staff', 'is_superuser'])
    client.force_login(user)


# The page


def test_page_shows_event_details(client: Client, event: Event) -> None:
    response = client.get(detail_url(event))

    assert response.status_code == 200
    assertTemplateUsed(response, 'events/event_detail.html')
    html = response.content.decode()
    assertInHTML('<title>Jazz Night · Seatly</title>', html)
    assertInHTML('<h1>Jazz Night</h1>', html)
    assertInHTML('<dt>Venue</dt><dd>The Blue Room</dd>', html)
    assertInHTML(f'<dt>Starts</dt><dd>{shown_time(event.starts_at)}</dd>', html)
    assertInHTML(f'<dt>Ends</dt><dd>{shown_time(event.ends_at)}</dd>', html)
    # Line breaks are kept, and markup is escaped.
    assert '<p>Live music.<br>&lt;b&gt;Bring&lt;/b&gt; a friend.</p>' in html


def test_page_escapes_title(client: Client, make_event: MakeEvent) -> None:
    event = make_event(title='<script>alert(1)</script>', status=PUBLISHED)

    html = page(client, event)

    assert '<script>alert(1)</script>' not in html
    assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html


def test_missing_event_is_404(client: Client) -> None:
    response = client.get(reverse('events:event_detail', args=['no-such-event']))

    assert response.status_code == 404


def test_header_log_in_and_sign_up_come_back_to_the_event(client: Client, event: Event) -> None:
    url = detail_url(event)

    response = client.get(url)

    # Once in the header nav, once in the booking panel.
    assertContains(response, f'href="/auth/login/?next={url}"', count=2)
    assertContains(response, f'href="/auth/signup/?next={url}"', count=2)


def test_page_stays_public_when_login_is_required_by_default(
    client: Client,
    settings: Settings,
    event: Event,
) -> None:
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, 'django.contrib.auth.middleware.LoginRequiredMiddleware']

    response = client.get(detail_url(event))

    assert response.status_code == 200


# Seats left


def test_seats_left_counts_held_and_confirmed_reservations(
    client: Client,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    for status in Reservation.Status:
        make_reservation(event=event, status=status)

    html = page(client, event)

    assertInHTML('<p class="event-seats">1 of 3 left</p>', html)


def test_seats_left_and_capacity_are_read_apart_from_the_event_lookup(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    make_reservation: MakeReservation,
    event: Event,
) -> None:
    # The event as looked up, before the organizer added seats and someone reserved one: the page must still show
    # the count and the capacity from the same, later read.
    stale = Event.objects.with_seats_left().get(pk=event.pk)
    Event.objects.filter(pk=event.pk).update(capacity=5)
    make_reservation(event=event)
    monkeypatch.setattr(EventDetailView, 'get_object', lambda self, queryset=None: stale)

    html = page(client, event)

    assertInHTML('<p class="event-seats">4 of 5 left</p>', html)


def test_event_deleted_after_its_lookup_is_404(client: Client, monkeypatch: pytest.MonkeyPatch, event: Event) -> None:
    # Deleted between its lookup and the seat count.
    stale = Event.objects.get(pk=event.pk)
    event.delete()
    monkeypatch.setattr(EventDetailView, 'get_object', lambda self, queryset=None: stale)

    response = client.get(detail_url(stale))

    assert response.status_code == 404


def test_details_render_from_the_event_alone(
    settings: Settings,
    rf: RequestFactory,
    make_user: MakeUser,
    event: Event,
) -> None:
    # The part caching will wrap must depend on the event alone. Rendered with nothing else, any other variable it
    # printed would show as INVALID. One it only tested in an {% if %} makes the two renders differ only where it's
    # true in the full context below, which has a logged-in attendee, a past booking with an action and another next.
    # A condition false for that context too, such as the user being the owner or staff, goes unnoticed.
    templates = copy.deepcopy(settings.TEMPLATES)
    templates[0]['OPTIONS']['string_if_invalid'] = 'INVALID'
    settings.TEMPLATES = templates
    request = rf.get(detail_url(event))
    request.user = make_user()
    full_context = {'event': event, 'booking': Booking(past=Past.ENDED, action=Action.RESERVE), 'next': '/elsewhere/'}

    bare = render_to_string('events/_event_details.html', {'event': event})
    full = render_to_string('events/_event_details.html', full_context, request=request)

    assertInHTML('<h1>Jazz Night</h1>', bare)
    assert 'INVALID' not in bare
    assert full == bare
    assert 'event-seats' not in bare


# Drafts


@pytest.fixture
def draft(event: Event) -> Event:
    event.status = Event.Status.DRAFT
    event.save()
    return event


@pytest.mark.parametrize('role', OTHER_ROLES)
def test_draft_is_404_for_everyone_but_its_owner(
    client: Client,
    make_user: MakeUser,
    make_organizer: MakeUser,
    draft: Event,
    role: str,
) -> None:
    log_in_as(client, role, make_user, make_organizer)

    response = client.get(detail_url(draft))

    assert response.status_code == 404


@pytest.mark.parametrize('role', OTHER_ROLES)
def test_draft_404_cannot_be_told_from_missing_event_404(
    client: Client,
    make_user: MakeUser,
    make_organizer: MakeUser,
    draft: Event,
    role: str,
) -> None:
    log_in_as(client, role, make_user, make_organizer)

    with CaptureQueriesContext(connection) as missing_queries:
        missing = client.get(reverse('events:event_detail', args=['no-such-event']))
    with CaptureQueriesContext(connection) as draft_queries:
        hidden = client.get(detail_url(draft))

    assert hidden.status_code == missing.status_code == 404
    assert dict(hidden.headers) == dict(missing.headers)
    assert hidden.content == missing.content
    # Tests run with DEBUG off and there's no 404.html, so the page leaves out the message: compare it apart.
    assert hidden.context['exception'] == missing.context['exception'] != ''
    assert len(draft_queries) == len(missing_queries)


def test_draft_is_404_for_owner_no_longer_an_organizer(client: Client, owner: User, draft: Event) -> None:
    owner.groups.clear()
    client.force_login(owner)

    response = client.get(detail_url(draft))

    assert response.status_code == 404


def test_owner_sees_draft_with_seats_left_and_no_actions(client: Client, owner: User, draft: Event) -> None:
    client.force_login(owner)

    html = page(client, draft)

    assertInHTML('<p class="message">This event is a draft: only you can see it.</p>', html)
    assertInHTML('<p class="event-seats">3 of 3 left</p>', html)
    assert_no_actions(html)


def test_owner_sees_past_draft_as_ended(client: Client, make_event: MakeEvent, owner: User) -> None:
    now = timezone.now()
    draft = make_event(organizer=owner, starts_at=now - timedelta(hours=3), ends_at=now - timedelta(hours=1))
    client.force_login(owner)

    html = page(client, draft)

    assertInHTML('<p class="message">This event has ended.</p>', booking_section(html))
    assert 'event-seats' not in html
    assert_no_actions(html)


# Cancelled and past events


@pytest.fixture
def cancelled(event: Event) -> Event:
    event.status = Event.Status.CANCELLED
    event.save()
    return event


@pytest.mark.parametrize('logged_in', [False, True], ids=['visitor', 'attendee'])
def test_cancelled_event_shows_notice_and_no_actions(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    cancelled: Event,
    logged_in: bool,
) -> None:
    make_reservation(event=cancelled, user=attendee)
    if logged_in:
        client.force_login(attendee)

    html = page(client, cancelled)

    assertInHTML('<p class="message message-error">This event has been cancelled.</p>', html)
    assert booking_section(html) == ''


@pytest.mark.parametrize(
    ('started', 'ends_in', 'notice'),
    [
        (timedelta(hours=3), -timedelta(hours=1), 'This event has ended.'),
        (timedelta(hours=1), timedelta(hours=1), 'This event has already started.'),
    ],
    ids=['ended', 'under-way'],
)
@pytest.mark.parametrize('logged_in', [False, True], ids=['visitor', 'attendee'])
def test_past_event_shows_notice_and_no_actions(
    client: Client,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    attendee: User,
    started: timedelta,
    ends_in: timedelta,
    notice: str,
    logged_in: bool,
) -> None:
    now = timezone.now()
    event = make_event(starts_at=now - started, ends_at=now + ends_in, status=PUBLISHED)
    make_reservation(event=event, user=attendee, status=Reservation.Status.CONFIRMED)
    if logged_in:
        client.force_login(attendee)

    html = page(client, event)

    assertInHTML(f'<p class="message">{notice}</p>', booking_section(html))
    assert 'event-seats' not in html
    assert_no_actions(html)


def test_event_is_bookable_until_it_starts(
    client: Client,
    frozen_now: datetime,
    make_event: MakeEvent,
    attendee: User,
) -> None:
    event = make_event(starts_at=frozen_now + timedelta(microseconds=1), status=PUBLISHED)
    client.force_login(attendee)

    section = booking_section(page(client, event))

    assertInHTML('<button type="submit">Reserve a seat</button>', section)


@pytest.mark.parametrize(
    ('starts_in', 'ends_in', 'notice'),
    [
        (timedelta(0), timedelta(hours=1), 'This event has already started.'),
        (-timedelta(hours=1), timedelta(0), 'This event has ended.'),
    ],
    ids=['at-start', 'at-end'],
)
def test_start_and_end_times_count_as_past(
    client: Client,
    frozen_now: datetime,
    make_event: MakeEvent,
    attendee: User,
    starts_in: timedelta,
    ends_in: timedelta,
    notice: str,
) -> None:
    event = make_event(starts_at=frozen_now + starts_in, ends_at=frozen_now + ends_in, status=PUBLISHED)
    client.force_login(attendee)

    section = booking_section(page(client, event))

    assertInHTML(f'<p class="message">{notice}</p>', section)
    assert '<form' not in section


# The action area


@pytest.mark.parametrize(('full', 'goal'), [(False, 'reserve a seat'), (True, 'join the waitlist')])
def test_visitor_is_asked_to_log_in(
    client: Client,
    make_reservation: MakeReservation,
    event: Event,
    full: bool,
    goal: str,
) -> None:
    if full:
        fill(event, make_reservation)
    url = detail_url(event)

    section = booking_section(page(client, event))

    assertInHTML(
        f'<p><a href="/auth/login/?next={url}">Log in</a> '
        f'or <a href="/auth/signup/?next={url}">sign up</a> to {goal}.</p>',
        section,
    )
    assert '<form' not in section


def test_attendee_can_reserve_while_seats_are_left(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    make_reservation(event=event)  # someone else's
    client.force_login(attendee)

    section = booking_section(page(client, event))

    assert f'<form method="post" action="{reverse("events:event_reserve", args=[event.slug])}">' in section
    assert 'name="csrfmiddlewaretoken"' in section
    assertInHTML('<button type="submit">Reserve a seat</button>', section)
    assert 'waitlist' not in section


def test_attendee_can_join_waitlist_when_full(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    fill(event, make_reservation)
    client.force_login(attendee)

    section = booking_section(page(client, event))

    assertInHTML('<p class="event-seats">0 of 3 left</p>', section)
    assert f'<form method="post" action="/events/{event.slug}/waitlist/">' in section
    assert 'name="csrfmiddlewaretoken"' in section
    # What it means to do, so a repeated or stale submit can't take the user off the list.
    assert '<input type="hidden" name="intent" value="join">' in section
    assertInHTML('<button type="submit">Join the waitlist</button>', section)
    assert 'Reserve' not in section


def test_attendee_sees_their_held_reservation(
    client: Client,
    frozen_now: datetime,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    reservation = make_reservation(event=event, user=attendee, expires_at=frozen_now + timedelta(minutes=10))
    client.force_login(attendee)

    section = booking_section(page(client, event))

    expires_at = timezone.localtime(reservation.expires_at)
    assertInHTML(
        f"<p>We're holding a seat for you until "
        f'<time datetime="{expires_at.isoformat()}">{expires_at:%H:%M}</time>.</p>',
        section,
    )
    assertInHTML(
        '<p class="hold-countdown">Time left: <span role="timer" data-seconds-left="600">10:00</span></p>',
        section,
    )
    assert f'<form method="post" action="{confirm_url(reservation)}">' in section
    assert section.count('name="csrfmiddlewaretoken"') == 1
    assertInHTML('<button type="submit">Confirm my seat</button>', section)
    # A link, to a page that asks to confirm first.
    assertInHTML(f'<a href="{cancel_url(reservation)}">Cancel reservation</a>', section)
    assert 'Reserve' not in section


@pytest.mark.parametrize(
    ('expires_in', 'seconds_left', 'shown'),
    [
        (timedelta(minutes=9, seconds=4, microseconds=200_000), 545, '9:05'),
        (timedelta(seconds=61), 61, '1:01'),
        (timedelta(microseconds=1), 1, '0:01'),
    ],
    ids=['minutes', 'just-over-a-minute', 'last-second'],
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

    section = booking_section(page(client, event))

    assertInHTML(f'<span role="timer" data-seconds-left="{seconds_left}">{shown}</span>', section)


def countdown_script() -> str:
    return f'<script src="{static("js/countdown.js")}" defer></script>'


def test_countdown_script_is_a_static_file() -> None:
    assert finders.find('js/countdown.js')


def test_page_loads_the_countdown_script_for_a_live_hold(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    make_reservation(event=event, user=attendee)
    client.force_login(attendee)

    assertInHTML(countdown_script(), page(client, event))


@pytest.mark.parametrize('reservation', ['none', 'confirmed', 'hold-expired'])
def test_page_loads_no_countdown_script_without_a_live_hold(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    reservation: str,
) -> None:
    if reservation == 'confirmed':
        make_reservation(event=event, user=attendee, status=Reservation.Status.CONFIRMED)
    elif reservation == 'hold-expired':
        make_reservation(event=event, user=attendee, expires_at=timezone.now() - timedelta(minutes=1))
    client.force_login(attendee)

    html = page(client, event)

    assert 'countdown.js' not in html
    assert 'role="timer"' not in html


def test_browser_does_not_store_the_page_while_a_hold_is_running(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    # A copy it kept, such as the one it shows on Back, would start the countdown again from the old count.
    make_reservation(event=event, user=attendee)
    client.force_login(attendee)

    response = client.get(detail_url(event))

    assert 'no-store' in response['Cache-Control']


@pytest.mark.parametrize('reservation', ['visitor', 'none', 'confirmed', 'hold-expired'])
def test_browser_may_store_the_page_without_a_running_hold(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    reservation: str,
) -> None:
    if reservation == 'confirmed':
        make_reservation(event=event, user=attendee, status=Reservation.Status.CONFIRMED)
    elif reservation == 'hold-expired':
        make_reservation(event=event, user=attendee, expires_at=timezone.now() - timedelta(minutes=1))
    if reservation != 'visitor':
        client.force_login(attendee)

    response = client.get(detail_url(event))

    assert response.status_code == 200
    assert 'no-store' not in response.get('Cache-Control', '')


def test_attendee_sees_their_hold_has_expired(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    # The expiry job hasn't marked it expired yet, so it still takes the seat and blocks a new reservation.
    reservation = make_reservation(event=event, user=attendee, expires_at=timezone.now() - timedelta(minutes=1))
    client.force_login(attendee)

    section = booking_section(page(client, event))

    expires_at = timezone.localtime(reservation.expires_at)
    assertInHTML(
        f'<p>Your hold on a seat expired at <time datetime="{expires_at.isoformat()}">{expires_at:%H:%M}</time>.</p>',
        section,
    )
    assert "We're holding" not in section
    assert 'Time left' not in section
    # It can be neither confirmed nor cancelled.
    assert '<form' not in section
    assert 'Cancel reservation' not in section


def test_attendee_sees_their_confirmed_reservation(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    reservation = make_reservation(event=event, user=attendee, status=Reservation.Status.CONFIRMED)
    client.force_login(attendee)

    section = booking_section(page(client, event))

    assertInHTML('<p>Your seat is confirmed.</p>', section)
    # They can still cancel it, but there's nothing left to confirm.
    assert '<form' not in section
    assertInHTML(f'<a href="{cancel_url(reservation)}">Cancel reservation</a>', section)
    assert 'Confirm' not in section


@pytest.mark.parametrize('status', [Reservation.Status.CANCELLED, Reservation.Status.EXPIRED])
def test_attendee_with_inactive_reservation_can_reserve_again(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    status: str,
) -> None:
    make_reservation(event=event, user=attendee, status=status)
    client.force_login(attendee)

    section = booking_section(page(client, event))

    assertInHTML('<button type="submit">Reserve a seat</button>', section)


def test_attendee_sees_their_waitlist_spot(
    client: Client,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    event: Event,
) -> None:
    fill(event, make_reservation)
    make_waitlist_entry()  # earlier, but for another event
    make_waitlist_entry(event=event)
    make_waitlist_entry(event=event, user=attendee)
    make_waitlist_entry(event=event)
    client.force_login(attendee)

    section = booking_section(page(client, event))

    assertInHTML("<p>You're number 2 on the waitlist.</p>", section)
    # The way off the list is a link to the page that asks to confirm, not a form: leaving gives up the place.
    assert '<form' not in section
    assertInHTML(f'<a href="/events/{event.slug}/waitlist/">Leave the waitlist</a>', section)
    assert 'Join the waitlist' not in section


def test_waitlist_spot_breaks_created_at_ties_by_pk(
    client: Client,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    event: Event,
) -> None:
    fill(event, make_reservation)
    first = make_waitlist_entry(event=event)
    mine = make_waitlist_entry(event=event, user=attendee)
    later = make_waitlist_entry(event=event)
    # All joined at the same instant: the order falls back to pk, as WaitlistEntry.Meta.ordering does.
    WaitlistEntry.objects.filter(pk__in=[first.pk, mine.pk, later.pk]).update(created_at=first.created_at)
    client.force_login(attendee)

    section = booking_section(page(client, event))

    assertInHTML("<p>You're number 2 on the waitlist.</p>", section)


def test_waitlisted_attendee_can_reserve_a_seat_that_frees_up(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    event: Event,
) -> None:
    make_waitlist_entry(event=event, user=attendee)
    client.force_login(attendee)

    section = booking_section(page(client, event))

    assertInHTML("<p>You're number 1 on the waitlist.</p>", section)
    assertInHTML('<button type="submit">Reserve a seat</button>', section)
    # They may still leave the list, but there is nothing to join.
    assertInHTML(f'<a href="/events/{event.slug}/waitlist/">Leave the waitlist</a>', section)
    assert 'Join the waitlist' not in section


def test_reservation_is_shown_rather_than_waitlist_spot(
    client: Client,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    event: Event,
) -> None:
    make_reservation(event=event, user=attendee, status=Reservation.Status.CONFIRMED)
    make_waitlist_entry(event=event, user=attendee)
    client.force_login(attendee)

    section = booking_section(page(client, event))

    assertInHTML('<p>Your seat is confirmed.</p>', section)
    assert 'waitlist' not in section


# The owner's link to the edit page: each test also opens the edit page, so the link can't drift from what it allows.


@pytest.mark.parametrize('status', [PUBLISHED, Event.Status.DRAFT])
def test_owner_gets_a_link_to_the_edit_page(client: Client, owner: User, event: Event, status: str) -> None:
    event.status = status
    event.save()
    client.force_login(owner)

    html = page(client, event)

    assertInHTML(f'<a href="{edit_url(event)}">Edit event</a>', html)
    assert client.get(edit_url(event)).status_code == 200


@pytest.mark.parametrize('role', OTHER_ROLES)
def test_edit_link_is_only_for_the_owner(
    client: Client,
    make_user: MakeUser,
    make_organizer: MakeUser,
    event: Event,
    role: str,
) -> None:
    log_in_as(client, role, make_user, make_organizer)

    html = page(client, event)

    assert edit_url(event) not in html
    # A visitor is sent to log in, and anyone else is refused.
    assert client.get(edit_url(event)).status_code == (302 if role == 'visitor' else 403)


def test_owner_no_longer_an_organizer_gets_no_edit_link(client: Client, owner: User, event: Event) -> None:
    owner.groups.clear()
    client.force_login(owner)

    html = page(client, event)

    assert edit_url(event) not in html
    assert client.get(edit_url(event)).status_code == 403


def test_owner_gets_no_edit_link_once_cancelled(client: Client, owner: User, cancelled: Event) -> None:
    client.force_login(owner)

    html = page(client, cancelled)

    assert edit_url(cancelled) not in html
    assert client.get(edit_url(cancelled)).status_code == 404


def test_owner_page_asks_for_organizers_group_once(client: Client, owner: User, draft: Event) -> None:
    # Showing the draft, the edit link and the header's organizer links all need it.
    client.force_login(owner)

    with CaptureQueriesContext(connection) as queries:
        page(client, draft)

    assert sum('"auth_group"' in query['sql'] for query in queries.captured_queries) == 1
