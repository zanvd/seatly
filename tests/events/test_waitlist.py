import re
from datetime import datetime, timedelta

import pytest
from django.contrib.messages import get_messages
from django.http import HttpRequest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pytest_django import Settings
from pytest_django.asserts import assertInHTML, assertRedirects, assertTemplateUsed

from accounts.models import User
from events import views
from events.models import Event, Reservation, WaitlistEntry
from events.services import cancel_event, join_waitlist
from tests.factories import MakeEvent, MakeReservation, MakeUser, MakeWaitlistEntry

pytestmark = pytest.mark.django_db

PUBLISHED = Event.Status.PUBLISHED
HELD = Reservation.Status.HELD
CONFIRMED = Reservation.Status.CONFIRMED

ALREADY_RESERVED_MESSAGE = ('info', 'You already have a reservation for this event.')
ALREADY_WAITLISTED_MESSAGE = ('info', "You're already on the waitlist for this event.")
NOT_FULL_MESSAGE = ('info', 'This event has a free seat now, so you can reserve it instead.')
NOT_OPEN_MESSAGE = ('error', "This event's waitlist can't be joined.")
LEFT_MESSAGE = ('success', 'You left the waitlist.')
NOT_ON_LIST_MESSAGE = ('info', "You're not on the waitlist for this event.")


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
def full_event(event: Event, make_reservation: MakeReservation) -> Event:
    fill(event, make_reservation)
    return event


def detail_url(event: Event) -> str:
    return reverse('events:event_detail', args=[event.slug])


def waitlist_url(event: Event) -> str:
    return reverse('events:event_waitlist', args=[event.slug])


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


def fill(event: Event, make_reservation: MakeReservation) -> None:
    for _ in range(event.capacity):
        make_reservation(event=event, status=CONFIRMED)


def leave_link(event: Event) -> str:
    """The event page's link to the page that asks to confirm leaving."""
    return f'<a href="{waitlist_url(event)}">Leave the waitlist</a>'


def waitlisted(event: Event) -> list[User]:
    return [entry.user for entry in WaitlistEntry.objects.filter(event=event).select_related('user')]


def form_in(html: str) -> tuple[str, dict[str, str]]:
    """The action and the hidden fields of the page's form, as a browser would send them with the cookie it set."""
    form = re.search(r'<form[^>]* method="post" action="([^"]+)">(.*?)</form>', html, re.DOTALL)
    assert form is not None
    data = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form[2]))
    assert 'csrfmiddlewaretoken' in data
    return form[1], data


def test_waitlist_url() -> None:
    assert reverse('events:event_waitlist', args=['jazz-night']) == '/events/jazz-night/waitlist/'


# Joining


def test_attendee_joins_the_waitlist_of_a_full_event(client: Client, attendee: User, full_event: Event) -> None:
    client.force_login(attendee)

    response = client.post(waitlist_url(full_event))

    assertRedirects(response, detail_url(full_event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [('success', "You joined the waitlist. You're number 1.")]
    assert waitlisted(full_event) == [attendee]


def test_attendee_joins_at_the_end_of_the_waitlist(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    full_event: Event,
) -> None:
    ahead = [make_waitlist_entry(event=full_event).user for _ in range(2)]
    make_waitlist_entry()  # for another event
    client.force_login(attendee)

    response = client.post(waitlist_url(full_event))

    assert flashed(response.wsgi_request) == [('success', "You joined the waitlist. You're number 3.")]
    assert waitlisted(full_event) == [*ahead, attendee]


def test_event_page_then_shows_the_spot_and_the_way_off_the_list(
    client: Client,
    attendee: User,
    full_event: Event,
) -> None:
    client.force_login(attendee)

    response = client.post(waitlist_url(full_event), follow=True)

    html = response.content.decode()
    assertInHTML(
        '<div class="message message-success" role="status">You joined the waitlist. You\'re number 1.</div>',
        html,
    )
    section = booking_section(html)
    assertInHTML("<p>You're number 1 on the waitlist.</p>", section)
    assertInHTML(leave_link(full_event), section)
    assert 'Join the waitlist' not in section


def test_owner_can_join_the_waitlist_of_their_own_event(client: Client, owner: User, full_event: Event) -> None:
    client.force_login(owner)

    response = client.post(waitlist_url(full_event))

    assert flashed(response.wsgi_request)[0][0] == 'success'
    assert waitlisted(full_event) == [owner]


def test_attendee_with_an_inactive_reservation_can_join(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    full_event: Event,
) -> None:
    make_reservation(event=full_event, user=attendee, status=Reservation.Status.CANCELLED)
    client.force_login(attendee)

    client.post(waitlist_url(full_event))

    assert waitlisted(full_event) == [attendee]


# Joining only when the event is full and the user has no reservation


def test_event_with_a_free_seat_cannot_be_waited_for(client: Client, attendee: User, event: Event) -> None:
    client.force_login(attendee)

    response = client.post(waitlist_url(event), follow=True)

    assertRedirects(response, detail_url(event))
    assert flashed(response.wsgi_request) == [NOT_FULL_MESSAGE]
    assert not WaitlistEntry.objects.exists()
    assertInHTML('<button type="submit">Reserve a seat</button>', booking_section(response.content.decode()))


@pytest.mark.parametrize('others', [1, 0], ids=['full', 'seat-left'])
@pytest.mark.parametrize('status', [HELD, CONFIRMED])
def test_attendee_with_a_reservation_cannot_join(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
    status: str,
    others: int,
) -> None:
    # Full, with their seat and one other's, or not full: their reservation is the reason either way, not a free seat.
    for _ in range(others):
        make_reservation(event=event, status=CONFIRMED)
    make_reservation(event=event, user=attendee, status=status)
    client.force_login(attendee)

    response = client.post(waitlist_url(event))

    assertRedirects(response, detail_url(event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [ALREADY_RESERVED_MESSAGE]
    assert not WaitlistEntry.objects.exists()


def test_seat_freed_since_the_page_was_shown_cannot_be_waited_for(
    client: Client,
    make_reservation: MakeReservation,
    attendee: User,
    event: Event,
) -> None:
    # The page offered the waitlist, and a reservation was cancelled before the button was pressed.
    reservations = [make_reservation(event=event, status=CONFIRMED) for _ in range(event.capacity)]
    Reservation.objects.filter(pk=reservations[0].pk).update(status=Reservation.Status.CANCELLED)
    client.force_login(attendee)

    response = client.post(waitlist_url(event))

    assert flashed(response.wsgi_request) == [NOT_FULL_MESSAGE]
    assert not WaitlistEntry.objects.exists()


# Joining twice


@pytest.mark.parametrize('data', [{}, {'intent': 'toggle'}], ids=['no-intent', 'unknown-intent'])
def test_posting_again_without_an_intent_leaves_the_waitlist(
    client: Client,
    attendee: User,
    full_event: Event,
    data: dict[str, str],
) -> None:
    # One URL joins and leaves: the second request finds the user on the list.
    client.force_login(attendee)

    client.post(waitlist_url(full_event), data)
    response = client.post(waitlist_url(full_event), data)

    assert response.status_code == 302
    # After the first's message, which no page has shown yet.
    assert flashed(response.wsgi_request) == [
        ('success', "You joined the waitlist. You're number 1."),
        LEFT_MESSAGE,
    ]
    assert not WaitlistEntry.objects.exists()


def test_joining_again_with_the_intent_to_join_says_so_and_keeps_the_spot(
    client: Client,
    attendee: User,
    full_event: Event,
) -> None:
    # What a repeated or stale Join form sends: it never takes the user off the list.
    client.force_login(attendee)

    client.post(waitlist_url(full_event), {'intent': 'join'})
    response = client.post(waitlist_url(full_event), {'intent': 'join'})

    assertRedirects(response, detail_url(full_event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [
        ('success', "You joined the waitlist. You're number 1."),
        ALREADY_WAITLISTED_MESSAGE,
    ]
    assert waitlisted(full_event) == [attendee]


def test_joining_in_the_same_moment_as_another_request_says_so(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    attendee: User,
    full_event: Event,
) -> None:
    # Two requests that both find the user off the list: the second one's insert meets the unique constraint.
    join_waitlist(attendee, full_event)
    monkeypatch.setattr(views, 'leave_waitlist', lambda user, event: False)
    client.force_login(attendee)

    response = client.post(waitlist_url(full_event))

    assertRedirects(response, detail_url(full_event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [ALREADY_WAITLISTED_MESSAGE]
    assert waitlisted(full_event) == [attendee]


# Leaving


def test_attendee_leaves_the_waitlist(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    full_event: Event,
) -> None:
    ahead = make_waitlist_entry(event=full_event)
    make_waitlist_entry(event=full_event, user=attendee)
    behind = make_waitlist_entry(event=full_event)
    elsewhere = make_waitlist_entry(user=attendee)
    client.force_login(attendee)

    response = client.post(waitlist_url(full_event), follow=True)

    assertRedirects(response, detail_url(full_event))
    assert flashed(response.wsgi_request) == [LEFT_MESSAGE]
    # Others keep their places, and so does the user's spot at another event.
    assert set(WaitlistEntry.objects.all()) == {ahead, behind, elsewhere}
    section = booking_section(response.content.decode())
    assertInHTML('<button type="submit">Join the waitlist</button>', section)
    assert 'on the waitlist' not in section


def test_leaving_with_the_intent_to_leave_removes_only_the_attendee(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    full_event: Event,
) -> None:
    other = make_waitlist_entry(event=full_event)
    make_waitlist_entry(event=full_event, user=attendee)
    client.force_login(attendee)

    response = client.post(waitlist_url(full_event), {'intent': 'leave'})

    assertRedirects(response, detail_url(full_event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [LEFT_MESSAGE]
    assert list(WaitlistEntry.objects.all()) == [other]


def test_leaving_again_with_the_intent_to_leave_does_not_join(
    client: Client,
    attendee: User,
    full_event: Event,
) -> None:
    # What a repeated or stale Leave form sends, with the user already off the list: it never puts them on it, even
    # though the event is full, where a POST with no intent would.
    client.force_login(attendee)

    response = client.post(waitlist_url(full_event), {'intent': 'leave'})

    assertRedirects(response, detail_url(full_event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [NOT_ON_LIST_MESSAGE]
    assert not WaitlistEntry.objects.exists()


def test_leaving_with_the_intent_to_leave_after_the_event_was_cancelled_says_they_are_off_the_list(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    full_event: Event,
) -> None:
    # Cancelling the event emptied its waitlist, so a Leave form left open finds nothing, and doesn't say that the
    # waitlist can't be joined.
    make_waitlist_entry(event=full_event, user=attendee)
    cancel_event(full_event)
    client.force_login(attendee)

    response = client.post(waitlist_url(full_event), {'intent': 'leave'})

    assert flashed(response.wsgi_request) == [NOT_ON_LIST_MESSAGE]


def test_those_behind_move_up_when_an_attendee_leaves(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    make_user: MakeUser,
    full_event: Event,
) -> None:
    leaving, staying = make_user(), make_user()
    make_waitlist_entry(event=full_event, user=leaving)
    make_waitlist_entry(event=full_event, user=staying)
    client.force_login(leaving)
    client.post(waitlist_url(full_event))
    client.force_login(staying)

    response = client.get(detail_url(full_event))

    assertInHTML("<p>You're number 1 on the waitlist.</p>", booking_section(response.content.decode()))


def test_attendee_can_leave_while_a_seat_is_free(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    event: Event,
) -> None:
    # A seat freed up while they were on the list, and they would rather not have it.
    make_waitlist_entry(event=event, user=attendee)
    client.force_login(attendee)

    response = client.post(waitlist_url(event))

    assert flashed(response.wsgi_request) == [LEFT_MESSAGE]
    assert not WaitlistEntry.objects.exists()


@pytest.mark.parametrize(
    ('starts_in', 'ends_in'),
    [(-timedelta(hours=1), timedelta(hours=1)), (-timedelta(hours=3), -timedelta(hours=1))],
    ids=['under-way', 'ended'],
)
def test_attendee_can_leave_after_the_event_has_started(
    client: Client,
    make_event: MakeEvent,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    starts_in: timedelta,
    ends_in: timedelta,
) -> None:
    now = timezone.now()
    event = make_event(status=PUBLISHED, starts_at=now + starts_in, ends_at=now + ends_in)
    make_waitlist_entry(event=event, user=attendee)
    client.force_login(attendee)

    response = client.post(waitlist_url(event))

    assert flashed(response.wsgi_request) == [LEFT_MESSAGE]
    assert not WaitlistEntry.objects.exists()


# Events that have no waitlist to join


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
def test_event_that_is_not_open_cannot_be_waited_for(
    client: Client,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    owner: User,
    status: str,
    starts_in: timedelta,
    ends_in: timedelta,
) -> None:
    # The owner, so that their draft isn't a 404. Full, so the only thing in the way is the event's state.
    now = timezone.now()
    event = make_event(organizer=owner, status=status, capacity=1, starts_at=now + starts_in, ends_at=now + ends_in)
    make_reservation(event=event, status=CONFIRMED)
    client.force_login(owner)

    response = client.post(waitlist_url(event))

    assertRedirects(response, detail_url(event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [NOT_OPEN_MESSAGE]
    assert not WaitlistEntry.objects.exists()


def test_event_that_starts_now_cannot_be_waited_for(
    client: Client,
    frozen_now: datetime,
    make_event: MakeEvent,
    attendee: User,
) -> None:
    event = make_event(starts_at=frozen_now, status=PUBLISHED)
    client.force_login(attendee)

    response = client.post(waitlist_url(event))

    assert flashed(response.wsgi_request) == [NOT_OPEN_MESSAGE]
    assert not WaitlistEntry.objects.exists()


def test_event_cancelled_since_the_page_was_shown_cannot_be_waited_for(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    attendee: User,
    full_event: Event,
) -> None:
    # join_waitlist() goes by the stored event, not the one the view looked up.
    def cancelled_first(user: User, event: Event) -> WaitlistEntry:
        Event.objects.filter(pk=event.pk).update(status=Event.Status.CANCELLED)
        return join_waitlist(user, event)

    monkeypatch.setattr(views, 'join_waitlist', cancelled_first)
    client.force_login(attendee)

    response = client.post(waitlist_url(full_event))

    assert flashed(response.wsgi_request) == [NOT_OPEN_MESSAGE]
    assert not WaitlistEntry.objects.exists()


@pytest.mark.parametrize('method', ['get', 'post'])
@pytest.mark.parametrize('role', ['attendee', 'another_organizer'])
def test_someone_elses_draft_is_404_like_a_missing_event(
    client: Client,
    make_user: MakeUser,
    make_organizer: MakeUser,
    make_event: MakeEvent,
    owner: User,
    role: str,
    method: str,
) -> None:
    # Anything else would confirm that a draft with that slug exists, which its event page hides.
    draft = make_event(organizer=owner)
    client.force_login(make_organizer() if role == 'another_organizer' else make_user())

    missing = getattr(client, method)(reverse('events:event_waitlist', args=['no-such-event']))
    hidden = getattr(client, method)(waitlist_url(draft))

    assert hidden.status_code == missing.status_code == 404
    assert hidden.content == missing.content
    assert not WaitlistEntry.objects.exists()


@pytest.mark.parametrize('method', ['get', 'post'])
def test_draft_is_404_for_owner_no_longer_an_organizer(
    client: Client,
    make_event: MakeEvent,
    owner: User,
    method: str,
) -> None:
    draft = make_event(organizer=owner)
    owner.groups.clear()
    client.force_login(owner)

    response = getattr(client, method)(waitlist_url(draft))

    assert response.status_code == 404
    assert not WaitlistEntry.objects.exists()


def test_joining_event_deleted_after_its_lookup_is_404(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    attendee: User,
    event: Event,
) -> None:
    # Such as in the admin, between the view's lookup and the join.
    def deleted_first(user: User, event: Event) -> WaitlistEntry:
        Event.objects.filter(pk=event.pk).delete()
        return join_waitlist(user, event)

    monkeypatch.setattr(views, 'join_waitlist', deleted_first)
    client.force_login(attendee)

    response = client.post(waitlist_url(event))

    assert response.status_code == 404


# Confirming that they leave


def test_leave_page_asks_to_confirm(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    full_event: Event,
) -> None:
    make_waitlist_entry(event=full_event)
    make_waitlist_entry(event=full_event, user=attendee)
    client.force_login(attendee)

    response = client.get(waitlist_url(full_event))

    assert response.status_code == 200
    assertTemplateUsed(response, 'events/waitlist_leave.html')
    html = main_content(response.content.decode())
    assertInHTML('<h1>Leave the waitlist for Jazz Night?</h1>', html)
    assertInHTML(
        "<p>You're number 2 on the waitlist. If you leave, you lose your place: joining again puts you at the end.</p>",
        html,
    )
    assert f'<form class="confirm-actions" method="post" action="{waitlist_url(full_event)}">' in html
    assert '<input type="hidden" name="intent" value="leave">' in html
    assert 'name="back"' not in html
    assertInHTML('<button type="submit">Leave the waitlist</button>', html)
    assertInHTML(f'<a href="{detail_url(full_event)}">Keep my place</a>', html)
    # Asking changes nothing.
    assert waitlisted(full_event)[-1] == attendee


def test_leave_page_goes_back_to_the_page_back_names(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    full_event: Event,
) -> None:
    make_waitlist_entry(event=full_event, user=attendee)
    client.force_login(attendee)

    response = client.get(f'{waitlist_url(full_event)}?back=my_reservations')

    html = main_content(response.content.decode())
    assert '<input type="hidden" name="back" value="my_reservations">' in html
    assertInHTML(f'<a href="{reverse("events:my_reservations")}">Keep my place</a>', html)


def test_leave_page_ignores_a_back_that_names_no_page(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    full_event: Event,
) -> None:
    make_waitlist_entry(event=full_event, user=attendee)
    client.force_login(attendee)

    response = client.get(f'{waitlist_url(full_event)}?back=https://example.com/')

    html = main_content(response.content.decode())
    assert 'name="back"' not in html
    assertInHTML(f'<a href="{detail_url(full_event)}">Keep my place</a>', html)


def test_leaving_goes_back_to_the_page_back_names(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    full_event: Event,
) -> None:
    make_waitlist_entry(event=full_event, user=attendee)
    client.force_login(attendee)

    response = client.post(waitlist_url(full_event), {'intent': 'leave', 'back': 'my_reservations'})

    assertRedirects(response, reverse('events:my_reservations'), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [LEFT_MESSAGE]
    assert not WaitlistEntry.objects.exists()


@pytest.mark.parametrize('back', ['', 'https://example.com/', '//example.com/', 'nowhere'])
def test_leaving_ignores_a_back_that_names_no_page(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    full_event: Event,
    back: str,
) -> None:
    # A name from BACK_PAGES or nothing: the field can't send anyone to another site.
    make_waitlist_entry(event=full_event, user=attendee)
    client.force_login(attendee)

    response = client.post(waitlist_url(full_event), {'intent': 'leave', 'back': back})

    assertRedirects(response, detail_url(full_event), fetch_redirect_response=False)


def test_leave_page_answers_head_and_options(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    full_event: Event,
) -> None:
    # As a TemplateView's page does, such as the page that asks to confirm cancelling a reservation.
    make_waitlist_entry(event=full_event, user=attendee)
    client.force_login(attendee)

    head = client.head(waitlist_url(full_event))
    options = client.options(waitlist_url(full_event))

    assert (head.status_code, head.content) == (200, b'')
    assert (options.status_code, options.headers['Allow']) == (200, 'GET, POST, HEAD, OPTIONS')
    assert waitlisted(full_event) == [attendee]


def test_leave_page_escapes_the_title(
    client: Client,
    make_event: MakeEvent,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
) -> None:
    event = make_event(title='<b>Jazz</b> Night', status=PUBLISHED)
    make_waitlist_entry(event=event, user=attendee)
    client.force_login(attendee)

    html = client.get(waitlist_url(event)).content.decode()

    assert '&lt;b&gt;Jazz&lt;/b&gt; Night' in html
    assert '<b>Jazz</b>' not in html


def test_leave_page_for_an_attendee_off_the_waitlist_goes_back_to_the_event(
    client: Client,
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    full_event: Event,
) -> None:
    # Such as from a link kept after leaving, or someone else's spot: asking never joins, and never shows another's.
    other = make_waitlist_entry(event=full_event)
    client.force_login(attendee)

    response = client.get(waitlist_url(full_event))

    assertRedirects(response, detail_url(full_event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == []
    assert list(WaitlistEntry.objects.all()) == [other]


def test_leave_link_on_the_event_page_asks_then_leaves(
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    full_event: Event,
) -> None:
    make_waitlist_entry(event=full_event, user=attendee)
    client = Client(enforce_csrf_checks=True)
    client.force_login(attendee)
    section = booking_section(client.get(detail_url(full_event)).content.decode())
    [link] = re.findall(r'<a href="([^"]+)">Leave the waitlist</a>', section)

    page = client.get(link)

    assert waitlisted(full_event) == [attendee]
    action, data = form_in(main_content(page.content.decode()))
    response = client.post(action, data)
    assertRedirects(response, detail_url(full_event), fetch_redirect_response=False)
    assert not WaitlistEntry.objects.exists()


def test_leave_link_on_my_reservations_asks_then_leaves(
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    full_event: Event,
) -> None:
    make_waitlist_entry(event=full_event, user=attendee)
    client = Client(enforce_csrf_checks=True)
    client.force_login(attendee)
    html = client.get(reverse('events:my_reservations')).content.decode()
    [link] = re.findall(r'<a href="([^"]+)" aria-describedby="waitlist-\d+">Leave the waitlist</a>', html)

    page = client.get(link)

    assert link == f'{waitlist_url(full_event)}?back=my_reservations'
    assert waitlisted(full_event) == [attendee]
    action, data = form_in(main_content(page.content.decode()))
    assert data['back'] == 'my_reservations'
    # Back to the page the link was on, like cancelling a reservation from it.
    response = client.post(action, data)
    assertRedirects(response, reverse('events:my_reservations'), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [LEFT_MESSAGE]
    assert not WaitlistEntry.objects.exists()


# Access


@pytest.mark.parametrize('method', ['get', 'post'])
def test_visitor_is_sent_to_log_in_and_back_to_the_event(
    client: Client,
    login_url: str,
    full_event: Event,
    method: str,
) -> None:
    # Back to the event's page, not to the waitlist URL, which is for a button's POST and a link's GET to confirm.
    response = getattr(client, method)(waitlist_url(full_event))

    assertRedirects(response, f'{login_url}?next={detail_url(full_event)}', fetch_redirect_response=False)
    assert not WaitlistEntry.objects.exists()


def test_visitor_is_sent_back_to_the_event_when_login_is_required_by_default(
    client: Client,
    settings: Settings,
    login_url: str,
    full_event: Event,
) -> None:
    # The middleware leaves the view to its own login check, so the redirect still comes back to the event's page.
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, 'django.contrib.auth.middleware.LoginRequiredMiddleware']

    response = client.post(waitlist_url(full_event))

    assertRedirects(response, f'{login_url}?next={detail_url(full_event)}', fetch_redirect_response=False)
    assert not WaitlistEntry.objects.exists()


def test_visitor_is_sent_to_log_in_without_the_event_being_looked_up(client: Client, login_url: str) -> None:
    # So a visitor can't tell a draft or a missing slug from an event.
    response = client.post(reverse('events:event_waitlist', args=['no-such-event']))

    assertRedirects(response, f'{login_url}?next=/events/no-such-event/', fetch_redirect_response=False)


def test_waitlist_needs_csrf_token(attendee: User, full_event: Event) -> None:
    client = Client(enforce_csrf_checks=True)
    client.force_login(attendee)

    response = client.post(waitlist_url(full_event))

    assert response.status_code == 403
    assert not WaitlistEntry.objects.exists()


def test_join_form_on_the_event_page_joins(attendee: User, full_event: Event) -> None:
    client = Client(enforce_csrf_checks=True)
    client.force_login(attendee)
    section = booking_section(client.get(detail_url(full_event)).content.decode())

    action, data = form_in(section)
    response = client.post(action, data)

    assertRedirects(response, detail_url(full_event), fetch_redirect_response=False)
    assert waitlisted(full_event) == [attendee]


def test_join_form_sent_twice_keeps_the_spot(attendee: User, full_event: Event) -> None:
    # A double click, or a copy of the page left open in another tab: the form says join, so the second one can't leave.
    client = Client(enforce_csrf_checks=True)
    client.force_login(attendee)
    action, data = form_in(booking_section(client.get(detail_url(full_event)).content.decode()))

    client.post(action, data)
    response = client.post(action, data)

    assert flashed(response.wsgi_request) == [
        ('success', "You joined the waitlist. You're number 1."),
        ALREADY_WAITLISTED_MESSAGE,
    ]
    assert waitlisted(full_event) == [attendee]


def test_leave_form_sent_twice_does_not_join_again(
    make_waitlist_entry: MakeWaitlistEntry,
    attendee: User,
    full_event: Event,
) -> None:
    # The same, the other way: the form says leave, so the second one can't put the user back at the end.
    make_waitlist_entry(event=full_event, user=attendee)
    client = Client(enforce_csrf_checks=True)
    client.force_login(attendee)
    action, data = form_in(main_content(client.get(waitlist_url(full_event)).content.decode()))

    client.post(action, data)
    response = client.post(action, data)

    assert flashed(response.wsgi_request) == [LEFT_MESSAGE, NOT_ON_LIST_MESSAGE]
    assert not WaitlistEntry.objects.exists()
