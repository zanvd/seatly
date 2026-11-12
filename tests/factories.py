from collections.abc import Callable
from typing import Protocol

from accounts.models import User
from events.models import Event, Reservation, WaitlistEntry

type MakeEvent = Callable[..., Event]
type MakeReservation = Callable[..., Reservation]
type MakeWaitlistEntry = Callable[..., WaitlistEntry]


class MakeUser(Protocol):
    def __call__(
        self,
        *,
        username: str | None = None,
        email: str | None = None,
        password: str | None = None,
    ) -> User: ...
