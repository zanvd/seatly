"""Rate limits for views, counted in the cache, one counter per user.

A counter holds the attempts since its window began. The first attempt creates it with cache.add(), which sets its
expiry, and every later attempt adds to it with cache.incr(), which keeps that expiry (see count_attempt() for the one
case where it doesn't). So a window runs for `period` seconds from the first attempt in it, and the counter then
expires on its own: there is nothing to reset or clean up.

It's a fixed window, so someone can make `limit` attempts just before it ends and `limit` more just after: up to twice
the limit in a short while, but no more than the limit in one window, bar the single attempt count_attempt() may miss
when a window ends mid-attempt, and the attempts rate_limit() lets through while Redis is down. That's enough to stop
a script that hammers a button, which is what the limit is for.
"""

import logging
from collections.abc import Callable
from functools import wraps
from typing import Concatenate

from django.core.cache import cache
from django.http import HttpRequest, HttpResponse, HttpResponseBase
from django.shortcuts import render
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

# A view function, such as the post() of a class-based view once method_decorator() has bound it.
type View[**P] = Callable[Concatenate[HttpRequest, P], HttpResponseBase]


def count_attempt(key: str, period: int) -> int:
    """Add an attempt to the key's counter, starting a window of `period` seconds if it has none; return the count."""
    # add() creates the counter, with this attempt in it, only if there is none, so no attempt moves the end of the
    # window it's in. The DummyCache of the testing settings always says it did, so no test counts unless it asks for
    # a cache.
    if cache.add(key, 1, period):
        return 1
    try:
        attempts = cache.incr(key)
    except ValueError:
        # The window ended since the add(), so this attempt starts the next one. If another request has started it
        # already, this attempt goes uncounted: one attempt too many, once, is not worth a lock.
        cache.add(key, 1, period)
        return 1
    if attempts == 1:
        # A counter starts at 1 and only grows, so a 1 from incr() means incr() made the counter: the window ended after
        # Redis checked that the key exists and before it added to it (Django's incr() is those two commands), or the
        # key was flushed or evicted then, and INCR created it with no expiry. Left like that, the counter would never
        # end, and add() would never start another window: the user would be refused for good. So give it the expiry
        # add() would have.
        cache.touch(key, period)
    return attempts


def too_many_attempts(request: HttpRequest, period: int) -> HttpResponse:
    """The friendly page for an attempt over the limit: 429 Too Many Requests."""
    response = render(request, 'events/rate_limited.html', {'period': period}, status=429)
    # Retrying after the whole period always works, though the window may end sooner: the cache can't say how soon.
    response['Retry-After'] = str(period)
    return response


def rate_limit[**P](name: str, *, limit: int, period: int) -> Callable[[View[P]], View[P]]:
    """Let each user make `limit` requests to the view in each window of `period` seconds, and answer the rest with a
    429 page. A window starts with the user's first request after the last one ended (see the module's docstring).

    Every request counts, whether the view then accepts or refuses it, since the point is to bound how often a user
    can try. The count is checked before the view runs, so a refusal says nothing about what the view would have done.
    `name` tells the limits of different views apart, so two views with the same name share one count per user.

    The limit goes by the logged-in user, so a visitor isn't limited: put it where the login check has already run,
    such as on the post() of a view with LoginRequiredMixin, which sends a visitor to log in before it gets here.

    TolerantRedisCache leaves what a Redis outage means for a counter to the code that counts, so it's decided here:
    the request goes through, uncounted, and the error is logged. A Redis that is down shouldn't take bookings down
    with it, as it doesn't take the pages that only cache.
    """

    def decorator(view: View[P]) -> View[P]:
        @wraps(view)
        def wrapper(request: HttpRequest, /, *args: P.args, **kwargs: P.kwargs) -> HttpResponseBase:
            user = request.user
            if not user.is_authenticated:
                return view(request, *args, **kwargs)
            try:
                attempts = count_attempt(f'ratelimit:{name}:{user.pk}', period)
            except RedisError as error:
                logger.error('Could not count a %s attempt: %s: %s', name, type(error).__name__, error)
                return view(request, *args, **kwargs)
            if attempts > limit:
                return too_many_attempts(request, period)
            return view(request, *args, **kwargs)

        return wrapper

    return decorator
