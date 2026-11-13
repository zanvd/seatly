from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps

# A copy of accounts.roles.ORGANIZERS_GROUP: a migration must not change when app code does.
ORGANIZERS_GROUP = 'organizers'


def create_organizers_group(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Group = apps.get_model('auth', 'Group')
    Group.objects.using(schema_editor.connection.alias).get_or_create(name=ORGANIZERS_GROUP)


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0002_lowercase_username_and_email'),
        ('auth', '0012_alter_user_first_name_max_length'),
    ]

    operations = [
        # Unapplying keeps the group: deleting it would also drop every user's membership.
        migrations.RunPython(create_organizers_group, migrations.RunPython.noop),
    ]
