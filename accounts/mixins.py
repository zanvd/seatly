from typing import Any

from django.contrib.auth.mixins import UserPassesTestMixin
from django.http import HttpRequest
from django.views import View

from .roles import is_organizer


class OrganizerRequiredMixin(UserPassesTestMixin):
    """Let only organizers through: anonymous users are sent to login, everyone else gets 403.

    List it before the view class: after it, View.dispatch() runs first and nothing is checked, so defining such a
    class raises TypeError. A subclass that overrides test_func() must call super(). Code in an overridden
    dispatch() runs before the check.
    """

    request: HttpRequest

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        mro = cls.__mro__
        if View in mro and mro.index(View) < mro.index(UserPassesTestMixin):
            raise TypeError(
                f'{cls.__qualname__}: list the access mixin before the view class, '
                'or View.dispatch() runs first and nothing is checked.'
            )

    def test_func(self) -> bool:
        return is_organizer(self.request.user)
