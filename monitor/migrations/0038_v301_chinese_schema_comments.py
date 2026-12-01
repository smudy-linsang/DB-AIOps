"""Install Chinese table and column descriptions in the metadata database."""

from django.db import migrations


def annotate_platform(_apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    from monitor.schema_catalog import apply_comments, load_catalog

    with schema_editor.connection.cursor() as cursor:
        # Do not indefinitely wait for an object lock on a live database.
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        apply_comments(cursor, load_catalog()['platform'])


class Migration(migrations.Migration):
    dependencies = [
        ('monitor', '0037_ha_monitorlog_indexes'),
        ('admin', '0003_logentry_add_action_flag_choices'),
        ('auth', '0012_alter_user_first_name_max_length'),
        ('sessions', '0001_initial'),
    ]
    operations = [migrations.RunPython(annotate_platform, migrations.RunPython.noop)]
