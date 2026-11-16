from typing import Any, ClassVar

from django.contrib.auth.models import AbstractUser
from django.contrib.auth.models import UserManager as DjangoUserManager
from django.db import models
from django.utils.translation import gettext_lazy as _

EMAIL_TAKEN_MESSAGE = 'A user with that email already exists.'


def lowercase(value: str) -> str:
    # str.lower() turns 'İ' (U+0130), the only character it lengthens, into 'i' plus a combining dot. That can push a
    # value past the max_length clean_fields() already checked, and the dot fails the username validator.
    return value.replace('İ', 'i').lower()


class UserManager(DjangoUserManager['User']):
    @classmethod
    def normalize_email(cls, email: str | None) -> str:
        return lowercase(super().normalize_email(email))

    # Look usernames up the way User stores them, so logging in ignores case.
    def get_by_natural_key(self, username: str | None) -> User:
        return super().get_by_natural_key(self.model.normalize_username(username))

    async def aget_by_natural_key(self, username: str | None) -> User:
        return await super().aget_by_natural_key(self.model.normalize_username(username))


class User(AbstractUser):
    email = models.EmailField(_('email address'), unique=True, error_messages={'unique': EMAIL_TAKEN_MESSAGE})

    objects: ClassVar[UserManager] = UserManager()

    # Where accounts.roles.is_organizer() keeps its answer; not a field.
    _is_organizer: bool | None = None

    # Usernames and emails are stored lowercased, so plain unique checks ignore case.
    @classmethod
    def normalize_username(cls, username: Any) -> Any:
        normalized = super().normalize_username(username)
        return lowercase(normalized) if isinstance(normalized, str) else normalized
