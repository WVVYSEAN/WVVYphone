from django.db import migrations, models


_COLUMNS = [
    # (table, column, DDL type)
    ('crm_heatsettings', 'prospeo_api_key', "varchar(500) NOT NULL DEFAULT ''"),
    ('crm_contact',      'prospeo_id',      "varchar(64) NOT NULL DEFAULT ''"),
]


def _add_columns(apps, schema_editor):
    if schema_editor.connection.vendor == 'postgresql':
        for table, col, ddl in _COLUMNS:
            schema_editor.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {ddl}")
    else:
        with schema_editor.connection.cursor() as cursor:
            for table, col, ddl in _COLUMNS:
                cursor.execute(f"PRAGMA table_info({table})")
                cols = {row[1] for row in cursor.fetchall()}
                if col not in cols:
                    cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    # Both Postgres and SQLite support IF NOT EXISTS on CREATE INDEX
    schema_editor.execute(
        "CREATE INDEX IF NOT EXISTS crm_contact_prospeo_id_idx ON crm_contact (prospeo_id)"
    )


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0057_contactlist_created_by_listcampaignenrollment'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(_add_columns, migrations.RunPython.noop),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='heatsettings',
                    name='prospeo_api_key',
                    field=models.CharField(blank=True, max_length=500),
                ),
                migrations.AddField(
                    model_name='contact',
                    name='prospeo_id',
                    field=models.CharField(blank=True, db_index=True, default='', help_text='Prospeo person id — lets re-imports skip people before spending enrichment credits', max_length=64),
                ),
            ],
        ),
    ]
