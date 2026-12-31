"""
Records bounces and spam complaints against the contact, and links a send to
Resend's own message id.

Until now `email.bounced` and `email.complained` webhooks were accepted and
discarded, so a dead address kept being mailed and someone who reported us as
spam received the next email too. Both are among the fastest ways to lose a
sending domain, and neither was visible anywhere in the app.

These are kept separate from `unsubscribed` deliberately. A bounce is the address
failing, a complaint is the recipient reporting us, and an unsubscribe is a
request — three different facts that need different responses, and collapsing
them would make it impossible to explain later why a contact went quiet.

`VariantSend.resend_email_id` exists so an event can be matched to the exact send
that caused it. The fallback — the contact's latest send — is wrong as soon as two
campaigns run at the same time.
"""
from django.db import migrations, models


def _add_columns(apps, schema_editor):
    conn = schema_editor.connection
    if conn.vendor == 'postgresql':
        for ddl in (
            "ADD COLUMN IF NOT EXISTS email_bounced boolean NOT NULL DEFAULT false",
            "ADD COLUMN IF NOT EXISTS email_bounced_at timestamp with time zone NULL",
            "ADD COLUMN IF NOT EXISTS email_bounce_reason varchar(500) NOT NULL DEFAULT ''",
            "ADD COLUMN IF NOT EXISTS complained boolean NOT NULL DEFAULT false",
            "ADD COLUMN IF NOT EXISTS complained_at timestamp with time zone NULL",
        ):
            schema_editor.execute(f"ALTER TABLE crm_contact {ddl}")
        schema_editor.execute(
            "ALTER TABLE crm_variantsend "
            "ADD COLUMN IF NOT EXISTS resend_email_id varchar(64) NOT NULL DEFAULT ''"
        )
        schema_editor.execute(
            "CREATE INDEX IF NOT EXISTS crm_variantsend_resend_email_id_idx "
            "ON crm_variantsend (resend_email_id)"
        )
    else:
        with conn.cursor() as cursor:
            cols = {row[1] for row in cursor.execute("PRAGMA table_info(crm_contact)")}
            for name, ddl in (
                ('email_bounced', "ADD COLUMN email_bounced bool NOT NULL DEFAULT 0"),
                ('email_bounced_at', "ADD COLUMN email_bounced_at datetime NULL"),
                ('email_bounce_reason',
                 "ADD COLUMN email_bounce_reason varchar(500) NOT NULL DEFAULT ''"),
                ('complained', "ADD COLUMN complained bool NOT NULL DEFAULT 0"),
                ('complained_at', "ADD COLUMN complained_at datetime NULL"),
            ):
                if name not in cols:
                    cursor.execute(f"ALTER TABLE crm_contact {ddl}")

            send_cols = {row[1] for row in cursor.execute("PRAGMA table_info(crm_variantsend)")}
            if 'resend_email_id' not in send_cols:
                cursor.execute(
                    "ALTER TABLE crm_variantsend "
                    "ADD COLUMN resend_email_id varchar(64) NOT NULL DEFAULT ''"
                )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS crm_variantsend_resend_email_id_idx "
                "ON crm_variantsend (resend_email_id)"
            )


def _noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0046_contact_unsubscribe'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(_add_columns, _noop),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='contact',
                    name='email_bounced',
                    field=models.BooleanField(default=False),
                ),
                migrations.AddField(
                    model_name='contact',
                    name='email_bounced_at',
                    field=models.DateTimeField(blank=True, null=True),
                ),
                migrations.AddField(
                    model_name='contact',
                    name='email_bounce_reason',
                    field=models.CharField(blank=True, default='', max_length=500),
                ),
                migrations.AddField(
                    model_name='contact',
                    name='complained',
                    field=models.BooleanField(default=False),
                ),
                migrations.AddField(
                    model_name='contact',
                    name='complained_at',
                    field=models.DateTimeField(blank=True, null=True),
                ),
                migrations.AddField(
                    model_name='variantsend',
                    name='resend_email_id',
                    field=models.CharField(blank=True, db_index=True, default='', max_length=64),
                ),
            ],
        ),
    ]
