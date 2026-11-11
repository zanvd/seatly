from typing import Protocol

from accounts.models import User


class MakeUser(Protocol):
    def __call__(
        self,
        *,
        username: str | None = None,
        email: str | None = None,
        password: str | None = None,
    ) -> User: ...
