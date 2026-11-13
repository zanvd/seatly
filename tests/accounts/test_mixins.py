import pytest
from django.test import Client
from django.urls import reverse
from django.views import View
from pytest_django.asserts import assertRedirects

from accounts.mixins import OrganizerRequiredMixin
from tests.factories import MakeUser

pytestmark = [pytest.mark.django_db, pytest.mark.urls('tests.accounts.urls')]


def test_anonymous_user_is_sent_to_login(client: Client, login_url: str) -> None:
    url = reverse('organizers-only')

    response = client.get(url)

    assertRedirects(response, f'{login_url}?next={url}', fetch_redirect_response=False)


def test_attendee_gets_403(client: Client, make_user: MakeUser) -> None:
    client.force_login(make_user())

    response = client.get(reverse('organizers-only'))

    assert response.status_code == 403


def test_every_organizer_gets_through(client: Client, make_organizer: MakeUser) -> None:
    for organizer in [make_organizer(), make_organizer()]:
        client.force_login(organizer)

        response = client.get(reverse('organizers-only'))

        assert response.status_code == 200


def test_mixin_listed_after_view_class_is_rejected() -> None:
    with pytest.raises(TypeError, match='list the access mixin before the view class'):

        class OrganizersOnlyView(View, OrganizerRequiredMixin):
            pass
