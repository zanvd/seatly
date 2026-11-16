from collections.abc import Callable

import pytest
from django.contrib.auth.models import AnonymousUser
from django.forms import ModelForm
from django.test import Client
from django.urls import reverse
from django.views.generic import UpdateView
from pytest_django.asserts import assertRedirects

from accounts.models import User
from events.models import Event
from events.permissions import EventOwnerRequiredMixin, can_edit_event, can_view_event
from tests.factories import MakeEvent, MakeReservation, MakeUser

pytestmark = [pytest.mark.django_db, pytest.mark.urls('tests.events.urls')]


@pytest.fixture
def owner(make_organizer: MakeUser) -> User:
    return make_organizer()


@pytest.fixture
def event(make_event: MakeEvent, owner: User) -> Event:
    return make_event(organizer=owner, title='Jazz Night')


def title_url(event: Event) -> str:
    return reverse('event-title', args=[event.slug])


def edit_url(event: Event) -> str:
    return reverse('event-edit', args=[event.slug])


def test_anonymous_user_is_sent_to_login(client: Client, login_url: str, event: Event) -> None:
    url = title_url(event)

    response = client.get(url)

    assertRedirects(response, f'{login_url}?next={url}', fetch_redirect_response=False)


def test_attendee_gets_403(client: Client, make_user: MakeUser, event: Event) -> None:
    client.force_login(make_user())

    response = client.get(title_url(event))

    assert response.status_code == 403


def test_owner_gets_through(client: Client, owner: User, event: Event) -> None:
    client.force_login(owner)

    response = client.get(title_url(event))

    assert response.status_code == 200
    assert response.content == b'Jazz Night'


def test_another_organizer_gets_403(client: Client, make_organizer: MakeUser, event: Event) -> None:
    client.force_login(make_organizer())

    response = client.get(title_url(event))

    assert response.status_code == 403


def test_owner_removed_from_organizers_gets_403(client: Client, owner: User, event: Event) -> None:
    owner.groups.clear()
    client.force_login(owner)

    response = client.get(title_url(event))

    assert response.status_code == 403


def test_missing_event_is_404_for_organizers(client: Client, owner: User) -> None:
    client.force_login(owner)

    response = client.get(reverse('event-title', args=['no-such-event']))

    assert response.status_code == 404


def test_anonymous_user_is_sent_to_login_for_missing_event(client: Client, login_url: str) -> None:
    # The event is looked up only after the organizer check, so a 404 doesn't reveal which slugs exist.
    url = reverse('event-title', args=['no-such-event'])

    response = client.get(url)

    assertRedirects(response, f'{login_url}?next={url}', fetch_redirect_response=False)


def test_attendee_gets_403_for_missing_event(client: Client, make_user: MakeUser) -> None:
    client.force_login(make_user())

    response = client.get(reverse('event-title', args=['no-such-event']))

    assert response.status_code == 403


def test_owner_can_edit_with_update_view(client: Client, owner: User, event: Event) -> None:
    client.force_login(owner)

    response = client.post(edit_url(event), {'title': 'Blues Night'})

    assertRedirects(response, '/done/', fetch_redirect_response=False)
    event.refresh_from_db()
    assert event.title == 'Blues Night'


def test_another_organizer_cannot_edit_with_update_view(
    client: Client,
    make_organizer: MakeUser,
    event: Event,
) -> None:
    client.force_login(make_organizer())

    response = client.post(edit_url(event), {'title': 'Blues Night'})

    assert response.status_code == 403
    event.refresh_from_db()
    assert event.title == 'Jazz Night'


def test_update_view_still_looks_up_the_event_with_its_own_queryset(client: Client, owner: User, event: Event) -> None:
    event.status = Event.Status.CANCELLED
    event.save()
    client.force_login(owner)

    response = client.post(edit_url(event), {'title': 'Blues Night'})

    assert response.status_code == 404
    event.refresh_from_db()
    assert event.title == 'Jazz Night'


def test_event_outside_get_event_queryset_is_404(client: Client, owner: User, event: Event) -> None:
    event.status = Event.Status.CANCELLED
    event.save()
    client.force_login(owner)

    response = client.get(reverse('open-event-title', args=[event.slug]))

    assert response.status_code == 404


def test_owner_can_use_list_view_of_reservations(
    client: Client,
    make_reservation: MakeReservation,
    owner: User,
    event: Event,
) -> None:
    make_reservation(event=event)
    make_reservation(event=event)
    client.force_login(owner)

    response = client.get(reverse('event-reservations', args=[event.slug]))

    assert response.status_code == 200
    assert response.content == b'2'


def test_mixin_listed_after_view_class_is_rejected() -> None:
    with pytest.raises(TypeError, match='list the access mixin before the view class'):

        class EventUpdateView(UpdateView[Event, ModelForm[Event]], EventOwnerRequiredMixin):
            model = Event
            fields = ['title']


# can_view_event()

ROLES = ['owner', 'owner_outside_organizers', 'another_organizer', 'attendee', 'staff', 'superuser', 'visitor']


@pytest.fixture
def make_viewer(make_user: MakeUser, make_organizer: MakeUser, owner: User) -> Callable[[str], User | AnonymousUser]:
    def make(role: str) -> User | AnonymousUser:
        match role:
            case 'owner':
                return owner
            case 'owner_outside_organizers':
                owner.groups.clear()
                return owner
            case 'another_organizer':
                return make_organizer()
            case 'visitor':
                return AnonymousUser()
        user = make_user()
        user.is_staff = role in ('staff', 'superuser')
        user.is_superuser = role == 'superuser'
        user.save(update_fields=['is_staff', 'is_superuser'])
        return user

    return make


@pytest.mark.parametrize('status', [Event.Status.PUBLISHED, Event.Status.CANCELLED])
@pytest.mark.parametrize('role', ROLES)
def test_anyone_can_view_published_or_cancelled_event(
    make_viewer: Callable[[str], User | AnonymousUser],
    event: Event,
    role: str,
    status: str,
) -> None:
    event.status = status
    event.save()

    assert can_view_event(make_viewer(role), event)


@pytest.mark.parametrize('role', ROLES)
def test_only_owner_in_organizers_group_can_view_draft(
    make_viewer: Callable[[str], User | AnonymousUser],
    event: Event,
    role: str,
) -> None:
    assert event.status == Event.Status.DRAFT

    assert can_view_event(make_viewer(role), event) == (role == 'owner')


# can_edit_event()


@pytest.mark.parametrize('status', [Event.Status.DRAFT, Event.Status.PUBLISHED])
@pytest.mark.parametrize('role', ROLES)
def test_only_owner_in_organizers_group_can_edit_event(
    make_viewer: Callable[[str], User | AnonymousUser],
    event: Event,
    role: str,
    status: str,
) -> None:
    event.status = status
    event.save()

    assert can_edit_event(make_viewer(role), event) == (role == 'owner')


@pytest.mark.parametrize('role', ROLES)
def test_nobody_can_edit_cancelled_event(
    make_viewer: Callable[[str], User | AnonymousUser],
    event: Event,
    role: str,
) -> None:
    event.status = Event.Status.CANCELLED
    event.save()

    assert not can_edit_event(make_viewer(role), event)
