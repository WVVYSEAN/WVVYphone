"""
Renames the Mailtrap-named HeatSettings columns to their Postmark
equivalents. Mirrors the earlier Resend → Mailtrap rename pattern but
uses vendor-aware DDL so it's idempotent across SQLite + Postgres
even if a partial deploy already moved one of the columns.

Token values from the prior provider WILL NOT carry over functionally
(Postmark server tokens have a different shape) — the column rename
preserves whatever string is there, but the user must paste a fresh
Postmark server token in settings.
"""
from django.db import migrations


def _rename_columns(apps, schema_editor):
    conn = schema_editor.connection
    if conn.vendor == 'postgresql':
        # Use information_schema to test current column names so the same
        # migration is safe on freshly built databases (which already use
        # the new names via the model state) and on existing prod (which
        # still has the Mailtrap names).
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'crm_heatsettings'"
            )
            cols = {row[0] for row in cursor.fetchall()}
            if 'mailtrap_api_token' in cols and 'postmark_server_token' not in cols:
                cursor.execute(
                    "ALTER TABLE crm_heatsettings "
                    "RENAME COLUMN mailtrap_api_token TO postmark_server_token"
                )
            if 'mailtrap_webhook_secret' in cols and 'postmark_webhook_secret' not in cols:
                cursor.execute(
                    "ALTER TABLE crm_heatsettings "
                    "RENAME COLUMN mailtrap_webhook_secret TO postmark_webhook_secret"
                )
    else:
        with conn.cursor() as cursor:
            cols = {row[1] for row in cursor.execute("PRAGMA table_info(crm_heatsettings)")}
            if 'mailtrap_api_token' in cols and 'postmark_server_token' not in cols:
                cursor.execute(
                    "ALTER TABLE crm_heatsettings "
                    "RENAME COLUMN mailtrap_api_token TO postmark_server_token"
                )
            if 'mailtrap_webhook_secret' in cols and 'postmark_webhook_secret' not in cols:
                cursor.execute(
                    "ALTER TABLE crm_heatsettings "
                    "RENAME COLUMN mailtrap_webhook_secret TO postmark_webhook_secret"
                )


def _noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0037_apifysearch_import_cap'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(_rename_columns, _noop),
            ],
            state_operations=[
                migrations.RenameField(
                    model_name='heatsettings',
                    old_name='mailtrap_api_token',
                    new_name='postmark_server_token',
                ),
                migrations.RenameField(
                    model_name='heatsettings',
                    old_name='mailtrap_webhook_secret',
                    new_name='postmark_webhook_secret',
                ),
            ],
        ),
    ]
