import json
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from django.contrib.auth.models import AnonymousUser
from django.contrib.staticfiles import finders
from django.http import HttpRequest
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.test import Client, RequestFactory
from pytest_django.asserts import assertInHTML, assertRedirects
from pytest_django.fixtures import Settings

# Every brand file base.html links, as staticfiles paths.
LINKED_BRAND_FILES = {
    'brand/favicon.ico',
    'brand/favicon.svg',
    'brand/apple-touch-icon.png',
    'brand/site.webmanifest',
    'brand/og-image.png',
    'brand/logo-wordmark-dark.svg',
}


class StaticPaths(HTMLParser):
    """Collect the staticfiles path of every href, src and content attribute that points into STATIC_URL."""

    def __init__(self) -> None:
        super().__init__()
        self.paths: set[str] = set()
        self._prefix = static('')

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if name in ('href', 'src', 'content') and value:
                # og:image is an absolute URL.
                path = urlsplit(value).path
                if path.startswith(self._prefix):
                    self.paths.add(path.removeprefix(self._prefix))


def render_base(request: HttpRequest) -> str:
    request.user = AnonymousUser()
    return render_to_string('base.html', request=request)


def test_head_links_icons_and_manifest_and_sets_theme_color(rf: RequestFactory) -> None:
    html = render_base(rf.get('/'))

    assertInHTML(f'<link rel="icon" href="{static("brand/favicon.ico")}" sizes="48x48">', html)
    assertInHTML(f'<link rel="icon" href="{static("brand/favicon.svg")}" type="image/svg+xml">', html)
    assertInHTML(f'<link rel="apple-touch-icon" href="{static("brand/apple-touch-icon.png")}">', html)
    assertInHTML(f'<link rel="manifest" href="{static("brand/site.webmanifest")}">', html)
    assertInHTML('<meta name="theme-color" content="#1F1B4D">', html)


def test_og_image_is_absolute_url_on_request_host(rf: RequestFactory, settings: Settings) -> None:
    settings.ALLOWED_HOSTS = ['seatly.example']

    html = render_base(rf.get('/', secure=True, headers={'host': 'seatly.example'}))

    assertInHTML(f'<meta property="og:image" content="https://seatly.example{static("brand/og-image.png")}">', html)


def test_og_image_left_out_for_disallowed_host(rf: RequestFactory, settings: Settings) -> None:
    # As for the 400 page for a bad Host, which renders with the request whose Host CommonMiddleware rejected.
    settings.ALLOWED_HOSTS = ['seatly.example']

    html = render_base(rf.get('/', headers={'host': 'evil.example'}))

    assert 'og:image' not in html


def test_og_image_left_out_without_request() -> None:
    # As for the 500 page, which renders with no request and so no context processors.
    html = render_to_string('base.html')

    assert 'og:image' not in html


def test_nav_shows_white_text_wordmark_on_ink_header(rf: RequestFactory) -> None:
    html = render_base(rf.get('/'))

    assertInHTML(
        f'<a class="brand" href="/">'
        f'<img src="{static("brand/logo-wordmark-dark.svg")}" alt="Seatly" width="113" height="32">'
        f'</a>',
        html,
    )


def test_every_brand_file_base_links_is_a_static_file(rf: RequestFactory) -> None:
    parser = StaticPaths()
    parser.feed(render_base(rf.get('/')))
    brand_paths = {path for path in parser.paths if path.startswith('brand/')}

    assert brand_paths == LINKED_BRAND_FILES
    missing = [path for path in brand_paths if finders.find(path) is None]
    assert missing == []


def test_every_manifest_icon_is_a_static_file() -> None:
    manifest = finders.find('brand/site.webmanifest')
    assert isinstance(manifest, str)
    icons = json.loads(Path(manifest).read_text())['icons']
    prefix = static('')

    assert icons
    for icon in icons:
        # The manifest hardcodes /static/brand/, so it breaks if STATIC_URL or the folder name changes.
        assert icon['src'].startswith(static('brand/'))
        assert finders.find(icon['src'].removeprefix(prefix)) is not None, icon['src']


def test_favicon_ico_redirects_to_static_file(client: Client) -> None:
    response = client.get('/favicon.ico')

    assertRedirects(response, static('brand/favicon.ico'), fetch_redirect_response=False)
