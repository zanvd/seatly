import re
import time
from collections.abc import Callable
from typing import Any, NoReturn
from unittest import mock

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.cache import caches
from django.http import HttpRequest, HttpResponse, HttpResponseBase
from django.test import Client, RequestFactory
from django.urls import reverse
from pytest_django.asserts import assertRedirects
from redis.exceptions import ConnectionError as RedisConnectionError

from accounts.models import User
from events.models import Event, Reservation
from events.ratelimit import rate_limit
from tests.factories import MakeEvent, MakeUser

# The memory cache is emptied before and after each test, so no test starts with another's attempts counted.
pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures('memory_cache')]

PUBLISHED = Event.Status.PUBLISHED

LIMIT = 5
PERIOD = 60


@pytest.fixture
def attendee(make_user: MakeUser) -> User:
    return make_user()


@pytest.fixture
def event(make_event: MakeEvent) -> Event:
    return make_event(title='Jazz Night', capacity=10, status=PUBLISHED)


@pytest.fixture
def other_event(make_event: MakeEvent) -> Event:
    return make_event(title='Rock Night', capacity=10, status=PUBLISHED)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Stop the clock the memory cache expires entries by, and return a function that sets it to this many seconds
    after the test began.

    Stopped from the start, so a slow test can't run the clock on past an expiry the test means to be ahead of.
    """
    start = time.time()

    def set_to(seconds: float) -> None:
        monkeypatch.setattr(time, 'time', lambda: start + seconds)

    set_to(0)
    return set_to


def reserve_url(event: Event) -> str:
    return reverse('events:event_reserve', args=[event.slug])


def without_csrf_token(content: bytes) -> str:
    """The page, minus the CSRF token of the log out form in its header, which differs on every render."""
    return re.sub(r'name="csrfmiddlewaretoken" value="[^"]+"', '', content.decode())


def attempts(client: Client, event: Event, count: int) -> list[int]:
    """The status of each of this many reserve attempts, one after the other."""
    return [client.post(reserve_url(event)).status_code for _ in range(count)]


# The limit


def test_the_sixth_reserve_attempt_in_a_minute_is_429(client: Client, attendee: User, event: Event) -> None:
    client.force_login(attendee)

    statuses = attempts(client, event, LIMIT + 1)

    # The first reserves, the next four say the seat is held already, and each of them redirects to the event's page.
    assert statuses == [302] * LIMIT + [429]


def test_attempts_over_the_limit_stay_429_until_the_minute_is_up(client: Client, attendee: User, event: Event) -> None:
    client.force_login(attendee)

    statuses = attempts(client, event, LIMIT + 3)

    assert statuses == [302] * LIMIT + [429] * 3


def test_the_429_page_is_friendly(client: Client, attendee: User, event: Event) -> None:
    client.force_login(attendee)
    attempts(client, event, LIMIT)

    response = client.post(reserve_url(event))

    assert response.status_code == 429
    html = response.content.decode()
    assert 'Slow down a little' in html
    assert 'Please wait up to 60 seconds, then try again.' in html
    # Inside the site's layout, with its way back.
    assert reverse('events:event_list') in html
    assert 'Log out' in html
    assert response['Retry-After'] == '60'


def test_a_refused_attempt_reserves_nothing(
    client: Client,
    attendee: User,
    event: Event,
    other_event: Event,
) -> None:
    # The count is per user, not per event: attempts at one event use up the user's attempts at another.
    client.force_login(attendee)
    attempts(client, event, LIMIT)

    response = client.post(reserve_url(other_event))

    assert response.status_code == 429
    assert list(Reservation.objects.values_list('event', flat=True)) == [event.pk]


def test_the_limit_goes_by_the_user(client: Client, make_user: MakeUser, attendee: User, event: Event) -> None:
    client.force_login(attendee)
    assert attempts(client, event, LIMIT + 1)[-1] == 429
    someone_else = Client()
    someone_else.force_login(make_user())

    response = someone_else.post(reserve_url(event))

    assert response.status_code == 302
    assert Reservation.objects.filter(event=event).count() == 2


def test_the_limit_lifts_a_minute_after_the_first_attempt(
    client: Client,
    clock: Callable[[float], None],
    attendee: User,
    event: Event,
) -> None:
    client.force_login(attendee)
    assert attempts(client, event, LIMIT) == [302] * LIMIT

    # Refused attempts later in the window don't move its end, which is a minute after the first attempt.
    clock(PERIOD // 2)
    assert client.post(reserve_url(event)).status_code == 429
    clock(PERIOD - 1)
    assert client.post(reserve_url(event)).status_code == 429
    clock(PERIOD + 1)
    response = client.post(reserve_url(event))

    assert response.status_code == 302


def test_the_counter_is_added_with_a_60_second_expiry(client: Client, attendee: User, event: Event) -> None:
    default = caches['default']
    client.force_login(attendee)

    with mock.patch.object(default, 'add', wraps=default.add) as spy:
        client.post(reserve_url(event))

    spy.assert_called_once_with(f'ratelimit:reserve:{attendee.pk}', 1, 60)


def test_a_counter_that_expires_mid_attempt_starts_a_new_window(client: Client, attendee: User, event: Event) -> None:
    # The window ends just after the add() that found the counter: incr() finds none.
    default = caches['default']
    key = f'ratelimit:reserve:{attendee.pk}'

    def window_ends(*args: Any, **kwargs: Any) -> NoReturn:
        default.delete(key)
        raise ValueError('Key not found')

    client.force_login(attendee)
    client.post(reserve_url(event))

    with mock.patch.object(default, 'incr', side_effect=window_ends):
        response = client.post(reserve_url(event))

    # No error, and the attempt counts in the window it started, which has room for four more, not five.
    assert response.status_code == 302
    assert attempts(client, event, LIMIT - 1) == [302] * (LIMIT - 1)
    assert client.post(reserve_url(event)).status_code == 429


def test_a_counter_that_incr_made_gets_the_expiry_add_would_have_given_it(
    client: Client,
    attendee: User,
    event: Event,
) -> None:
    # Redis' incr() is two commands: it checks that the counter exists, then adds to it. If the window ends in between,
    # the second creates the counter with no expiry, which would refuse the user for good. The 1 it returns is the sign.
    default = caches['default']
    client.force_login(attendee)

    with (
        mock.patch.object(default, 'add', return_value=False),
        mock.patch.object(default, 'incr', return_value=1),
        mock.patch.object(default, 'touch') as touch,
    ):
        response = client.post(reserve_url(event))

    assert response.status_code == 302
    touch.assert_called_once_with(f'ratelimit:reserve:{attendee.pk}', 60)


def test_a_counter_that_add_made_or_that_incr_grew_keeps_its_expiry(
    client: Client,
    attendee: User,
    event: Event,
) -> None:
    default = caches['default']
    client.force_login(attendee)

    with mock.patch.object(default, 'touch', wraps=default.touch) as touch:
        statuses = attempts(client, event, LIMIT + 1)

    assert statuses[-1] == 429
    touch.assert_not_called()


def test_a_user_over_the_limit_is_refused_before_the_event_is_looked_up(
    client: Client,
    make_event: MakeEvent,
    attendee: User,
    event: Event,
) -> None:
    # A missing slug and someone else's draft are a 404 below the limit (see test_reserve.py), but a 429 over it, so
    # the response can't tell a user whether either exists.
    draft = make_event(title='Secret Gig', status=Event.Status.DRAFT)
    client.force_login(attendee)
    # The 6th attempt's page shows the messages the first five queued, so that the two pages below are alike.
    assert attempts(client, event, LIMIT + 1)[-1] == 429

    missing = client.post(reverse('events:event_reserve', args=['no-such-event']))
    hidden = client.post(reserve_url(draft))

    assert missing.status_code == hidden.status_code == 429
    assert without_csrf_token(missing.content) == without_csrf_token(hidden.content)


# What doesn't count


def test_a_visitor_is_sent_to_log_in_however_often_they_try(client: Client, login_url: str, event: Event) -> None:
    # A visitor is never told to slow down: the login check comes first, and there is no user to count.
    responses = [client.post(reserve_url(event)) for _ in range(LIMIT + 3)]

    for response in responses:
        assertRedirects(
            response,
            f'{login_url}?next={reverse("events:event_detail", args=[event.slug])}',
            fetch_redirect_response=False,
        )
    assert not Reservation.objects.exists()


def test_a_get_is_405_even_for_a_user_over_the_limit(client: Client, attendee: User, event: Event) -> None:
    client.force_login(attendee)
    assert attempts(client, event, LIMIT + 1)[-1] == 429

    assert client.get(reserve_url(event)).status_code == 405


# The decorator on its own


def plain_view(name: str) -> Callable[[HttpRequest], HttpResponseBase]:
    """A view function that lets each user in once a minute."""

    @rate_limit(name, limit=1, period=PERIOD)
    def view(request: HttpRequest) -> HttpResponse:
        return HttpResponse('ok')

    return view


def test_the_decorator_leaves_a_visitor_uncounted() -> None:
    # EventReserveView never gets a visitor this far, so only a view without a login check of its own would.
    view = plain_view('plain')
    request = RequestFactory().post('/')
    request.user = AnonymousUser()

    statuses = [view(request).status_code for _ in range(3)]

    assert statuses == [200, 200, 200]
    assert caches['default'].get('ratelimit:plain:None') is None


def test_each_name_has_its_own_count(attendee: User) -> None:
    first, second = plain_view('first'), plain_view('second')
    request = RequestFactory().post('/')
    request.user = attendee

    statuses = [first(request).status_code, first(request).status_code, second(request).status_code]

    assert statuses == [200, 429, 200]


# A Redis that is down


def test_reserving_works_when_redis_is_down(
    caplog: pytest.LogCaptureFixture,
    client: Client,
    attendee: User,
    event: Event,
) -> None:
    # The attempts go uncounted, so there's no limit while it's down: it counts again once it's back.
    default = caches['default']
    client.force_login(attendee)

    with mock.patch.object(default, 'add', side_effect=RedisConnectionError('Redis is down')):
        statuses = attempts(client, event, LIMIT + 2)

    assert statuses == [302] * (LIMIT + 2)
    assert Reservation.objects.filter(event=event, user=attendee).count() == 1
    assert caplog.text.count('Redis is down') == LIMIT + 2
    assert attempts(client, event, LIMIT + 1)[-1] == 429
