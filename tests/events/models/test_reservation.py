from datetime import timedelta
from itertools import product

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db.models.deletion import RestrictedError
from django.utils import timezone

from events.models import Reservation
from tests.factories import MakeEvent, MakeReservation, MakeUser
from tests.helpers import violated_constraint

Status = Reservation.Status
ACTIVE = [Status.HELD, Status.CONFIRMED]
INACTIVE = [Status.CANCELLED, Status.EXPIRED]


@pytest.mark.parametrize(('first', 'second'), list(product(ACTIVE, repeat=2)))
def test_user_cannot_hold_two_active_reservations_for_one_event(
    make_reservation: MakeReservation,
    make_user: MakeUser,
    make_event: MakeEvent,
    first: str,
    second: str,
) -> None:
    user, event = make_user(), make_event()
    make_reservation(user=user, event=event, status=first)
    with pytest.raises(IntegrityError) as exc_info:
        make_reservation(user=user, event=event, status=second)
    assert violated_constraint(exc_info) == 'reservation_active_unique'


@pytest.mark.parametrize('inactive', INACTIVE)
def test_inactive_reservations_do_not_block_a_new_one(
    make_reservation: MakeReservation,
    make_user: MakeUser,
    make_event: MakeEvent,
    inactive: str,
) -> None:
    user, event = make_user(), make_event()
    # Two of them, so inactive rows don't collide with each other either (reserve, cancel, reserve, cancel, ...)
    make_reservation(user=user, event=event, status=inactive)
    make_reservation(user=user, event=event, status=inactive)
    make_reservation(user=user, event=event)
    assert Reservation.objects.filter(user=user, event=event).count() == 3


def test_other_users_and_events_are_not_blocked(
    make_reservation: MakeReservation,
    make_user: MakeUser,
    make_event: MakeEvent,
) -> None:
    user, event = make_user(), make_event()
    make_reservation(user=user, event=event)
    make_reservation(user=make_user(), event=event)
    make_reservation(user=user, event=make_event())
    assert Reservation.objects.active().count() == 3


def test_full_clean_rejects_second_active_reservation(
    make_reservation: MakeReservation,
    make_user: MakeUser,
    make_event: MakeEvent,
) -> None:
    user, event = make_user(), make_event()
    make_reservation(user=user, event=event)
    duplicate = make_reservation(user=user, event=event, save=False)
    with pytest.raises(ValidationError) as exc_info:
        duplicate.full_clean()
    assert exc_info.value.messages == ['This user already has an active reservation for this event.']


@pytest.mark.parametrize(
    ('status', 'missing', 'constraint'),
    [
        (Status.HELD, 'expires_at', 'reservation_held_has_expiry'),
        (Status.CONFIRMED, 'confirmed_at', 'reservation_confirmed_has_confirmed_at'),
    ],
    ids=['held', 'confirmed'],
)
def test_status_requires_its_timestamp(
    make_reservation: MakeReservation,
    status: str,
    missing: str,
    constraint: str,
) -> None:
    with pytest.raises(IntegrityError) as exc_info:
        make_reservation(status=status, **{missing: None})
    assert violated_constraint(exc_info) == constraint


@pytest.mark.parametrize('status', [Status.CONFIRMED, *INACTIVE])
def test_only_held_reservation_requires_expires_at(make_reservation: MakeReservation, status: str) -> None:
    make_reservation(status=status, expires_at=None)


@pytest.mark.parametrize('status', [Status.HELD, *INACTIVE])
def test_only_confirmed_reservation_requires_confirmed_at(make_reservation: MakeReservation, status: str) -> None:
    make_reservation(status=status, confirmed_at=None)


def test_active_returns_held_and_confirmed_reservations(make_reservation: MakeReservation) -> None:
    active = {make_reservation(status=s) for s in ACTIVE}
    for s in INACTIVE:
        make_reservation(status=s)
    assert set(Reservation.objects.active()) == active


@pytest.mark.parametrize('relation', ['event', 'user'])
def test_reserved_event_or_user_cannot_be_deleted(make_reservation: MakeReservation, relation: str) -> None:
    r = make_reservation()
    with pytest.raises(RestrictedError):
        getattr(r, relation).delete()


# is_hold_expired()

EXPIRES_IN = [timedelta(minutes=-1), timedelta(0), timedelta(minutes=1)]
EXPIRES_IN_IDS = ['past', 'now', 'future']


@pytest.mark.parametrize(
    ('expires_in', 'expired'), list(zip(EXPIRES_IN, [True, True, False], strict=True)), ids=EXPIRES_IN_IDS
)
def test_hold_is_expired_at_and_after_its_expires_at(expires_in: timedelta, expired: bool) -> None:
    now = timezone.now()
    hold = Reservation(status=Status.HELD, expires_at=now + expires_in)
    assert hold.is_hold_expired(now) is expired


@pytest.mark.parametrize('expires_in', [*EXPIRES_IN, None], ids=[*EXPIRES_IN_IDS, 'none'])
@pytest.mark.parametrize('status', [Status.CONFIRMED, *INACTIVE])
def test_only_a_hold_is_hold_expired(status: str, expires_in: timedelta | None) -> None:
    # Whatever its expires_at: confirm() keeps the hold's, so a confirmed reservation's soon lies in the past.
    now = timezone.now()
    reservation = Reservation(status=status, expires_at=None if expires_in is None else now + expires_in)
    assert not reservation.is_hold_expired(now)
