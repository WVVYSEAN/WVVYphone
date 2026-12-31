"""
Adds Contact.sequence_started / sequence_started_at.

Imported leads now always land in the hopper and are never emailed until
someone presses "Start Sequence" on the Hopper page, which sets these. The
daily drain only touches contacts where sequence_started is true, so leads
already sitting in the hopper when this ships stay put until started.
"""
from django.db import migrations, models


def _add_columns(apps, schema_editor):
    conn = schema_editor.connection
    if conn.vendor == 'postgresql':
        schema_editor.execute(
            "ALTER TABLE crm_contact "
            "ADD COLUMN IF NOT EXISTS sequence_started boolean NOT NULL DEFAULT false"
        )
        schema_editor.execute(
            "ALTER TABLE crm_contact "
            "ADD COLUMN IF NOT EXISTS sequence_started_at timestamp with time zone NULL"
        )
    else:
        with conn.cursor() as cursor:
            cols = {row[1] for row in cursor.execute("PRAGMA table_info(crm_contact)")}
            if 'sequence_started' not in cols:
                cursor.execute(
                    "ALTER TABLE crm_contact "
                    "ADD COLUMN sequence_started bool NOT NULL DEFAULT 0"
                )
            if 'sequence_started_at' not in cols:
                cursor.execute(
                    "ALTER TABLE crm_contact "
                    "ADD COLUMN sequence_started_at datetime NULL"
                )


def _mark_non_hopper_started(apps, schema_editor):
    """
    Anything that already left the hopper has had its sequence started by
    definition — the old drain promoted contacts to cold_lead as it emailed
    them. Marking them keeps reporting honest and stops a future "start"
    from looking like it covers contacts that were emailed long ago.
    """
    Contact = apps.get_model('crm', 'Contact')
    Contact.objects.exclude(stage='hopper').update(sequence_started=True)


def _noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0041_alter_heatsettings_resend_webhook_secret'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(_add_columns, _noop),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='contact',
                    name='sequence_started',
                    field=models.BooleanField(
                        default=False,
                        help_text='Outreach has been started for this contact',
                    ),
                ),
                migrations.AddField(
                    model_name='contact',
                    name='sequence_started_at',
                    field=models.DateTimeField(blank=True, null=True),
                ),
            ],
        ),
        migrations.RunPython(_mark_non_hopper_started, _noop),
    ]
