import csv
import io
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pytest_django import DjangoAssertNumQueries, Settings
from pytest_django.asserts import assertRedirects

from accounts.models import User
from events.dashboard import csv_text
from events.models import Event, Reservation
from tests.factories import MakeEvent, MakeReservation, MakeUser, MakeWaitlistEntry

pytestmark = pytest.mark.django_db

DRAFT = Event.Status.DRAFT
PUBLISHED = Event.Status.PUBLISHED
CANCELLED = Event.Status.CANCELLED
HELD = Reservation.Status.HELD
CONFIRMED = Reservation.Status.CONFIRMED

HEADER = ['username', 'email', 'confirmed at']

# Logged in, but not in the organizers group: each gets 403 before the event is looked up.
NOT_ORGANIZER_ROLES = ['attendee', 'owner_outside_organizers', 'staff', 'superuser']


@pytest.fixture
def owner(make_organizer: MakeUser) -> User:
    return make_organizer()


@pytest.fixture
def event(make_event: MakeEvent, owner: User) -> Event:
    return make_event(organizer=owner, status=PUBLISHED, title='Jazz Night')


@pytest.fixture
def log_in_as(client: Client, make_user: MakeUser, make_organizer: MakeUser, owner: User) -> Callable[[str], None]:
    """Log the client in as a user in the role: one of NOT_ORGANIZER_ROLES, or 'another_organizer'."""

    def log_in(role: str) -> None:
        match role:
            case 'another_organizer':
                user = make_organizer()
            case 'owner_outside_organizers':
                owner.groups.clear()
                user = owner
            case _:
                user = make_user()
                user.is_staff = role in ('staff', 'superuser')
                user.is_superuser = role == 'superuser'
                user.save(update_fields=['is_staff', 'is_superuser'])
        client.force_login(user)

    return log_in


def csv_url(event: Event) -> str:
    return reverse('events:event_attendees_csv', args=[event.slug])


def rows(client: Client, event: Event) -> list[list[str]]:
    """The CSV's rows, header first."""
    response = client.get(csv_url(event))
    assert response.status_code == 200
    return list(csv.reader(io.StringIO(response.content.decode())))


# The URL


def test_export_is_at_dashboard_slug_attendees_csv(event: Event) -> None:
    assert csv_url(event) == f'/dashboard/{event.slug}/attendees.csv'


# What it serves


def test_owner_downloads_a_csv_attachment_named_after_the_slug(client: Client, owner: User, event: Event) -> None:
    client.force_login(owner)

    response = client.get(csv_url(event))

    assert event.slug == 'jazz-night'
    assert response.status_code == 200
    assert response['Content-Type'] == 'text/csv; charset=utf-8'
    assert response['Content-Disposition'] == 'attachment; filename="jazz-night.csv"'


def test_lists_each_confirmed_attendees_username_email_and_confirmation_time(
    client: Client,
    make_user: MakeUser,
    make_reservation: MakeReservation,
    owner: User,
    event: Event,
) -> None:
    ada = make_user(username='ada', email='ada@example.com')
    confirmed_at = datetime(2026, 11, 20, 12, 30, 5, tzinfo=UTC)
    make_reservation(event=event, user=ada, status=CONFIRMED, confirmed_at=confirmed_at)
    client.force_login(owner)

    assert rows(client, event) == [HEADER, ['ada', 'ada@example.com', '2026-11-20T12:30:05+00:00']]


def test_times_are_in_the_current_time_zone_with_their_offset(
    client: Client,
    make_reservation: MakeReservation,
    owner: User,
    event: Event,
    settings: Settings,
) -> None:
    settings.TIME_ZONE = 'Europe/Ljubljana'
    make_reservation(event=event, status=CONFIRMED, confirmed_at=datetime(2026, 11, 20, 12, 30, 5, tzinfo=UTC))
    client.force_login(owner)

    [_, [_, _, confirmed_at]] = rows(client, event)

    assert confirmed_at == '2026-11-20T13:30:05+01:00'


def test_lists_attendees_in_the_order_they_confirmed(
    client: Client,
    make_user: MakeUser,
    make_reservation: MakeReservation,
    owner: User,
    event: Event,
) -> None:
    now = timezone.now()
    # Created in another order than they confirmed.
    for name, ago in [('second', 1), ('third', 0), ('first', 2)]:
        make_reservation(
            event=event,
            user=make_user(username=name),
            status=CONFIRMED,
            confirmed_at=now - timedelta(hours=ago),
        )
    client.force_login(owner)

    assert [username for username, *_ in rows(client, event)[1:]] == ['first', 'second', 'third']


def test_leaves_out_every_reservation_that_is_not_confirmed(
    client: Client,
    make_user: MakeUser,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    owner: User,
    event: Event,
) -> None:
    make_reservation(event=event, user=make_user(username='confirmed'), status=CONFIRMED)
    make_reservation(event=event, user=make_user(username='held'), status=HELD)
    make_reservation(event=event, user=make_user(username='cancelled'), status=Reservation.Status.CANCELLED)
    make_reservation(event=event, user=make_user(username='expired'), status=Reservation.Status.EXPIRED)
    make_waitlist_entry(event=event, user=make_user(username='waiting'))
    client.force_login(owner)

    assert [username for username, *_ in rows(client, event)[1:]] == ['confirmed']


def test_a_user_whose_earlier_reservation_was_cancelled_is_listed_once_for_the_confirmed_one(
    client: Client,
    make_user: MakeUser,
    make_reservation: MakeReservation,
    owner: User,
    event: Event,
) -> None:
    user = make_user(username='returning')
    make_reservation(event=event, user=user, status=Reservation.Status.CANCELLED)
    make_reservation(event=event, user=user, status=CONFIRMED)
    client.force_login(owner)

    assert [username for username, *_ in rows(client, event)[1:]] == ['returning']


def test_lists_only_this_events_attendees(
    client: Client,
    make_user: MakeUser,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    owner: User,
    event: Event,
) -> None:
    make_reservation(event=event, user=make_user(username='here'), status=CONFIRMED)
    # Another event of the owner's, and another organizer's.
    for name, other in [('same-owner', make_event(organizer=owner)), ('other-owner', make_event(status=PUBLISHED))]:
        make_reservation(event=other, user=make_user(username=name), status=CONFIRMED)
    client.force_login(owner)

    assert [username for username, *_ in rows(client, event)[1:]] == ['here']


def test_an_event_without_attendees_gets_just_the_header(client: Client, owner: User, event: Event) -> None:
    client.force_login(owner)

    assert rows(client, event) == [HEADER]


@pytest.mark.parametrize('status', [DRAFT, CANCELLED], ids=['draft', 'cancelled'])
def test_owner_can_export_an_event_in_any_status(
    client: Client,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    owner: User,
    status: Event.Status,
) -> None:
    other = make_event(organizer=owner, status=status)
    make_reservation(event=other, status=CONFIRMED)
    client.force_login(owner)

    [header, attendee] = rows(client, other)

    assert header == HEADER
    assert len(attendee) == 3


def test_values_with_commas_and_quotes_are_quoted(
    client: Client,
    make_user: MakeUser,
    make_reservation: MakeReservation,
    owner: User,
    event: Event,
) -> None:
    # A quoted local part is a valid email address, and has both a comma and quotes. Read back, it's still one value.
    make_reservation(event=event, user=make_user(username='ada', email='"a,b"@example.com'), status=CONFIRMED)
    client.force_login(owner)

    [_, [username, email, _]] = rows(client, event)

    assert (username, email) == ('ada', '"a,b"@example.com')


@pytest.mark.parametrize(
    ('username', 'email'),
    [
        ('+1+1', '=1+1@example.com'),
        ('-2+3', '-2+3@example.com'),
        # Lowercase, as the app stores usernames and emails.
        ('@sum', "+cmd|'/c'!a0@example.com"),
    ],
    ids=['plus-and-equals', 'minus', 'at-and-dde-shaped'],
)
def test_values_that_start_like_a_formula_are_made_text(
    client: Client,
    make_user: MakeUser,
    make_reservation: MakeReservation,
    owner: User,
    event: Event,
    username: str,
    email: str,
) -> None:
    # Both are accepted by the sign-up form's validators, so an attendee can pick them.
    make_reservation(event=event, user=make_user(username=username, email=email), status=CONFIRMED)
    client.force_login(owner)

    [_, [shown_username, shown_email, confirmed_at]] = rows(client, event)

    assert (shown_username, shown_email) == (f"'{username}", f"'{email}")
    # Only those two: the time is the server's own, and starts with a digit.
    assert confirmed_at[0].isdigit()


def test_formula_characters_inside_a_value_are_left_alone(
    client: Client,
    make_user: MakeUser,
    make_reservation: MakeReservation,
    owner: User,
    event: Event,
) -> None:
    make_reservation(event=event, user=make_user(username='a-b+c', email='a+b=c@example.com'), status=CONFIRMED)
    client.force_login(owner)

    [_, [username, email, _]] = rows(client, event)

    assert (username, email) == ('a-b+c', 'a+b=c@example.com')


@pytest.mark.parametrize('prefix', ['=', '+', '-', '@', '\t', '\r'])
def test_csv_text_prefixes_every_formula_starter(prefix: str) -> None:
    assert csv_text(f'{prefix}x') == f"'{prefix}x"


@pytest.mark.parametrize('value', ['', 'x', 'x=1', "'x", ' =x'])
def test_csv_text_leaves_other_values_alone(value: str) -> None:
    assert csv_text(value) == value


def test_the_browser_is_told_not_to_keep_a_copy(client: Client, owner: User, event: Event) -> None:
    client.force_login(owner)

    cache_control = client.get(csv_url(event))['Cache-Control']

    assert 'no-store' in cache_control
    assert 'private' in cache_control


def test_export_is_get_only(client: Client, owner: User, event: Event) -> None:
    client.force_login(owner)

    assert client.post(csv_url(event)).status_code == 405


# Who gets in


def test_visitor_is_sent_to_login(client: Client, login_url: str, event: Event) -> None:
    url = csv_url(event)

    response = client.get(url)

    assertRedirects(response, f'{login_url}?next={url}', fetch_redirect_response=False)


@pytest.mark.parametrize('role', [*NOT_ORGANIZER_ROLES, 'another_organizer'])
def test_only_the_owner_can_export(
    client: Client,
    log_in_as: Callable[[str], None],
    make_reservation: MakeReservation,
    event: Event,
    role: str,
) -> None:
    make_reservation(event=event, status=CONFIRMED)
    log_in_as(role)

    response = client.get(csv_url(event))

    assert response.status_code == 403
    assert 'Content-Disposition' not in response
    assert b'@example.com' not in response.content


def test_another_organizers_draft_is_404_like_a_missing_event(
    client: Client,
    make_event: MakeEvent,
    make_organizer: MakeUser,
    owner: User,
) -> None:
    # As on the edit page: it can't be told from a missing slug, so a draft's existence isn't given away.
    draft = make_event(organizer=owner, status=DRAFT)
    client.force_login(make_organizer())

    assert client.get(csv_url(draft)).status_code == 404


@pytest.mark.parametrize('role', NOT_ORGANIZER_ROLES)
def test_users_outside_the_organizers_group_get_403_for_a_draft_too(
    client: Client,
    log_in_as: Callable[[str], None],
    make_event: MakeEvent,
    owner: User,
    role: str,
) -> None:
    # Refused before the event is looked up, so the draft's existence isn't given away by a 404 either.
    draft = make_event(organizer=owner, status=DRAFT)
    log_in_as(role)

    assert client.get(csv_url(draft)).status_code == 403


def test_missing_event_is_404_for_organizers(client: Client, owner: User) -> None:
    client.force_login(owner)

    response = client.get('/dashboard/no-such-event/attendees.csv')

    assert response.status_code == 404


# Queries

# The session, the user, the organizers group, the event and the attendees.
CSV_QUERIES = 5


@pytest.mark.parametrize('attendees', [1, 10])
def test_export_runs_in_a_fixed_number_of_queries(
    client: Client,
    make_reservation: MakeReservation,
    owner: User,
    event: Event,
    django_assert_num_queries: DjangoAssertNumQueries,
    attendees: int,
) -> None:
    for _ in range(attendees):
        make_reservation(event=event, status=CONFIRMED)
    client.force_login(owner)

    with django_assert_num_queries(CSV_QUERIES):
        response = client.get(csv_url(event))

    assert response.status_code == 200
    assert len(response.content.decode().splitlines()) == attendees + 1
