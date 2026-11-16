from collections.abc import Callable

import pytest
from django.contrib.auth.models import AnonymousUser, Group
from django.template import engines
from django.test import RequestFactory
from pytest_django import DjangoAssertNumQueries

from accounts.models import User
from accounts.roles import is_organizer
from tests.factories import MakeUser

pytestmark = pytest.mark.django_db


def test_organizer_is_organizer(make_organizer: MakeUser) -> None:
    assert is_organizer(make_organizer())


def test_inactive_organizer_is_not_organizer(make_organizer: MakeUser) -> None:
    user = make_organizer()
    user.is_active = False
    user.save()

    assert not is_organizer(user)


def test_anonymous_user_is_not_organizer() -> None:
    assert not is_organizer(AnonymousUser())


def test_user_outside_group_is_not_organizer(make_user: MakeUser) -> None:
    user = make_user()
    user.groups.add(Group.objects.create(name='other'))

    assert not is_organizer(user)


def test_superuser_outside_group_is_not_organizer(make_user: MakeUser) -> None:
    user = make_user()
    user.is_staff = user.is_superuser = True
    user.save()

    assert not is_organizer(user)


def test_membership_is_asked_once_per_user_object(
    make_organizer: MakeUser,
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    user = make_organizer()

    with django_assert_num_queries(1):
        assert is_organizer(user)
        assert is_organizer(user)


def test_group_change_shows_once_the_user_is_fetched_again(make_organizer: MakeUser) -> None:
    user = make_organizer()
    assert is_organizer(user)

    user.groups.clear()

    assert is_organizer(user)
    assert not is_organizer(User.objects.get(pk=user.pk))


@pytest.mark.parametrize(('role', 'shown'), [('anonymous', False), ('attendee', False), ('organizer', True)])
def test_templates_get_is_organizer_flag(
    rf: RequestFactory,
    make_user: MakeUser,
    make_organizer: MakeUser,
    role: str,
    shown: bool,
) -> None:
    users: dict[str, Callable[[], User | AnonymousUser]] = {
        'anonymous': AnonymousUser,
        'attendee': make_user,
        'organizer': make_organizer,
    }
    request = rf.get('/')
    request.user = users[role]()
    # Rendering with a request runs the context processors in TEMPLATES, so this also checks it's registered.
    template = engines['django'].from_string('{% if is_organizer %}organizer{% endif %}')

    assert (template.render(request=request) == 'organizer') == shown


def test_templates_render_without_request_user(rf: RequestFactory) -> None:
    # As for the 400 page for a bad Host header, rendered before AuthenticationMiddleware sets request.user.
    template = engines['django'].from_string('{% if is_organizer %}organizer{% endif %}')

    assert template.render(request=rf.get('/')) == ''
