import logging
from typing import Any

from django.core.cache.backends.base import DEFAULT_TIMEOUT
from django.core.cache.backends.redis import RedisCache
from redis.exceptions import RedisError

# Not under the django logger: with DEBUG off and no LOGGING setting, Django's own loggers drop errors, while Python
# still prints this one's to stderr.
logger = logging.getLogger(__name__)


class TolerantRedisCache(RedisCache):
    """RedisCache that treats a Redis it can't use as a cache with nothing in it, so the pages that cache still render.

    Django's backend raises, so a Redis that is down or restarting would turn each request that reads the cache into a
    500 page, though the page only needs Postgres. Here a failed read is a miss, a failed write is dropped and a failed
    delete finds nothing, each logged in one line with the error. An entry that a failed delete left behind expires on
    its own. No traceback: it would only show this file, and during an outage a page view logs a read and a write.

    A Redis that doesn't answer, rather than refusing the connection, costs each read and write its socket timeout
    (OPTIONS in settings.py), so up to that twice per page view.

    Only get() and set(), what the pages that cache use, and delete(). Anything else that uses the cache, such as a
    counter for rate limits, must decide for itself what a Redis outage means, so it gets no answer made up here.
    """

    def get(self, key: str, default: Any | None = None, version: int | None = None) -> Any:
        try:
            return super().get(key, default, version)
        except RedisError as error:
            logger.error('Could not read %s from the cache: %s: %s', key, type(error).__name__, error)
            return default

    def set(self, key: str, value: Any, timeout: float | None = DEFAULT_TIMEOUT, version: int | None = None) -> None:
        try:
            super().set(key, value, timeout, version)
        except RedisError as error:
            logger.error('Could not write %s to the cache: %s: %s', key, type(error).__name__, error)

    def delete(self, key: str, version: int | None = None) -> bool:
        try:
            return super().delete(key, version)
        except RedisError as error:
            logger.error('Could not delete %s from the cache: %s: %s', key, type(error).__name__, error)
            return False
