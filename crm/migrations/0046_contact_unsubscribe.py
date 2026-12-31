"""
Adds contact-level opt-out: Contact.unsubscribed / unsubscribed_at /
unsubscribe_token.

`VariantSend.unsubscribed` already existed, but it only records that an opt-out
happened on one send — it cannot stop the next email, because the send that would
suppress it does not exist yet. Suppression has to live on the contact.

The token is nullable and unique, and is minted lazily on first use rather than
backfilled here. Most contacts in a workspace are never emailed, so writing a
token for every one of tens of thousands of rows would be work with no purpose.
Both Postgres and SQLite permit multiple NULLs under a unique constraint, which
is what makes the lazy approach safe.
"""
from django.db import migrations, models


def _add_columns(apps, schema_editor):
    conn = schema_editor.connection
    if conn.vendor == 'postgresql':
        for ddl in (
            "ADD COLUMN IF NOT EXISTS unsubscribed boolean NOT NULL DEFAULT false",
            "ADD COLUMN IF NOT EXISTS unsubscribed_at timestamp with time zone NULL",
            "ADD COLUMN IF NOT EXISTS unsubscribe_token varchar(64) NULL",
        ):
            schema_editor.execute(f"ALTER TABLE crm_contact {ddl}")
        # Separate statement: a unique index cannot be declared with ADD COLUMN
        # IF NOT EXISTS, and this form is itself idempotent.
        schema_editor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS crm_contact_unsubscribe_token_uniq "
            "ON crm_contact (unsubscribe_token)"
        )
    else:
        with conn.cursor() as cursor:
            cols = {row[1] for row in cursor.execute("PRAGMA table_info(crm_contact)")}
            for name, ddl in (
                ('unsubscribed', "ADD COLUMN unsubscribed bool NOT NULL DEFAULT 0"),
                ('unsubscribed_at', "ADD COLUMN unsubscribed_at datetime NULL"),
                ('unsubscribe_token', "ADD COLUMN unsubscribe_token varchar(64) NULL"),
            ):
                if name not in cols:
                    cursor.execute(f"ALTER TABLE crm_contact {ddl}")
            cursor.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS crm_contact_unsubscribe_token_uniq "
                "ON crm_contact (unsubscribe_token)"
            )


def _noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0045_pdfemailimport'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(_add_columns, _noop),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='contact',
                    name='unsubscribed',
                    field=models.BooleanField(default=False),
                ),
                migrations.AddField(
                    model_name='contact',
                    name='unsubscribed_at',
                    field=models.DateTimeField(blank=True, null=True),
                ),
                migrations.AddField(
                    model_name='contact',
                    name='unsubscribe_token',
                    field=models.CharField(blank=True, max_length=64, null=True, unique=True),
                ),
            ],
        ),
    ]
