import os
import runpy
from pathlib import Path
from typing import Any, cast
from unittest import mock

import pytest
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string

BASE_DIR = Path(settings.BASE_DIR)


def run_settings(environ: dict[str, str]) -> dict[str, object]:
    # patch.dict() restores whatever reading .env adds, too.
    with mock.patch.dict(os.environ, environ):
        return runpy.run_path(str(BASE_DIR / 'config' / 'settings.py'))


def test_seat_hold_minutes_comes_from_the_environment() -> None:
    # Such as 1 for the definition-of-done check.
    namespace = run_settings({'SEAT_HOLD_MINUTES': '1'})

    assert namespace['SEAT_HOLD_MINUTES'] == 1


def test_env_example_holds_seats_for_10_minutes() -> None:
    assert 'SEAT_HOLD_MINUTES=10' in (BASE_DIR / '.env.example').read_text().splitlines()


def test_redis_url_comes_from_the_environment() -> None:
    namespace = run_settings({'REDIS_URL': 'redis://cache.example.com:6379/0'})

    assert namespace['REDIS_URL'] == 'redis://cache.example.com:6379/0'


def test_env_example_lists_redis_url() -> None:
    assert 'REDIS_URL=redis://redis:6379/0' in (BASE_DIR / '.env.example').read_text().splitlines()


@pytest.mark.parametrize(
    ('redis_url', 'cache_url'),
    [
        ('redis://redis:6379/0', 'redis://redis:6379/0'),
        ('redis://redis:6379', 'redis://redis:6379/0'),
        ('rediss://:p%40ss@cache.example.com:6380/5', 'rediss://:p%40ss@cache.example.com:6380/0'),
    ],
)
def test_default_cache_is_database_0_of_redis_url(redis_url: str, cache_url: str) -> None:
    # Not the testing settings, which cache nothing.
    namespace = run_settings({'REDIS_URL': redis_url})

    assert namespace['CACHES'] == {
        'default': {
            'BACKEND': 'config.cache.TolerantRedisCache',
            'LOCATION': cache_url,
            'OPTIONS': {'socket_connect_timeout': 1, 'socket_timeout': 1},
        },
    }


def test_default_cache_connects_to_database_0_with_1_second_timeouts() -> None:
    # The backend as Django builds it from the setting, so that a LOCATION or OPTIONS it reads differently than the
    # test above expects fails here. Building the connection pool doesn't connect, so this needs no Redis.
    caches = cast(dict[str, dict[str, Any]], run_settings({'REDIS_URL': 'redis://redis:6379/3'})['CACHES'])
    config = caches['default']
    backend = import_string(config['BACKEND'])(config['LOCATION'], config)

    for write in (True, False):
        kwargs = backend._cache._get_connection_pool(write).connection_kwargs
        assert (kwargs['host'], kwargs['db']) == ('redis', 0)
        assert (kwargs['socket_connect_timeout'], kwargs['socket_timeout']) == (1, 1)


@pytest.mark.parametrize(
    ('redis_url', 'celery_url'),
    [
        ('redis://redis:6379/0', 'redis://redis:6379/1'),
        ('redis://redis:6379', 'redis://redis:6379/1'),
        ('rediss://:p%40ss@cache.example.com:6380/5', 'rediss://:p%40ss@cache.example.com:6380/1'),
    ],
)
def test_celery_uses_database_1_of_redis_url(redis_url: str, celery_url: str) -> None:
    namespace = run_settings({'REDIS_URL': redis_url})

    assert namespace['CELERY_BROKER_URL'] == celery_url
    assert namespace['CELERY_RESULT_BACKEND'] == celery_url


@pytest.mark.parametrize(
    'redis_url',
    [
        'unix:///run/redis.sock',
        'redis+socket:///run/redis.sock',
        'redis://',
        'redis:///0',
        # The compose host name in place of the scheme.
        'redis:6379',
    ],
)
def test_redis_url_must_be_a_tcp_url_with_a_host(redis_url: str) -> None:
    # Rather than a Celery URL that names no database 1.
    with pytest.raises(ImproperlyConfigured, match='REDIS_URL must be a redis:// or rediss:// URL with a host'):
        run_settings({'REDIS_URL': redis_url})


def test_site_url_comes_from_the_environment() -> None:
    namespace = run_settings({'SITE_URL': 'https://seatly.example.com'})

    assert namespace['SITE_URL'] == 'https://seatly.example.com'


def test_site_url_is_required() -> None:
    with mock.patch.dict(os.environ):
        os.environ.pop('SITE_URL', None)
        # Not the .env file's, which would put it back.
        with mock.patch('environ.Env.read_env'), pytest.raises(ImproperlyConfigured, match='SITE_URL'):
            runpy.run_path(str(BASE_DIR / 'config' / 'settings.py'))


@pytest.mark.parametrize(
    'site_url',
    [
        'seatly.example.com',
        'localhost:8000',
        'ftp://seatly.example.com',
        'https://',
        ' https://seatly.example.com',
        'https://seatly.example.com ',
        'https://seatly.example.com?ref=email',
        'https://seatly.example.com#top',
        'https://user:secret@seatly.example.com',
        'https://seatly.example.com:port',
        'http://[abc',
    ],
)
def test_site_url_must_be_an_http_url_with_a_host_and_nothing_a_link_cannot_carry(site_url: str) -> None:
    # Rather than a link in an email that nobody can click, or that leaks a password.
    with pytest.raises(ImproperlyConfigured, match='SITE_URL must be an http:// or https:// URL with a host'):
        run_settings({'SITE_URL': site_url})


@pytest.mark.parametrize(
    'site_url',
    [
        'http://localhost:8000',
        'https://seatly.example.com',
        'https://seatly.example.com/',
        'https://example.com/seatly',
    ],
)
def test_site_url_accepts_an_http_url_with_a_host_and_perhaps_a_path(site_url: str) -> None:
    assert run_settings({'SITE_URL': site_url})['SITE_URL'] == site_url


def test_env_example_sets_the_site_url_to_the_local_server() -> None:
    assert 'SITE_URL=http://localhost:8000' in (BASE_DIR / '.env.example').read_text().splitlines()


def test_the_api_is_throttled_in_the_redis_cache() -> None:
    namespace = run_settings({})
    caches = cast(dict[str, dict[str, Any]], namespace['CACHES'])
    rest_framework = cast(dict[str, Any], namespace['REST_FRAMEWORK'])

    assert caches['default']['BACKEND'] == 'config.cache.TolerantRedisCache'
    assert rest_framework['DEFAULT_THROTTLE_CLASSES'] == [
        'rest_framework.throttling.AnonRateThrottle',
        'rest_framework.throttling.UserRateThrottle',
    ]
    assert rest_framework['DEFAULT_THROTTLE_RATES'] == {'anon': '60/minute', 'user': '120/minute'}


def test_the_api_trusts_no_proxy_unless_told_to() -> None:
    assert cast(dict[str, Any], run_settings({})['REST_FRAMEWORK'])['NUM_PROXIES'] == 0
    assert cast(dict[str, Any], run_settings({'API_NUM_PROXIES': '2'})['REST_FRAMEWORK'])['NUM_PROXIES'] == 2


def test_env_example_lists_api_num_proxies() -> None:
    assert 'API_NUM_PROXIES=0' in (BASE_DIR / '.env.example').read_text().splitlines()
