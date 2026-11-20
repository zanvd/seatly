from collections.abc import Iterator
from unittest import mock

import pytest
from django.core.cache.backends.redis import RedisCache
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from config.cache import TolerantRedisCache


@pytest.fixture
def tolerant() -> TolerantRedisCache:
    # Connects only when it's used, and these tests replace what uses it.
    return TolerantRedisCache('redis://redis:6379/0', {})


@pytest.fixture(params=[RedisConnectionError, RedisTimeoutError], ids=['refused', 'timed_out'])
def redis_down(request: pytest.FixtureRequest) -> Iterator[Exception]:
    """Make each of the parent's reads, writes and deletes fail as they do when Redis can't be reached."""
    error = request.param('Redis is down')
    with (
        mock.patch.object(RedisCache, 'get', side_effect=error),
        mock.patch.object(RedisCache, 'set', side_effect=error),
        mock.patch.object(RedisCache, 'delete', side_effect=error),
    ):
        yield error


def test_it_is_a_redis_cache() -> None:
    assert issubclass(TolerantRedisCache, RedisCache)


def test_it_passes_calls_to_redis_when_it_is_up(tolerant: TolerantRedisCache) -> None:
    with (
        mock.patch.object(RedisCache, 'get', return_value='cached') as get,
        mock.patch.object(RedisCache, 'set') as set_,
        mock.patch.object(RedisCache, 'delete', return_value=True) as delete,
    ):
        assert tolerant.get('k', 'default', 2) == 'cached'
        tolerant.set('k', 'value', 60, 2)
        assert tolerant.delete('k', 2) is True

    get.assert_called_once_with('k', 'default', 2)
    set_.assert_called_once_with('k', 'value', 60, 2)
    delete.assert_called_once_with('k', 2)


@pytest.mark.usefixtures('redis_down')
def test_a_read_is_a_miss_when_redis_is_down(tolerant: TolerantRedisCache, caplog: pytest.LogCaptureFixture) -> None:
    assert tolerant.get('k') is None
    assert tolerant.get('k', 'default') == 'default'
    assert 'Could not read k from the cache: ' in caplog.text
    assert 'Redis is down' in caplog.text
    # A line each, no traceback: during an outage this is logged on every page view.
    assert [record.exc_info for record in caplog.records] == [None, None]


@pytest.mark.usefixtures('redis_down')
def test_a_write_is_dropped_when_redis_is_down(tolerant: TolerantRedisCache, caplog: pytest.LogCaptureFixture) -> None:
    tolerant.set('k', 'value', 60)

    assert 'Could not write k to the cache: ' in caplog.text


@pytest.mark.usefixtures('redis_down')
def test_a_delete_finds_nothing_when_redis_is_down(
    tolerant: TolerantRedisCache,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert tolerant.delete('k') is False
    assert 'Could not delete k from the cache: ' in caplog.text


def test_an_error_that_is_not_a_redis_error_still_raises(tolerant: TolerantRedisCache) -> None:
    # A bug, such as a value that can't be pickled, shouldn't pass for an outage.
    with mock.patch.object(RedisCache, 'set', side_effect=TypeError("can't pickle")), pytest.raises(TypeError):
        tolerant.set('k', 'value')
