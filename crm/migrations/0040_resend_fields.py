"""
Renames the Postmark-named HeatSettings columns back to their Resend
equivalents. Mirrors the earlier Mailtrap -> Postmark rename pattern but
uses vendor-aware DDL so it's idempotent across SQLite + Postgres even if
a partial deploy already moved one of the columns.

Token values from the prior provider WILL NOT carry over functionally
(Resend API keys have a different shape than Postmark server tokens) — the
column rename preserves whatever string is there, but the user must paste a
fresh Resend API key in settings. Likewise resend_webhook_secret now holds a
Svix signing secret (whsec_...) rather than a Postmark Basic-Auth password.
"""
from django.db import migrations


_RENAMES = [
    ('postmark_server_token',   'resend_api_key'),
    ('postmark_webhook_secret', 'resend_webhook_secret'),
]


def _rename_columns(apps, schema_editor):
    conn = schema_editor.connection
    if conn.vendor == 'postgresql':
        # Use information_schema so the same migration is safe on freshly
        # built databases (already using the new names via model state) and
        # on existing prod (which still has the Postmark names).
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'crm_heatsettings'"
            )
            cols = {row[0] for row in cursor.fetchall()}
            for old, new in _RENAMES:
                if old in cols and new not in cols:
                    cursor.execute(
                        f"ALTER TABLE crm_heatsettings RENAME COLUMN {old} TO {new}"
                    )
    else:
        with conn.cursor() as cursor:
            cols = {row[1] for row in cursor.execute("PRAGMA table_info(crm_heatsettings)")}
            for old, new in _RENAMES:
                if old in cols and new not in cols:
                    cursor.execute(
                        f"ALTER TABLE crm_heatsettings RENAME COLUMN {old} TO {new}"
                    )


def _noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0039_hopper_stage'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(_rename_columns, _noop),
            ],
            state_operations=[
                migrations.RenameField(
                    model_name='heatsettings',
                    old_name='postmark_server_token',
                    new_name='resend_api_key',
                ),
                migrations.RenameField(
                    model_name='heatsettings',
                    old_name='postmark_webhook_secret',
                    new_name='resend_webhook_secret',
                ),
            ],
        ),
    ]
