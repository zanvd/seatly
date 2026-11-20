import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connection

from accounts.models import User
from events.models import Event, Reservation
from events.services import EventFull, reserve
from tests.factories import MakeEvent, MakeUser

CAPACITY = 5
THREADS = 20


# Each thread opens its own connection and commits for real, which the transaction a plain django_db test runs in would
# hide from the others.
@pytest.mark.django_db(transaction=True)
def test_concurrent_reservations_never_overbook(make_user: MakeUser, make_event: MakeEvent) -> None:
    event = make_event(capacity=CAPACITY, status=Event.Status.PUBLISHED)
    users = [make_user() for _ in range(THREADS)]
    # Released together, so the calls race for the seats rather than queueing up as the threads start. The timeout
    # fails the test, rather than hanging it, if a thread never gets there.
    barrier = threading.Barrier(THREADS, timeout=30)

    def attempt(user: User) -> Reservation | EventFull:
        try:
            barrier.wait()
            return reserve(user, event)
        except EventFull as exc:
            return exc
        finally:
            # The thread's own connection, which Django would otherwise leave open, and the test database's teardown
            # would then fail to drop.
            connection.close()

    with ThreadPoolExecutor(max_workers=THREADS) as pool:
        # result() raises whatever else a call raised.
        outcomes = [future.result() for future in [pool.submit(attempt, user) for user in users]]

    reserved = [outcome for outcome in outcomes if isinstance(outcome, Reservation)]
    full = [outcome for outcome in outcomes if isinstance(outcome, EventFull)]
    assert len(reserved) == CAPACITY
    assert len(full) == THREADS - CAPACITY
    active = Reservation.objects.active().filter(event=event)
    assert active.count() == CAPACITY
    assert set(active.values_list('pk', flat=True)) == {reservation.pk for reservation in reserved}
