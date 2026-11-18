import os
import runpy
from pathlib import Path
from unittest import mock

import pytest
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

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
