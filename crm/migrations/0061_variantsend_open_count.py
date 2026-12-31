from django.db import migrations, models


_COLUMNS = [
    # (table, column, DDL type)
    ('crm_variantsend', 'open_count',     'integer NOT NULL DEFAULT 0'),
    ('crm_variantsend', 'last_opened_at', 'timestamp with time zone NULL'),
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
                    sqlite_ddl = ddl.replace('timestamp with time zone', 'datetime')
                    cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {sqlite_ddl}")


def _backfill(apps, schema_editor):
    # Sends opened before the counter existed were opened at least once.
    VariantSend = apps.get_model('crm', 'VariantSend')
    VariantSend.objects.filter(opened=True, open_count=0).update(
        open_count=1, last_opened_at=models.F('opened_at'),
    )


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0060_prospeo_saved_searches'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(_add_columns, migrations.RunPython.noop),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='variantsend',
                    name='open_count',
                    field=models.PositiveIntegerField(default=0),
                ),
                migrations.AddField(
                    model_name='variantsend',
                    name='last_opened_at',
                    field=models.DateTimeField(blank=True, null=True),
                ),
            ],
        ),
        migrations.RunPython(_backfill, migrations.RunPython.noop),
    ]
