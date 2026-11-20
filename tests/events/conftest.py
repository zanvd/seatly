from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from django.core.cache import cache
from django.utils import timezone
from pytest_django import Settings

from events.models import Event, Reservation, WaitlistEntry
from tests.factories import MakeEvent, MakeReservation, MakeUser, MakeWaitlistEntry


@pytest.fixture
def memory_cache(settings: Settings) -> Iterator[None]:
    """Cache in memory, emptied before and after the test, where the testing settings' cache keeps nothing.

    For a test of what the cache holds. Cached details outlive a change that bypasses save() without setting
    updated_at, which their key includes.
    """
    settings.CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def frozen_now(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """Stop the clock: from here on, timezone.now() returns this."""
    now = timezone.now()
    monkeypatch.setattr(timezone, 'now', lambda: now)
    return now


@pytest.fixture
def make_event(make_user: MakeUser) -> MakeEvent:
    """Create a valid event; keyword arguments override the defaults."""
    organizer = make_user()

    def make(**fields: Any) -> Event:
        starts_at = fields.pop('starts_at', timezone.now() + timedelta(days=1))
        defaults: dict[str, Any] = {
            'organizer': organizer,
            'title': 'Event Title',
            'venue': 'Event venue',
            'capacity': 100,
            'ends_at': starts_at + timedelta(hours=2),
        }
        return Event.objects.create(starts_at=starts_at, **(defaults | fields))

    return make


@pytest.fixture
def make_reservation(make_user: MakeUser, make_event: MakeEvent) -> MakeReservation:
    """Create a valid reservation, for a new user and event unless given; keyword arguments override the defaults.

    Pass save=False to get an unsaved reservation, e.g. to test full_clean().
    """

    def make(*, save: bool = True, **fields: Any) -> Reservation:
        status = fields.get('status', Reservation.Status.HELD)
        defaults: dict[str, Any] = {
            'expires_at': timezone.now() + timedelta(minutes=15) if status == Reservation.Status.HELD else None,
            'confirmed_at': timezone.now() if status == Reservation.Status.CONFIRMED else None,
        }
        if 'event' not in fields:
            defaults['event'] = make_event()
        if 'user' not in fields:
            defaults['user'] = make_user()
        r = Reservation(**(defaults | fields))
        if save:
            r.save()
        return r

    return make


@pytest.fixture
def make_waitlist_entry(make_user: MakeUser, make_event: MakeEvent) -> MakeWaitlistEntry:
    """Create a valid waitlist entry, for a new user and event unless given; keyword arguments override the defaults."""

    def make(**fields: Any) -> WaitlistEntry:
        defaults: dict[str, Any] = {}
        if 'event' not in fields:
            defaults['event'] = make_event()
        if 'user' not in fields:
            defaults['user'] = make_user()
        return WaitlistEntry.objects.create(**(defaults | fields))

    return make
