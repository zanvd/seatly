import pytest
from django.contrib.auth.models import Group
from django.core.management import CommandError, call_command
from pytest_django import Settings

from accounts.models import User
from accounts.roles import ORGANIZERS_GROUP, is_organizer
from events.management.commands.seed_demo import DEMO_PASSWORD
from events.models import Event, Reservation, WaitlistEntry
from tests.factories import MakeUser

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def debug_on(settings: Settings) -> None:
    settings.DEBUG = True


def seed() -> None:
    call_command('seed_demo', verbosity=0)


def row_counts() -> tuple[int, ...]:
    return tuple(model.objects.count() for model in (User, Event, Reservation, WaitlistEntry))


def test_creates_organizers_attendees_and_events() -> None:
    seed()

    organizers = User.objects.filter(groups__name=ORGANIZERS_GROUP)
    assert organizers.count() == 2
    assert User.objects.exclude(groups__name=ORGANIZERS_GROUP).count() == 10
    assert Event.objects.count() == 8
    assert all(is_organizer(user) for user in organizers)


def test_demo_users_can_log_in_with_the_documented_password() -> None:
    seed()

    assert all(user.check_password(DEMO_PASSWORD) for user in User.objects.all())


def test_emails_are_unique_ignoring_case() -> None:
    seed()

    emails = [email.lower() for email in User.objects.values_list('email', flat=True)]
    assert len(emails) == len(set(emails)) == 12


def test_covers_every_state() -> None:
    seed()

    statuses = set(Event.objects.values_list('status', flat=True))
    assert statuses == {Event.Status.DRAFT, Event.Status.PUBLISHED, Event.Status.CANCELLED}
    full = Event.objects.published().with_seats_left().filter(seats_left=0, waitlist_entries__isnull=False)
    assert full.exists()
    wanted = {Reservation.Status.HELD, Reservation.Status.CONFIRMED}
    assert all(wanted <= set(event.reservations.values_list('status', flat=True)) for event in full)
    assert Event.objects.published().with_seats_left().filter(seats_left=1).count() == 2
    assert set(Reservation.objects.values_list('status', flat=True)) == set(Reservation.Status.values)


def test_running_twice_adds_nothing() -> None:
    seed()
    counts = row_counts()

    seed()

    assert row_counts() == counts


def test_creates_the_organizers_group_when_missing() -> None:
    Group.objects.filter(name=ORGANIZERS_GROUP).delete()

    seed()

    assert Group.objects.get(name=ORGANIZERS_GROUP).user_set.count() == 2


def test_adds_an_organizer_back_to_the_group() -> None:
    seed()
    organizer = User.objects.get(username='organizer1')
    organizer.groups.clear()

    seed()

    assert User.objects.get(username='organizer1').groups.filter(name=ORGANIZERS_GROUP).exists()


def test_leaves_an_existing_user_as_it_is(make_user: MakeUser) -> None:
    existing = make_user(username='attendee1', email='mine@example.com', password='mine')

    seed()

    existing.refresh_from_db()
    assert existing.email == 'mine@example.com'
    assert existing.check_password('mine')


def test_refuses_an_email_that_another_user_has_ignoring_case(make_user: MakeUser) -> None:
    make_user(username='someone', email='Organizer1@Example.com')

    with pytest.raises(CommandError, match='organizer1@example.com'):
        seed()

    assert not Event.objects.exists()


def test_refuses_with_debug_off_unless_forced(settings: Settings) -> None:
    settings.DEBUG = False

    with pytest.raises(CommandError, match='--force'):
        seed()
    assert not User.objects.exists()

    call_command('seed_demo', force=True, verbosity=0)
    assert Event.objects.count() == 8
