from django.apps import AppConfig
from django.db.models.signals import post_migrate


class AccountsConfig(AppConfig):
    name = 'accounts'

    def ready(self) -> None:
        # Imported here: it imports the models, which aren't loaded yet when this module is.
        from .signals import create_organizers_group

        post_migrate.connect(create_organizers_group, sender=self)
