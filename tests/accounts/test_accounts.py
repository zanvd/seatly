import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import Client
from django.urls import reverse

from accounts.models import EMAIL_TAKEN_MESSAGE, User
from tests.factories import MakeUser
from tests.helpers import USERNAME_TAKEN_MESSAGE

pytestmark = pytest.mark.django_db

PASSWORD = '123qwe'


def add_form_data(*, username: str, email: str) -> dict[str, str]:
    return {
        'username': username,
        'email': email,
        'password1': PASSWORD,
        'password2': PASSWORD,
    }


def test_create_user_rejects_case_variant_of_taken_email(django_user_model: type[User]) -> None:
    django_user_model.objects.create_user(email='casey@example.com', username='casey1')
    with pytest.raises(IntegrityError):
        django_user_model.objects.create_user(email='CaSeY@example.com', username='casey2')


def test_create_user_rejects_case_variant_of_taken_username(django_user_model: type[User]) -> None:
    django_user_model.objects.create_user(username='casey', email='casey1@example.com')
    with pytest.raises(IntegrityError):
        django_user_model.objects.create_user(username='CaSeY', email='casey2@example.com')


@pytest.mark.parametrize(
    ('field', 'value', 'message'),
    [
        ('username', 'CaSeY', USERNAME_TAKEN_MESSAGE),
        ('email', 'CaSeY@example.com', EMAIL_TAKEN_MESSAGE),
    ],
)
def test_full_clean_reports_case_variant_clash_on_its_field(
    make_user: MakeUser,
    field: str,
    value: str,
    message: str,
) -> None:
    make_user(username='casey', email='casey@example.com')
    user = make_user(username='other', email='other@example.com')
    setattr(user, field, value)

    with pytest.raises(ValidationError) as excinfo:
        user.full_clean()

    assert excinfo.value.message_dict == {field: [message]}


def test_create_user_stores_username_and_email_lowercased(django_user_model: type[User]) -> None:
    user = django_user_model.objects.create_user(username='CaSeY', email='CaSeY@Example.com')

    assert (user.username, user.email) == ('casey', 'casey@example.com')


def test_create_user_lowercases_dotted_capital_i_to_plain_i(django_user_model: type[User]) -> None:
    # Not str.lower()'s 'i' plus a combining dot: a character longer, and not a valid username.
    user = django_user_model.objects.create_user(username='İvan', email='İvan@example.com')

    assert (user.username, user.email) == ('ivan', 'ivan@example.com')


def test_admin_add_form_requires_email(admin_client: Client, django_user_model: type[User]) -> None:
    username = 'foo'
    response = admin_client.post(reverse('admin:accounts_user_add'), add_form_data(username=username, email=''))

    assert response.status_code == 200
    assert response.context['adminform'].form.has_error('email', code='required')
    assert not django_user_model.objects.filter(username=username).exists()


def test_admin_add_form_rejects_email_differing_only_in_case(
    admin_client: Client,
    django_user_model: type[User],
) -> None:
    django_user_model.objects.create_user(email='casey@example.com', username='casey1')

    username = 'casey2'
    response = admin_client.post(
        reverse('admin:accounts_user_add'),
        add_form_data(username=username, email='CaSeY@example.com'),
    )

    assert response.status_code == 200
    form = response.context['adminform'].form
    assert form.errors['email'] == [EMAIL_TAKEN_MESSAGE]
    assert not form.non_field_errors()
    assert not django_user_model.objects.filter(username=username).exists()


def test_admin_add_form_rejects_username_differing_only_in_case(
    admin_client: Client,
    django_user_model: type[User],
) -> None:
    django_user_model.objects.create_user(username='casey', email='casey1@example.com')

    response = admin_client.post(
        reverse('admin:accounts_user_add'),
        add_form_data(username='CaSeY', email='casey2@example.com'),
    )

    assert response.status_code == 200
    form = response.context['adminform'].form
    assert form.errors['username'] == [USERNAME_TAKEN_MESSAGE]
    assert not form.non_field_errors()
    assert not django_user_model.objects.filter(email='casey2@example.com').exists()
