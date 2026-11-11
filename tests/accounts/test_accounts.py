import pytest
from django.db import IntegrityError
from django.test import Client
from django.urls import reverse

from accounts.models import User

pytestmark = pytest.mark.django_db

PASSWORD = '123qwe'


def add_form_data(*, username: str, email: str) -> dict[str, str]:
    return {
        'username': username,
        'email': email,
        'password1': PASSWORD,
        'password2': PASSWORD,
    }


def test_email_unique_ignoring_case(django_user_model: type[User]) -> None:
    django_user_model.objects.create_user(email='casey@example.com', username='casey1')
    with pytest.raises(IntegrityError):
        django_user_model.objects.create_user(email='CaSeY@example.com', username='casey2')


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
    assert response.context['adminform'].form.non_field_errors() == ['A user with that email already exists.']
    assert not django_user_model.objects.filter(username=username).exists()
