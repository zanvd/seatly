from typing import Final

from django.contrib.auth.models import AnonymousUser

from .models import User

ORGANIZERS_GROUP: Final = 'organizers'


def is_organizer(user: User | AnonymousUser) -> bool:
    """Whether the user is an active member of the organizers group.

    Staff and superusers aren't organizers unless they're in it. Inactive members aren't, as with has_perm().

    Membership is kept on the user object, as Django keeps permissions, so a request asks the database once however
    many checks it runs. A change to the user's groups shows from their next request, or once the user is fetched again.
    """
    if isinstance(user, AnonymousUser) or not user.is_active:
        return False
    if user._is_organizer is None:
        user._is_organizer = user.groups.filter(name=ORGANIZERS_GROUP).exists()
    return user._is_organizer
