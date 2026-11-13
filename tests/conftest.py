from itertools import count

import pytest
from django.contrib.auth.models import Group
from django.db.models import Q
from pytest_django import Settings

from accounts.models import User
from accounts.roles import ORGANIZERS_GROUP
from tests.factories import MakeUser

# Before any test module imports it: by default pytest rewrites asserts only in test modules and conftest.py.
pytest.register_assert_rewrite('tests.helpers')


@pytest.fixture
def make_user(db: None, django_user_model: type[User]) -> MakeUser:
    """Create a user with unique defaults: user1 / user1@example.com, user2 / ..."""
    numbers = count(1)

    def free_username() -> str:
        # Skip numbers whose username or default email a test already used explicitly.
        while True:
            username = f'user{next(numbers)}'
            taken = Q(username=username) | Q(email__iexact=f'{username}@example.com')
            if not django_user_model.objects.filter(taken).exists():
                return username

    def make(
        *,
        username: str | None = None,
        email: str | None = None,
        password: str | None = None,
    ) -> User:
        username = username or free_username()
        return django_user_model.objects.create_user(
            username=username,
            email=email if email is not None else f'{username}@example.com',
            password=password,
        )

    return make


@pytest.fixture
def make_organizer(make_user: MakeUser) -> MakeUser:
    """Create a user, as make_user does, in the organizers group."""

    def make(
        *,
        username: str | None = None,
        email: str | None = None,
        password: str | None = None,
    ) -> User:
        user = make_user(username=username, email=email, password=password)
        # Not get(): a flush that skips post_migrate (serialized_rollback, available_apps) leaves no group behind.
        group, _ = Group.objects.get_or_create(name=ORGANIZERS_GROUP)
        user.groups.add(group)
        return user

    return make


@pytest.fixture
def login_url(settings: Settings) -> str:
    """Set LOGIN_URL to a known plain path and return it.

    Tests can then assert the exact redirect, and it works with test URLconfs, which have no login view a view name
    could resolve to.
    """
    url = '/login/'
    settings.LOGIN_URL = url
    return url
