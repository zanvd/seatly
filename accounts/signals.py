from typing import Any

from django.apps import apps as global_apps
from django.apps.registry import Apps
from django.db import DEFAULT_DB_ALIAS, router

from .roles import ORGANIZERS_GROUP


def create_organizers_group(*, using: str = DEFAULT_DB_ALIAS, apps: Apps = global_apps, **kwargs: Any) -> None:
    """Recreate the organizers group after a flush, which empties auth_group and only re-sends post_migrate.

    The data migration creates the group; without this, tests with transaction=True would lose it. migrate passes
    the migrated state as apps; flush doesn't, so the default is the app registry, as in Django's create_permissions.
    """
    try:
        Group = apps.get_model('auth', 'Group')
    except LookupError:  # auth is migrated back to zero
        return
    if not router.allow_migrate_model(using, Group):  # this database doesn't hold auth's tables
        return
    Group.objects.using(using).get_or_create(name=ORGANIZERS_GROUP)
