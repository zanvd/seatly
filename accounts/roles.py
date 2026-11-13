from typing import Final

from django.contrib.auth.models import AnonymousUser

from .models import User

ORGANIZERS_GROUP: Final = 'organizers'


def is_organizer(user: User | AnonymousUser) -> bool:
    """Whether the user is an active member of the organizers group.

    Staff and superusers aren't organizers unless they're in it. Inactive members aren't, as with has_perm().
    """
    return user.is_authenticated and user.is_active and user.groups.filter(name=ORGANIZERS_GROUP).exists()
