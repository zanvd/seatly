from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.contrib.messages import get_messages
from django.core.mail import EmailMessage
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pytest_django import DjangoCaptureOnCommitCallbacks, Settings
from pytest_django.asserts import assertContains, assertNotContains, assertRedirects, assertTemplateUsed

from accounts.models import User
from events.models import Event, Reservation, WaitlistEntry
from tests.factories import MakeEvent, MakeReservation, MakeUser, MakeWaitlistEntry

pytestmark = pytest.mark.django_db

CREATE_URL = '/events/new/'

# The form sends local times: a time of year when no time zone changes its clocks, so the posted time is never
# ambiguous, whatever TIME_ZONE is. Next year, so it's always in the future.
START = datetime(timezone.now().year + 1, 6, 15, 19, 30, tzinfo=UTC)


def local(value: datetime) -> str:
    """The value as a datetime-local input sends it: local time to the minute."""
    return timezone.localtime(value).strftime('%Y-%m-%dT%H:%M')


def new_event_data(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        'title': 'Jazz Night',
        'description': 'Live jazz.',
        'venue': 'Blue Room',
        'starts_at': local(START),
        'ends_at': local(START + timedelta(hours=2)),
        'capacity': 40,
        'status': Event.Status.PUBLISHED,
    }
    return data | overrides


def event_data(event: Event, **overrides: Any) -> dict[str, Any]:
    """POST data for the edit form, as a browser sends it after loading the page unchanged."""
    data: dict[str, Any] = {
        'title': event.title,
        'description': event.description,
        'venue': event.venue,
        'starts_at': local(event.starts_at),
        'ends_at': local(event.ends_at),
        'capacity': event.capacity,
        'status': event.status,
    }
    return data | overrides


def edit_url(event: Event) -> str:
    return reverse('events:event_edit', args=[event.slug])


def messages(response: Any) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


@pytest.fixture
def organizer(make_organizer: MakeUser) -> User:
    return make_organizer()


@pytest.fixture
def event(make_event: MakeEvent, organizer: User) -> Event:
    return make_event(
        organizer=organizer,
        title='Jazz Night',
        starts_at=START,
        ends_at=START + timedelta(hours=2),
        capacity=10,
    )


@pytest.fixture
def organizer_client(client: Client, organizer: User) -> Client:
    client.force_login(organizer)
    return client


# Create: access


def test_urls() -> None:
    assert reverse('events:event_create') == CREATE_URL
    assert reverse('events:event_edit', args=['jazz-night']) == '/events/jazz-night/edit/'


def test_anonymous_user_is_sent_to_login_from_new_event(client: Client, login_url: str) -> None:
    response = client.get(CREATE_URL)

    assertRedirects(response, f'{login_url}?next={CREATE_URL}', fetch_redirect_response=False)


def test_attendee_gets_403_on_new_event(client: Client, make_user: MakeUser) -> None:
    client.force_login(make_user())

    get_response = client.get(CREATE_URL)
    post_response = client.post(CREATE_URL, new_event_data())

    assert get_response.status_code == 403
    assert post_response.status_code == 403
    assert not Event.objects.exists()


def test_organizer_gets_empty_form_with_draft_status(organizer_client: Client) -> None:
    response = organizer_client.get(CREATE_URL)

    assert response.status_code == 200
    assertTemplateUsed(response, 'events/event_form.html')
    assertContains(response, '<h1>New event</h1>', html=True)
    form = response.context['form']
    assert list(form.fields) == ['title', 'description', 'venue', 'starts_at', 'ends_at', 'capacity', 'status']
    assert form['status'].value() == Event.Status.DRAFT
    assertContains(response, '<input type="datetime-local" name="starts_at" required id="id_starts_at">', html=True)
    assertNotContains(response, 'View event')


# Create


def test_organizer_creates_event(organizer_client: Client, organizer: User) -> None:
    response = organizer_client.post(CREATE_URL, new_event_data())

    event = Event.objects.get()
    assertRedirects(response, edit_url(event), fetch_redirect_response=False)
    assert messages(response) == ['Event created.']
    assert event.organizer == organizer
    assert event.slug == 'jazz-night'
    assert (event.title, event.description, event.venue) == ('Jazz Night', 'Live jazz.', 'Blue Room')
    assert (event.starts_at, event.ends_at) == (START, START + timedelta(hours=2))
    assert event.capacity == 40
    assert event.status == Event.Status.PUBLISHED


def test_posted_organizer_and_slug_are_ignored(
    organizer_client: Client,
    organizer: User,
    make_organizer: MakeUser,
) -> None:
    other = make_organizer()

    organizer_client.post(CREATE_URL, new_event_data(organizer=other.pk, slug='my-own-slug'))

    event = Event.objects.get()
    assert event.organizer == organizer
    assert event.slug == 'jazz-night'


def test_slug_is_numbered_when_title_is_taken(organizer_client: Client, make_event: MakeEvent) -> None:
    make_event(title='Jazz Night')

    organizer_client.post(CREATE_URL, new_event_data())

    assert Event.objects.latest('pk').slug == 'jazz-night-1'


def test_status_cannot_be_cancelled(organizer_client: Client) -> None:
    response = organizer_client.post(CREATE_URL, new_event_data(status=Event.Status.CANCELLED))

    assert response.status_code == 200
    assert response.context['form'].has_error('status', code='invalid_choice')
    assert not Event.objects.exists()


# Edit: access


def test_anonymous_user_is_sent_to_login_from_edit(client: Client, login_url: str, event: Event) -> None:
    url = edit_url(event)

    response = client.get(url)

    assertRedirects(response, f'{login_url}?next={url}', fetch_redirect_response=False)


def test_attendee_gets_403_editing_event(client: Client, make_user: MakeUser, event: Event) -> None:
    client.force_login(make_user())

    response = client.get(edit_url(event))

    assert response.status_code == 403


def test_another_organizer_gets_403_editing_event(client: Client, make_organizer: MakeUser, event: Event) -> None:
    # Published, since someone else's draft is a 404 (see the next test).
    event.status = Event.Status.PUBLISHED
    event.save()
    client.force_login(make_organizer())

    get_response = client.get(edit_url(event))
    post_response = client.post(edit_url(event), event_data(event, title='Blues Night'))

    assert get_response.status_code == 403
    assert post_response.status_code == 403
    event.refresh_from_db()
    assert event.title == 'Jazz Night'


def test_another_organizers_draft_is_404_like_a_missing_event(
    client: Client,
    make_organizer: MakeUser,
    event: Event,
) -> None:
    # A 403 would confirm that a draft with that slug exists, which its event page hides too.
    assert event.status == Event.Status.DRAFT
    client.force_login(make_organizer())

    missing = client.get(reverse('events:event_edit', args=['no-such-event']))
    hidden = client.get(edit_url(event))
    post_response = client.post(edit_url(event), event_data(event, title='Blues Night'))

    assert hidden.status_code == missing.status_code == post_response.status_code == 404
    assert hidden.content == missing.content
    event.refresh_from_db()
    assert event.title == 'Jazz Night'


def test_cancelled_event_cannot_be_edited(organizer_client: Client, event: Event) -> None:
    event.status = Event.Status.CANCELLED
    event.save()

    response = organizer_client.post(edit_url(event), event_data(event, status=Event.Status.PUBLISHED))

    assert response.status_code == 404
    event.refresh_from_db()
    assert event.status == Event.Status.CANCELLED


def test_owner_gets_form_with_current_values(organizer_client: Client, event: Event) -> None:
    response = organizer_client.get(edit_url(event))

    assert response.status_code == 200
    assertTemplateUsed(response, 'events/event_form.html')
    assertContains(response, '<h1>Edit event</h1>', html=True)
    form = response.context['form']
    assert form.instance == event
    assert form['title'].value() == 'Jazz Night'
    assertContains(response, f'value="{local(event.starts_at)}"')


def test_edit_page_links_to_the_event_page(organizer_client: Client, event: Event) -> None:
    detail_url = reverse('events:event_detail', args=[event.slug])

    response = organizer_client.get(edit_url(event))

    assertContains(response, f'<a href="{detail_url}">View event</a>', html=True)
    # The owner can open it even while it's a draft.
    assert event.status == Event.Status.DRAFT
    assert organizer_client.get(detail_url).status_code == 200


def test_failed_edit_keeps_links_on_the_stored_slug(organizer_client: Client, event: Event) -> None:
    detail_url = reverse('events:event_detail', args=[event.slug])

    response = organizer_client.post(edit_url(event), event_data(event, title='Blues Night', capacity=0))

    assert response.status_code == 200
    assertContains(response, f'action="{edit_url(event)}"')
    assertContains(response, f'<a href="{detail_url}">View event</a>', html=True)
    assertNotContains(response, 'blues-night')


# Edit


def test_owner_edits_event(organizer_client: Client, organizer: User, event: Event) -> None:
    new_start = START + timedelta(days=1)
    data = event_data(
        event,
        title='Blues Night',
        description='Live blues.',
        venue='Red Room',
        starts_at=local(new_start),
        ends_at=local(new_start + timedelta(hours=3)),
        capacity=20,
        status=Event.Status.PUBLISHED,
    )

    response = organizer_client.post(edit_url(event), data)

    assertRedirects(response, edit_url(event), fetch_redirect_response=False)
    assert messages(response) == ['Changes saved.']
    event.refresh_from_db()
    assert (event.title, event.description, event.venue) == ('Blues Night', 'Live blues.', 'Red Room')
    assert (event.starts_at, event.ends_at) == (new_start, new_start + timedelta(hours=3))
    assert event.capacity == 20
    assert event.status == Event.Status.PUBLISHED
    # The slug and the organizer stay as they were.
    assert event.slug == 'jazz-night'
    assert event.organizer == organizer


def test_posted_organizer_and_slug_are_ignored_on_edit(
    organizer_client: Client,
    organizer: User,
    make_organizer: MakeUser,
    event: Event,
) -> None:
    other = make_organizer()

    response = organizer_client.post(edit_url(event), event_data(event, organizer=other.pk, slug='my-own-slug'))

    assertRedirects(response, edit_url(event), fetch_redirect_response=False)
    event.refresh_from_db()
    assert event.organizer == organizer
    assert event.slug == 'jazz-night'


def test_unchanged_times_keep_their_seconds(organizer_client: Client, make_event: MakeEvent, organizer: User) -> None:
    # As set in the admin, which takes seconds. The picker sends both back as 19:30: saved as posted, the event would
    # end as it starts and fail validation.
    starts_at, ends_at = START + timedelta(seconds=10), START + timedelta(seconds=50)
    event = make_event(organizer=organizer, starts_at=starts_at, ends_at=ends_at)

    response = organizer_client.post(edit_url(event), event_data(event, description='A short set.'))

    assertRedirects(response, edit_url(event), fetch_redirect_response=False)
    event.refresh_from_db()
    assert (event.starts_at, event.ends_at, event.description) == (starts_at, ends_at, 'A short set.')


def test_changed_time_is_saved_to_the_minute(organizer_client: Client, make_event: MakeEvent, organizer: User) -> None:
    ends_at = START + timedelta(hours=2, seconds=10)
    event = make_event(organizer=organizer, starts_at=START + timedelta(seconds=10), ends_at=ends_at)
    new_start = START + timedelta(minutes=5)

    organizer_client.post(edit_url(event), event_data(event, starts_at=local(new_start)))

    event.refresh_from_db()
    assert (event.starts_at, event.ends_at) == (new_start, ends_at)


# Time zone


def test_posted_times_are_read_in_the_site_time_zone(organizer_client: Client, settings: Settings) -> None:
    settings.TIME_ZONE = 'Europe/Ljubljana'  # UTC+2 in June
    data = new_event_data(starts_at=f'{START.year}-06-15T21:30', ends_at=f'{START.year}-06-15T23:30')

    organizer_client.post(CREATE_URL, data)

    event = Event.objects.get()
    assert (event.starts_at, event.ends_at) == (START, START + timedelta(hours=2))


def test_edit_form_shows_times_in_the_site_time_zone(
    organizer_client: Client,
    settings: Settings,
    event: Event,
) -> None:
    settings.TIME_ZONE = 'Europe/Ljubljana'

    response = organizer_client.get(edit_url(event))

    assertContains(response, f'value="{START.year}-06-15T21:30"')
    assertContains(response, f'value="{START.year}-06-15T23:30"')


@pytest.mark.django_db(transaction=True)
def test_edit_locks_event_from_capacity_check_to_save(organizer_client: Client, event: Event) -> None:
    # So no seat can be held between the check and the save. Not in a test transaction: inside one,
    # select_for_update() would work even if the view opened no transaction of its own, which fails in production.
    queries: list[tuple[str, bool]] = []

    def record(execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]) -> Any:
        queries.append((sql, connection.in_atomic_block))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(record):
        organizer_client.get(edit_url(event))
    assert not any('FOR UPDATE' in sql for sql, _ in queries)
    queries.clear()

    with connection.execute_wrapper(record):
        response = organizer_client.post(edit_url(event), event_data(event, capacity=5))

    assertRedirects(response, edit_url(event), fetch_redirect_response=False)
    sqls = [sql for sql, _ in queries]
    lock = next(i for i, sql in enumerate(sqls) if 'FOR UPDATE' in sql)
    check = next(i for i, sql in enumerate(sqls) if 'FROM "events_reservation"' in sql)
    save = next(i for i, sql in enumerate(sqls) if sql.startswith('UPDATE "events_event"'))
    assert 'FROM "events_event"' in sqls[lock]
    assert lock < check < save
    # The view's transaction, and so the lock, is still open at the save.
    assert all(in_transaction for _, in_transaction in queries[lock : save + 1])


# Validation: one test per rule


@pytest.mark.parametrize('duration', [timedelta(0), timedelta(hours=-1)], ids=['ends-at-start', 'ends-before-start'])
def test_ends_at_must_be_after_starts_at(organizer_client: Client, duration: timedelta) -> None:
    response = organizer_client.post(CREATE_URL, new_event_data(ends_at=local(START + duration)))

    assert response.status_code == 200
    form = response.context['form']
    assert form.has_error('ends_at', code='not_after_start')
    # Reported once, on the field: the model's own check on the whole form is skipped.
    assert not form.non_field_errors()
    assert not Event.objects.exists()


def test_starts_at_must_be_in_the_future_on_create(organizer_client: Client) -> None:
    an_hour_ago = timezone.now() - timedelta(hours=1)
    data = new_event_data(starts_at=local(an_hour_ago), ends_at=local(an_hour_ago + timedelta(hours=2)))

    response = organizer_client.post(CREATE_URL, data)

    assert response.status_code == 200
    assert response.context['form'].has_error('starts_at', code='not_in_future')
    assert not Event.objects.exists()


def test_started_event_can_still_be_edited(organizer_client: Client, event: Event) -> None:
    an_hour_ago = timezone.now() - timedelta(hours=1)
    Event.objects.filter(pk=event.pk).update(starts_at=an_hour_ago, ends_at=an_hour_ago + timedelta(hours=2))
    event.refresh_from_db()

    response = organizer_client.post(edit_url(event), event_data(event, description='Running late.'))

    assertRedirects(response, edit_url(event), fetch_redirect_response=False)
    event.refresh_from_db()
    assert event.description == 'Running late.'


def test_capacity_must_be_at_least_one(organizer_client: Client) -> None:
    response = organizer_client.post(CREATE_URL, new_event_data(capacity=0))

    assert response.status_code == 200
    form = response.context['form']
    assert form.has_error('capacity', code='min_value')
    assert not form.non_field_errors()
    assertContains(response, 'min="1"')
    assert not Event.objects.exists()


@pytest.mark.parametrize(('capacity', 'saved'), [(4, False), (5, True)], ids=['below-taken', 'equal-to-taken'])
def test_capacity_cannot_drop_below_seats_taken(
    organizer_client: Client,
    make_reservation: MakeReservation,
    event: Event,
    capacity: int,
    saved: bool,
) -> None:
    for status in [Reservation.Status.HELD] * 3 + [Reservation.Status.CONFIRMED] * 2:
        make_reservation(event=event, status=status)
    # These don't take a seat.
    make_reservation(event=event, status=Reservation.Status.CANCELLED)
    make_reservation(event=event, status=Reservation.Status.EXPIRED)

    response = organizer_client.post(edit_url(event), event_data(event, capacity=capacity))

    event.refresh_from_db()
    if saved:
        assertRedirects(response, edit_url(event), fetch_redirect_response=False)
        assert event.capacity == capacity
    else:
        assert response.status_code == 200
        assert response.context['form'].has_error('capacity', code='below_seats_taken')
        assertContains(response, 'lowered below the seats already held or confirmed (5)')
        assert event.capacity == 10


def test_over_capacity_event_can_be_edited_without_lowering_capacity(
    organizer_client: Client,
    make_reservation: MakeReservation,
    make_event: MakeEvent,
    organizer: User,
) -> None:
    # Overbooked, say from the admin: the organizer can still fix a typo, or raise capacity part of the way.
    event = make_event(organizer=organizer, capacity=2)
    for _ in range(4):
        make_reservation(event=event)

    response = organizer_client.post(edit_url(event), event_data(event, venue='Blue Room', capacity=3))

    assertRedirects(response, edit_url(event), fetch_redirect_response=False)
    event.refresh_from_db()
    assert (event.venue, event.capacity) == ('Blue Room', 3)


def test_raising_the_capacity_gives_the_new_seats_to_the_waitlist(
    organizer_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    organizer: User,
) -> None:
    event = make_event(
        organizer=organizer,
        starts_at=START,
        ends_at=START + timedelta(hours=2),
        capacity=1,
        status=Event.Status.PUBLISHED,
    )
    make_reservation(event=event, status=Reservation.Status.CONFIRMED)
    first, second, third = (make_waitlist_entry(event=event) for _ in range(3))

    with django_capture_on_commit_callbacks(execute=True):
        response = organizer_client.post(edit_url(event), event_data(event, capacity=3))

    assertRedirects(response, edit_url(event), fetch_redirect_response=False)
    event.refresh_from_db()
    assert event.capacity == 3
    # The two seats it added, to the first two in line, who are each emailed.
    holds = Reservation.objects.filter(event=event, status=Reservation.Status.HELD).order_by('pk')
    assert [hold.user for hold in holds] == [first.user, second.user]
    assert list(WaitlistEntry.objects.all()) == [third]
    assert sorted(message.to for message in mailoutbox) == sorted([[first.user.email], [second.user.email]])


@pytest.mark.parametrize('capacity', [3, 2], ids=['unchanged', 'lowered'])
def test_an_edit_that_does_not_raise_the_capacity_leaves_the_waitlist_alone(
    organizer_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    organizer: User,
    capacity: int,
) -> None:
    # A free seat and a waitlist at once don't come from bookings (see join_waitlist()), but from the admin, say.
    event = make_event(
        organizer=organizer,
        starts_at=START,
        ends_at=START + timedelta(hours=2),
        capacity=3,
        status=Event.Status.PUBLISHED,
    )
    seat = make_reservation(event=event, status=Reservation.Status.CONFIRMED)
    entry = make_waitlist_entry(event=event)

    with django_capture_on_commit_callbacks() as callbacks:
        response = organizer_client.post(edit_url(event), event_data(event, venue='Blue Room', capacity=capacity))

    assertRedirects(response, edit_url(event), fetch_redirect_response=False)
    event.refresh_from_db()
    assert (event.venue, event.capacity) == ('Blue Room', capacity)
    assert list(Reservation.objects.all()) == [seat]
    assert list(WaitlistEntry.objects.all()) == [entry]
    assert callbacks == []


def test_raising_the_capacity_of_an_event_that_has_started_gives_no_seat_to_the_waitlist(
    organizer_client: Client,
    make_event: MakeEvent,
    make_waitlist_entry: MakeWaitlistEntry,
    organizer: User,
) -> None:
    # A hold on it could never be confirmed.
    now = timezone.now()
    event = make_event(
        organizer=organizer,
        starts_at=now - timedelta(hours=1),
        ends_at=now + timedelta(hours=1),
        capacity=1,
        status=Event.Status.PUBLISHED,
    )
    entry = make_waitlist_entry(event=event)

    response = organizer_client.post(edit_url(event), event_data(event, capacity=2))

    assertRedirects(response, edit_url(event), fetch_redirect_response=False)
    event.refresh_from_db()
    assert event.capacity == 2
    assert not Reservation.objects.exists()
    assert list(WaitlistEntry.objects.all()) == [entry]


@pytest.mark.parametrize(
    ('reservation_status', 'saved'),
    [
        (Reservation.Status.HELD, False),
        (Reservation.Status.CONFIRMED, False),
        (Reservation.Status.CANCELLED, True),
        (Reservation.Status.EXPIRED, True),
    ],
)
def test_published_event_cannot_go_back_to_draft_with_seats_taken(
    organizer_client: Client,
    make_reservation: MakeReservation,
    event: Event,
    reservation_status: str,
    saved: bool,
) -> None:
    event.status = Event.Status.PUBLISHED
    event.save()
    make_reservation(event=event, status=reservation_status)

    response = organizer_client.post(edit_url(event), event_data(event, status=Event.Status.DRAFT))

    event.refresh_from_db()
    if saved:
        assertRedirects(response, edit_url(event), fetch_redirect_response=False)
        assert event.status == Event.Status.DRAFT
    else:
        assert response.status_code == 200
        assert response.context['form'].has_error('status', code='seats_taken')
        assertContains(response, 'go back to draft while seats are held or confirmed (1)')
        assert event.status == Event.Status.PUBLISHED


def test_errors_and_text_are_escaped(organizer_client: Client) -> None:
    response = organizer_client.post(CREATE_URL, new_event_data(title='<script>alert(1)</script>', capacity=0))

    assertNotContains(response, '<script>alert(1)</script>')
    assertContains(response, '&lt;script&gt;alert(1)&lt;/script&gt;')
