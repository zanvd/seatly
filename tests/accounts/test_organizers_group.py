from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from pytest_django import Settings

from accounts.roles import ORGANIZERS_GROUP
from accounts.signals import create_organizers_group


class NoAuthRouter:
    def allow_migrate(self, db: str, app_label: str, **hints: Any) -> bool:
        return app_label != 'auth'


def organizers_group_exists() -> bool:
    return Group.objects.filter(name=ORGANIZERS_GROUP).exists()


@pytest.mark.django_db(transaction=True)
def test_migration_creates_organizers_group() -> None:
    # Runs the migration on its own: unlike the migrate command, MigrationExecutor doesn't send post_migrate, so
    # create_organizers_group() can't create the group instead.
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate([('accounts', '0001_initial')])
        Group.objects.filter(name=ORGANIZERS_GROUP).delete()  # unapplying the migration keeps the group
        executor.loader.build_graph()

        executor.migrate([('accounts', '0003_organizers_group')])

        assert organizers_group_exists()
    finally:
        executor.loader.build_graph()
        executor.migrate(leaves)


@pytest.mark.django_db(transaction=True)
def test_organizers_group_survives_flush() -> None:
    # As after every test with transaction=True.
    call_command('flush', interactive=False, verbosity=0)

    assert organizers_group_exists()


@pytest.mark.django_db
def test_organizers_group_is_not_created_where_routers_keep_auth_out(settings: Settings) -> None:
    Group.objects.filter(name=ORGANIZERS_GROUP).delete()
    settings.DATABASE_ROUTERS = [f'{__name__}.{NoAuthRouter.__qualname__}']

    create_organizers_group()

    assert not organizers_group_exists()
