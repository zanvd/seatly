import re
from collections.abc import Callable
from datetime import timedelta
from html.parser import HTMLParser
from typing import Any

import pytest
from django.contrib.messages import get_messages
from django.core.mail import EmailMessage
from django.http import HttpRequest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pytest_django import DjangoCaptureOnCommitCallbacks
from pytest_django.asserts import assertInHTML, assertRedirects, assertTemplateUsed

from accounts.models import User
from events import views
from events.models import Event, Reservation, WaitlistEntry
from events.services import cancel_event, publish_event
from tests.factories import MakeEvent, MakeReservation, MakeUser, MakeWaitlistEntry

pytestmark = pytest.mark.django_db

DRAFT = Event.Status.DRAFT
PUBLISHED = Event.Status.PUBLISHED
CANCELLED = Event.Status.CANCELLED

# Logged in, but not in the organizers group: each gets 403 from the publish and cancel views, before the event is
# looked up.
NOT_ORGANIZER_ROLES = ['attendee', 'owner_outside_organizers', 'staff', 'superuser']
# Another organizer gets 403 too, except for someone else's draft, which is a 404.
REFUSED_ROLES = [*NOT_ORGANIZER_ROLES, 'another_organizer']


@pytest.fixture
def owner(make_organizer: MakeUser) -> User:
    return make_organizer()


@pytest.fixture
def make_owned_event(make_event: MakeEvent, owner: User) -> MakeEvent:
    def make(**fields: Any) -> Event:
        return make_event(**{'organizer': owner, 'title': 'Jazz Night'} | fields)

    return make


@pytest.fixture
def draft(make_owned_event: MakeEvent) -> Event:
    return make_owned_event()


@pytest.fixture
def event(make_owned_event: MakeEvent) -> Event:
    return make_owned_event(status=PUBLISHED)


@pytest.fixture
def cancelled(make_owned_event: MakeEvent) -> Event:
    return make_owned_event(status=CANCELLED)


@pytest.fixture
def ended(make_owned_event: MakeEvent) -> Event:
    now = timezone.now()
    return make_owned_event(starts_at=now - timedelta(hours=3), ends_at=now - timedelta(hours=1), status=PUBLISHED)


@pytest.fixture
def log_in_as(client: Client, make_user: MakeUser, make_organizer: MakeUser, owner: User) -> Callable[[str], None]:
    """Log the client in as a user in the role, as in REFUSED_ROLES; a visitor stays logged out."""

    def log_in(role: str) -> None:
        match role:
            case 'visitor':
                return
            case 'owner':
                user = owner
            case 'owner_outside_organizers':
                owner.groups.clear()
                user = owner
            case 'another_organizer':
                user = make_organizer()
            case _:
                user = make_user()
                user.is_staff = role in ('staff', 'superuser')
                user.is_superuser = role == 'superuser'
                user.save(update_fields=['is_staff', 'is_superuser'])
        client.force_login(user)

    return log_in


def detail_url(event: Event) -> str:
    return reverse('events:event_detail', args=[event.slug])


def publish_url(event: Event) -> str:
    return reverse('events:event_publish', args=[event.slug])


def cancel_url(event: Event) -> str:
    return reverse('events:event_cancel', args=[event.slug])


def flashed(request: HttpRequest) -> list[tuple[str, str]]:
    return [(message.level_tag, str(message)) for message in get_messages(request)]


def stored_status(obj: Event | Reservation) -> str:
    obj.refresh_from_db()
    return obj.status


# Publishing


def test_owner_publishes_draft(client: Client, owner: User, draft: Event) -> None:
    client.force_login(owner)

    response = client.post(publish_url(draft))

    assertRedirects(response, detail_url(draft), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [('success', 'Event published.')]
    assert stored_status(draft) == PUBLISHED


def test_published_draft_is_public(client: Client, owner: User, draft: Event) -> None:
    client.force_login(owner)
    client.post(publish_url(draft))
    client.logout()

    response = client.get(detail_url(draft))

    assert response.status_code == 200


def test_publishing_published_event_says_so(client: Client, owner: User, event: Event) -> None:
    client.force_login(owner)

    response = client.post(publish_url(event))

    assertRedirects(response, detail_url(event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [('info', 'This event is already published.')]
    assert stored_status(event) == PUBLISHED


def test_cancelled_event_cannot_be_published(client: Client, owner: User, cancelled: Event) -> None:
    client.force_login(owner)

    response = client.post(publish_url(cancelled))

    assertRedirects(response, detail_url(cancelled), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [('error', "A cancelled event can't be published.")]
    assert stored_status(cancelled) == CANCELLED


def test_publish_is_post_only(client: Client, owner: User, draft: Event) -> None:
    client.force_login(owner)

    response = client.get(publish_url(draft))

    assert response.status_code == 405
    assert stored_status(draft) == DRAFT


def test_visitor_is_sent_to_log_in_to_publish(client: Client, login_url: str, draft: Event) -> None:
    url = publish_url(draft)

    response = client.post(url)

    assertRedirects(response, f'{login_url}?next={url}', fetch_redirect_response=False)
    assert stored_status(draft) == DRAFT


@pytest.mark.parametrize('role', NOT_ORGANIZER_ROLES)
def test_only_owner_can_publish(client: Client, log_in_as: Callable[[str], None], draft: Event, role: str) -> None:
    # Another organizer gets a 404 for the draft: see test_another_organizers_draft_is_404_like_a_missing_event().
    log_in_as(role)

    response = client.post(publish_url(draft))

    assert response.status_code == 403
    assert stored_status(draft) == DRAFT


def test_publishing_missing_event_is_404(client: Client, owner: User) -> None:
    client.force_login(owner)

    response = client.post(reverse('events:event_publish', args=['no-such-event']))

    assert response.status_code == 404


def test_publishing_event_deleted_after_the_access_check_is_404(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    owner: User,
    draft: Event,
) -> None:
    # Such as in the admin, between the access check's lookup and the publish.
    def deleted_first(event: Event) -> bool:
        Event.objects.filter(pk=event.pk).delete()
        return publish_event(event)

    monkeypatch.setattr(views, 'publish_event', deleted_first)
    client.force_login(owner)

    response = client.post(publish_url(draft))

    assert response.status_code == 404


def test_publish_needs_csrf_token(owner: User, draft: Event) -> None:
    client = Client(enforce_csrf_checks=True)
    client.force_login(owner)

    response = client.post(publish_url(draft))

    assert response.status_code == 403
    assert stored_status(draft) == DRAFT


# Cancelling: the confirmation step


def test_owner_is_asked_to_confirm(
    client: Client,
    make_reservation: MakeReservation,
    owner: User,
    event: Event,
) -> None:
    reservation = make_reservation(event=event)
    client.force_login(owner)

    response = client.get(cancel_url(event))

    assert response.status_code == 200
    assertTemplateUsed(response, 'events/event_cancel.html')
    html = response.content.decode()
    assertInHTML('<title>Cancel Jazz Night · Seatly</title>', html)
    assertInHTML('<h1>Cancel Jazz Night?</h1>', html)
    assert f'<form class="confirm-actions" method="post" action="{cancel_url(event)}">' in html
    assert 'name="csrfmiddlewaretoken"' in html
    assertInHTML('<button type="submit">Cancel event</button>', html)
    assertInHTML(f'<a href="{detail_url(event)}">Keep it</a>', html)
    # Asking changes nothing.
    assert stored_status(event) == PUBLISHED
    assert stored_status(reservation) == Reservation.Status.HELD


@pytest.mark.parametrize(
    ('reservations', 'waitlisted', 'notice'),
    [
        (0, 0, 'Nobody has a reservation or a waitlist spot yet.'),
        (
            1,
            0,
            "1 person has a reservation or a waitlist spot. Cancelling the event cancels it, and we'll email them.",
        ),
        (
            2,
            1,
            '3 people have a reservation or a waitlist spot. '
            "Cancelling the event cancels them, and we'll email each of them.",
        ),
    ],
    ids=['nobody', 'one', 'several'],
)
def test_confirmation_says_how_many_attendees_it_affects(
    client: Client,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    owner: User,
    event: Event,
    reservations: int,
    waitlisted: int,
    notice: str,
) -> None:
    for _ in range(reservations):
        make_reservation(event=event, status=Reservation.Status.CONFIRMED)
    for _ in range(waitlisted):
        make_waitlist_entry(event=event)
    make_reservation(event=event, status=Reservation.Status.CANCELLED)  # not affected
    client.force_login(owner)

    response = client.get(cancel_url(event))

    assertInHTML(f'<p>{notice}</p>', response.content.decode())


def test_confirmation_escapes_title(client: Client, owner: User, make_owned_event: MakeEvent) -> None:
    event = make_owned_event(title='<script>alert(1)</script>', status=PUBLISHED)
    client.force_login(owner)

    html = client.get(cancel_url(event)).content.decode()

    assert '<script>alert(1)</script>' not in html
    assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html


@pytest.mark.parametrize('kind', ['draft', 'cancelled', 'ended'])
def test_confirmation_for_event_that_cannot_be_cancelled_goes_to_its_page(
    client: Client,
    request: pytest.FixtureRequest,
    owner: User,
    kind: str,
) -> None:
    event: Event = request.getfixturevalue(kind)
    client.force_login(owner)

    response = client.get(cancel_url(event))

    assertRedirects(response, detail_url(event), fetch_redirect_response=False)


# Cancelling


def test_owner_cancels_event(
    client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_user: MakeUser,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    owner: User,
    event: Event,
) -> None:
    held, confirmed, waitlisted = make_user(), make_user(), make_user()
    held_reservation = make_reservation(event=event, user=held)
    confirmed_reservation = make_reservation(event=event, user=confirmed, status=Reservation.Status.CONFIRMED)
    make_waitlist_entry(event=event, user=waitlisted)
    client.force_login(owner)

    # Tests run inside a transaction, so on_commit() callbacks only run when captured and executed.
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(cancel_url(event))

    assertRedirects(response, detail_url(event), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [
        ('success', 'Event cancelled. Everyone who had a reservation or a waitlist spot gets an email.'),
    ]
    assert stored_status(event) == CANCELLED
    assert stored_status(held_reservation) == Reservation.Status.CANCELLED
    assert stored_status(confirmed_reservation) == Reservation.Status.CANCELLED
    assert not WaitlistEntry.objects.filter(event=event).exists()
    assert sorted(message.to for message in mailoutbox) == sorted([u.email] for u in (held, confirmed, waitlisted))


def test_cancelled_event_page_shows_notice(client: Client, owner: User, event: Event) -> None:
    client.force_login(owner)

    response = client.post(cancel_url(event), follow=True)

    assertInHTML('<p class="message message-error">This event has been cancelled.</p>', response.content.decode())


def test_cancelling_cancelled_event_says_so(
    client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    owner: User,
    cancelled: Event,
) -> None:
    # Such as from a second click on the button.
    client.force_login(owner)

    with django_capture_on_commit_callbacks() as callbacks:
        response = client.post(cancel_url(cancelled))

    assertRedirects(response, detail_url(cancelled), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [('info', 'This event was already cancelled.')]
    assert callbacks == []


def test_draft_cannot_be_cancelled(client: Client, owner: User, draft: Event) -> None:
    client.force_login(owner)

    response = client.post(cancel_url(draft))

    assertRedirects(response, detail_url(draft), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [('error', "A draft can't be cancelled.")]
    assert stored_status(draft) == DRAFT


def test_ended_event_cannot_be_cancelled(
    client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    make_reservation: MakeReservation,
    owner: User,
    ended: Event,
) -> None:
    reservation = make_reservation(event=ended, status=Reservation.Status.CONFIRMED)
    client.force_login(owner)

    with django_capture_on_commit_callbacks() as callbacks:
        response = client.post(cancel_url(ended))

    assertRedirects(response, detail_url(ended), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [('error', "An event that has ended can't be cancelled.")]
    assert stored_status(ended) == PUBLISHED
    assert stored_status(reservation) == Reservation.Status.CONFIRMED
    assert callbacks == []


@pytest.mark.parametrize('method', ['get', 'post'])
def test_visitor_is_sent_to_log_in_to_cancel(client: Client, login_url: str, event: Event, method: str) -> None:
    url = cancel_url(event)

    response = getattr(client, method)(url)

    assertRedirects(response, f'{login_url}?next={url}', fetch_redirect_response=False)
    assert stored_status(event) == PUBLISHED


@pytest.mark.parametrize('method', ['get', 'post'])
@pytest.mark.parametrize('role', REFUSED_ROLES)
def test_only_owner_can_cancel(
    client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    log_in_as: Callable[[str], None],
    make_reservation: MakeReservation,
    event: Event,
    role: str,
    method: str,
) -> None:
    reservation = make_reservation(event=event)
    log_in_as(role)

    with django_capture_on_commit_callbacks() as callbacks:
        response = getattr(client, method)(cancel_url(event))

    assert response.status_code == 403
    assert stored_status(event) == PUBLISHED
    assert stored_status(reservation) == Reservation.Status.HELD
    assert callbacks == []


def test_cancelling_missing_event_is_404(client: Client, owner: User) -> None:
    client.force_login(owner)

    response = client.post(reverse('events:event_cancel', args=['no-such-event']))

    assert response.status_code == 404


@pytest.mark.parametrize(
    ('method', 'url_name'),
    [('post', 'events:event_publish'), ('get', 'events:event_cancel'), ('post', 'events:event_cancel')],
    ids=['publish', 'cancel-confirm', 'cancel'],
)
def test_another_organizers_draft_is_404_like_a_missing_event(
    client: Client,
    make_organizer: MakeUser,
    draft: Event,
    method: str,
    url_name: str,
) -> None:
    # A 403 would confirm that a draft with that slug exists, which its event page and edit page hide too.
    client.force_login(make_organizer())
    send = getattr(client, method)

    missing = send(reverse(url_name, args=['no-such-event']))
    hidden = send(reverse(url_name, args=[draft.slug]))

    assert hidden.status_code == missing.status_code == 404
    assert hidden.content == missing.content
    assert stored_status(draft) == DRAFT


def test_cancelling_event_deleted_after_the_access_check_is_404(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    owner: User,
    event: Event,
) -> None:
    # Such as in the admin, between the access check's lookup and the cancel. Only an event without reservations can
    # be deleted.
    def deleted_first(event: Event) -> bool:
        Event.objects.filter(pk=event.pk).delete()
        return cancel_event(event)

    monkeypatch.setattr(views, 'cancel_event', deleted_first)
    client.force_login(owner)

    response = client.post(cancel_url(event))

    assert response.status_code == 404


def test_cancel_needs_csrf_token(owner: User, event: Event) -> None:
    client = Client(enforce_csrf_checks=True)
    client.force_login(owner)

    response = client.post(cancel_url(event))

    assert response.status_code == 403
    assert stored_status(event) == PUBLISHED


# The owner's actions on the event's page


def manage_section(client: Client, event: Event) -> str:
    """The event page's Manage event section, or '' if it has none."""
    response = client.get(detail_url(event))
    assert response.status_code == 200
    match = re.search(r'<section class="event-manage".*?</section>', response.content.decode(), re.DOTALL)
    return match.group() if match else ''


def edit_link(event: Event) -> str:
    return f'<a href="{reverse("events:event_edit", args=[event.slug])}">Edit event</a>'


def test_owner_can_edit_or_publish_draft_from_its_page(client: Client, owner: User, draft: Event) -> None:
    client.force_login(owner)

    section = manage_section(client, draft)

    assertInHTML(edit_link(draft), section)
    assert f'<form method="post" action="{publish_url(draft)}">' in section
    assert 'name="csrfmiddlewaretoken"' in section
    assertInHTML('<button type="submit">Publish</button>', section)
    assert cancel_url(draft) not in section


def test_owner_can_edit_or_cancel_published_event_from_its_page(client: Client, owner: User, event: Event) -> None:
    client.force_login(owner)

    section = manage_section(client, event)

    assertInHTML(edit_link(event), section)
    # A link to the confirmation step, not a form that cancels right away.
    assertInHTML(f'<a href="{cancel_url(event)}">Cancel event</a>', section)
    assert '<form' not in section


def test_owner_can_cancel_event_under_way_from_its_page(
    client: Client,
    owner: User,
    make_owned_event: MakeEvent,
) -> None:
    now = timezone.now()
    under_way = make_owned_event(starts_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=1), status=PUBLISHED)
    client.force_login(owner)

    section = manage_section(client, under_way)

    assertInHTML(f'<a href="{cancel_url(under_way)}">Cancel event</a>', section)


def test_ended_event_page_offers_only_edit(client: Client, owner: User, ended: Event) -> None:
    client.force_login(owner)

    section = manage_section(client, ended)

    assertInHTML(edit_link(ended), section)
    assert cancel_url(ended) not in section


def test_cancelled_event_page_has_no_owner_actions(client: Client, owner: User, cancelled: Event) -> None:
    client.force_login(owner)

    assert manage_section(client, cancelled) == ''


class EventArticleChildren(HTMLParser):
    """Collect the class, or the tag if it has none, of each element directly inside <article class="event">."""

    VOID_TAGS = frozenset({'br', 'hr', 'img', 'input', 'link', 'meta'})

    def __init__(self) -> None:
        super().__init__()
        self.children: list[str] = []
        self._depth: int | None = None  # inside the article: how deep; None outside it

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._depth is None:
            if tag == 'article' and dict(attrs).get('class') == 'event':
                self._depth = 0
            return
        if self._depth == 0:
            self.children.append(dict(attrs).get('class') or tag)
        if tag not in self.VOID_TAGS:
            self._depth += 1

    def handle_endtag(self, tag: str) -> None:
        if self._depth is not None:
            self._depth = None if self._depth == 0 else self._depth - 1


def test_owner_actions_sit_after_the_booking_panel(client: Client, owner: User, event: Event) -> None:
    # The layout puts the details in one column and these two panels in the other, in this order: anything else
    # directly in the article would take a grid cell of its own and push the panels out of place.
    client.force_login(owner)
    parser = EventArticleChildren()

    parser.feed(client.get(detail_url(event)).content.decode())

    assert parser.children == ['event-details', 'event-booking', 'event-manage']


@pytest.mark.parametrize('role', ['visitor', *REFUSED_ROLES])
def test_only_owner_sees_owner_actions(
    client: Client,
    log_in_as: Callable[[str], None],
    event: Event,
    role: str,
) -> None:
    log_in_as(role)

    assert manage_section(client, event) == ''
