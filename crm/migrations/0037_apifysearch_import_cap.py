"""
Adds the optional `import_cap` ceiling to ApifySearch so the user can
limit how many leads actually get imported per run, regardless of how
many Apify returns.
"""
from django.db import migrations, models


def _add_column(apps, schema_editor):
    conn = schema_editor.connection
    if conn.vendor == 'postgresql':
        schema_editor.execute(
            "ALTER TABLE crm_apifysearch ADD COLUMN IF NOT EXISTS import_cap integer NULL"
        )
    else:
        with conn.cursor() as cursor:
            cols = {row[1] for row in cursor.execute("PRAGMA table_info(crm_apifysearch)")}
            if 'import_cap' not in cols:
                cursor.execute(
                    "ALTER TABLE crm_apifysearch ADD COLUMN import_cap integer NULL"
                )


def _noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0036_lead_counts'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(_add_column, _noop),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='apifysearch',
                    name='import_cap',
                    field=models.PositiveIntegerField(null=True, blank=True),
                ),
            ],
        ),
    ]
