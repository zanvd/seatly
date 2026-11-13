from html.parser import HTMLParser

import pytest
from django.contrib import messages
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.middleware import SessionMiddleware
from django.contrib.staticfiles import finders
from django.http import HttpRequest, HttpResponse
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.test import RequestFactory
from pytest_django.asserts import assertInHTML

from accounts.models import User
from tests.factories import MakeUser

STYLESHEET = 'css/seatly.css'

# The brand and Events links, which every role sees.
ALWAYS = {'Seatly': '/', 'Events': '/'}
MY_RESERVATIONS = {'My reservations': '/me/reservations/'}
ORGANIZER_LINKS = {'New event': '/events/new/', 'Dashboard': '/dashboard/'}
LOG_OUT = {'Log out': None}


class NavItems(HTMLParser):
    """Collect each link and button in the page's <nav>, as label -> href (None for a button).

    An image's alt text counts towards the label, as it does towards the link's accessible name.
    """

    def __init__(self) -> None:
        super().__init__()
        self.items: dict[str, str | None] = {}
        self._in_nav = False
        self._open: tuple[str, str | None, list[str]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == 'nav':
            self._in_nav = True
        elif self._in_nav and tag in ('a', 'button'):
            self._open = (tag, dict(attrs).get('href'), [])
        elif self._open and tag == 'img':
            self._open[2].append(dict(attrs).get('alt') or '')

    def handle_endtag(self, tag: str) -> None:
        if tag == 'nav':
            self._in_nav = False
        elif self._open and tag == self._open[0]:
            _, href, text = self._open
            self.items[''.join(text).strip()] = href
            self._open = None

    def handle_data(self, data: str) -> None:
        if self._open:
            self._open[2].append(data)


def nav_items(html: str) -> dict[str, str | None]:
    parser = NavItems()
    parser.feed(html)
    return parser.items


def render_base(request: HttpRequest) -> str:
    return render_to_string('base.html', request=request)


@pytest.fixture
def visitor() -> AnonymousUser:
    return AnonymousUser()


@pytest.fixture
def attendee(make_user: MakeUser) -> User:
    return make_user()


@pytest.fixture
def organizer(make_organizer: MakeUser) -> User:
    return make_organizer()


@pytest.fixture
def staff(make_user: MakeUser) -> User:
    user = make_user()
    user.is_staff = True
    user.save(update_fields=['is_staff'])
    return user


@pytest.mark.parametrize(
    ('role', 'expected'),
    [
        ('visitor', {'Log in': '/auth/login/', 'Sign up': '/auth/signup/'}),
        ('attendee', MY_RESERVATIONS | LOG_OUT),
        ('organizer', MY_RESERVATIONS | ORGANIZER_LINKS | LOG_OUT),
        ('staff', MY_RESERVATIONS | {'Admin': '/admin/'} | LOG_OUT),
    ],
)
def test_nav_shows_links_for_role(
    request: pytest.FixtureRequest,
    rf: RequestFactory,
    role: str,
    expected: dict[str, str | None],
) -> None:
    http_request = rf.get('/')
    http_request.user = request.getfixturevalue(role)

    html = render_base(http_request)

    assert nav_items(html) == ALWAYS | expected


def test_messages_render_as_flash_banners(rf: RequestFactory) -> None:
    request = rf.get('/')
    request.user = AnonymousUser()
    SessionMiddleware(lambda r: HttpResponse()).process_request(request)
    MessageMiddleware(lambda r: HttpResponse()).process_request(request)
    messages.success(request, 'Seat held.')
    messages.error(request, 'That event is <b>full</b>.')

    html = render_base(request)

    assertInHTML('<div class="message message-success" role="status">Seat held.</div>', html)
    assertInHTML('<div class="message message-error" role="alert">That event is &lt;b&gt;full&lt;/b&gt;.</div>', html)


def test_no_messages_render_no_banner_area(rf: RequestFactory) -> None:
    request = rf.get('/')
    request.user = AnonymousUser()

    assert 'class="messages"' not in render_base(request)


def test_base_links_stylesheet_that_staticfiles_finds(rf: RequestFactory) -> None:
    request = rf.get('/')
    request.user = AnonymousUser()

    html = render_base(request)

    assertInHTML(f'<link rel="stylesheet" href="{static(STYLESHEET)}">', html)
    assert finders.find(STYLESHEET) is not None
