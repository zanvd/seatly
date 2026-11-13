from django.test import Client
from django.urls import reverse
from pytest_django.asserts import assertInHTML, assertTemplateUsed


def test_event_list_header_shows_tagline(client: Client) -> None:
    response = client.get(reverse('events:event_list'))

    assert response.status_code == 200
    assertTemplateUsed(response, 'events/event_list.html')
    assertInHTML(
        '<header class="page-header"><h1>Events</h1><p class="tagline">Grab a seat. We\'ll hold it.</p></header>',
        response.content.decode(),
    )
