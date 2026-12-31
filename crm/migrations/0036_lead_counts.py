"""
Adds leads_filtered to TaskJob and leads_total / leads_filtered to ApifyRun
so the Advanced Search saved-searches table can show Found / Filtered /
Imported as three distinct columns.

Uses SeparateDatabaseAndState + vendor-aware DDL for safety in case any of
these columns already exist on a prod Postgres instance from a partial
deploy. The state-only AddField operations keep Django's migration model
in sync with the actual schema.
"""
from django.db import migrations, models


def _add_columns(apps, schema_editor):
    conn = schema_editor.connection
    if conn.vendor == 'postgresql':
        schema_editor.execute(
            "ALTER TABLE crm_taskjob ADD COLUMN IF NOT EXISTS leads_filtered integer NOT NULL DEFAULT 0"
        )
        schema_editor.execute(
            "ALTER TABLE crm_apifyrun ADD COLUMN IF NOT EXISTS leads_total integer NOT NULL DEFAULT 0"
        )
        schema_editor.execute(
            "ALTER TABLE crm_apifyrun ADD COLUMN IF NOT EXISTS leads_filtered integer NOT NULL DEFAULT 0"
        )
    else:
        with conn.cursor() as cursor:
            tj_cols = {row[1] for row in cursor.execute("PRAGMA table_info(crm_taskjob)")}
            if 'leads_filtered' not in tj_cols:
                cursor.execute(
                    "ALTER TABLE crm_taskjob ADD COLUMN leads_filtered integer NOT NULL DEFAULT 0"
                )
            ar_cols = {row[1] for row in cursor.execute("PRAGMA table_info(crm_apifyrun)")}
            if 'leads_total' not in ar_cols:
                cursor.execute(
                    "ALTER TABLE crm_apifyrun ADD COLUMN leads_total integer NOT NULL DEFAULT 0"
                )
            if 'leads_filtered' not in ar_cols:
                cursor.execute(
                    "ALTER TABLE crm_apifyrun ADD COLUMN leads_filtered integer NOT NULL DEFAULT 0"
                )


def _noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0035_mailtrap_fields'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(_add_columns, _noop),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='taskjob',
                    name='leads_filtered',
                    field=models.IntegerField(default=0),
                ),
                migrations.AddField(
                    model_name='apifyrun',
                    name='leads_total',
                    field=models.IntegerField(default=0),
                ),
                migrations.AddField(
                    model_name='apifyrun',
                    name='leads_filtered',
                    field=models.IntegerField(default=0),
                ),
            ],
        ),
    ]
