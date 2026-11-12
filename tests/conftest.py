from itertools import count

import pytest
from django.db.models import Q

from accounts.models import User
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
