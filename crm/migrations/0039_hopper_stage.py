"""
Adds the hopper feature:
- HeatSettings.cold_lead_emails_per_day  (per-workspace daily drip cap)
- Contact.assigned_campaign              (campaign chosen at import time
                                          so the hopper drain knows what
                                          variant to send when promoting)

The new 'hopper' stage choice itself is purely a Django state change —
the Contact.stage column is a CharField that already accepts arbitrary
string values, so no DDL is needed for it.
"""
from django.db import migrations, models


def _add_columns(apps, schema_editor):
    conn = schema_editor.connection
    if conn.vendor == 'postgresql':
        schema_editor.execute(
            "ALTER TABLE crm_heatsettings "
            "ADD COLUMN IF NOT EXISTS cold_lead_emails_per_day integer NOT NULL DEFAULT 0"
        )
        schema_editor.execute(
            "ALTER TABLE crm_contact "
            "ADD COLUMN IF NOT EXISTS assigned_campaign_id integer NULL"
        )
        # Best-effort FK constraint — skipped if already present
        schema_editor.execute(
            "DO $$ BEGIN "
            "  IF NOT EXISTS ("
            "    SELECT 1 FROM pg_constraint "
            "    WHERE conname = 'crm_contact_assigned_campaign_fk'"
            "  ) THEN "
            "    ALTER TABLE crm_contact "
            "    ADD CONSTRAINT crm_contact_assigned_campaign_fk "
            "    FOREIGN KEY (assigned_campaign_id) REFERENCES crm_campaign(id) "
            "    ON DELETE SET NULL; "
            "  END IF; "
            "END $$;"
        )
    else:
        with conn.cursor() as cursor:
            hs_cols = {row[1] for row in cursor.execute("PRAGMA table_info(crm_heatsettings)")}
            if 'cold_lead_emails_per_day' not in hs_cols:
                cursor.execute(
                    "ALTER TABLE crm_heatsettings "
                    "ADD COLUMN cold_lead_emails_per_day integer NOT NULL DEFAULT 0"
                )
            ct_cols = {row[1] for row in cursor.execute("PRAGMA table_info(crm_contact)")}
            if 'assigned_campaign_id' not in ct_cols:
                cursor.execute(
                    "ALTER TABLE crm_contact "
                    "ADD COLUMN assigned_campaign_id integer NULL "
                    "REFERENCES crm_campaign(id) ON DELETE SET NULL"
                )


def _noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0038_postmark_fields'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(_add_columns, _noop),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='heatsettings',
                    name='cold_lead_emails_per_day',
                    field=models.PositiveIntegerField(default=0),
                ),
                migrations.AddField(
                    model_name='contact',
                    name='assigned_campaign',
                    field=models.ForeignKey(
                        blank=True, null=True,
                        on_delete=models.deletion.SET_NULL,
                        related_name='hopper_contacts',
                        to='crm.campaign',
                    ),
                ),
            ],
        ),
        # Stage choice change is in code (STAGE_META) — record it as a
        # state-only alter so makemigrations stays clean going forward.
        migrations.AlterField(
            model_name='contact',
            name='stage',
            field=models.CharField(
                choices=[
                    ('hopper',         'Hopper'),
                    ('cold_lead',      'Cold Lead'),
                    ('warm_lead',      'Warm Lead'),
                    ('discovery_call', 'Discovery Call'),
                    ('proposal',       'Proposal'),
                    ('negotiation',    'Negotiation'),
                    ('closed_won',     'Closed Won'),
                    ('closed_lost',    'Closed Lost'),
                ],
                default='cold_lead',
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name='company',
            name='stage',
            field=models.CharField(
                choices=[
                    ('hopper',         'Hopper'),
                    ('cold_lead',      'Cold Lead'),
                    ('warm_lead',      'Warm Lead'),
                    ('discovery_call', 'Discovery Call'),
                    ('proposal',       'Proposal'),
                    ('negotiation',    'Negotiation'),
                    ('closed_won',     'Closed Won'),
                    ('closed_lost',    'Closed Lost'),
                ],
                default='cold_lead',
                max_length=20,
            ),
        ),
    ]
