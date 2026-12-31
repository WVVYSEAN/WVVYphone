"""
Multi-step campaign sequences: step numbers, sticky A/B tracks, per-step timing.

Campaigns could only ever send one touch. `get_next_variant()` picked the active
variant with the fewest sends, which is correct for an A/B test of a single email
and useless for a four-email sequence — it would hand a contact email 3 first and
email 1 third, and would switch them between tracks along the way.

Everything defaults to step 1 with a blank track, so an existing campaign remains
exactly the round-robin single touch it was.

The backfill reads what the import already encoded in variant labels, e.g.
"01-a - track A - day 0 - The architects behind Casa by Pend." That was written
for humans reading a list, but it is also the only record of the designer's
intended order and cadence, so it is worth parsing rather than asking someone to
re-enter 11 rows by hand. Labels that carry no leading number are left at step 1.

Day offsets in the labels are cumulative from the first email; `delay_days` is the
gap from the previous step, so day 0/14/28/42 becomes 0/14/14/14.
"""
import re

from django.db import migrations, models

_STEP  = re.compile(r'^\s*(\d+)\s*-')
_TRACK = re.compile(r'track\s+([A-Za-z0-9]+)', re.IGNORECASE)
_DAY   = re.compile(r'day\s+(\d+)', re.IGNORECASE)


def _add_columns(apps, schema_editor):
    conn = schema_editor.connection
    if conn.vendor == 'postgresql':
        for ddl in (
            "ADD COLUMN IF NOT EXISTS step_number integer NOT NULL DEFAULT 1",
            "ADD COLUMN IF NOT EXISTS track varchar(20) NOT NULL DEFAULT ''",
            "ADD COLUMN IF NOT EXISTS delay_days integer NOT NULL DEFAULT 0",
        ):
            schema_editor.execute(f"ALTER TABLE crm_emailvariant {ddl}")
        for ddl in (
            "ADD COLUMN IF NOT EXISTS sequence_step integer NOT NULL DEFAULT 0",
            "ADD COLUMN IF NOT EXISTS sequence_track varchar(20) NOT NULL DEFAULT ''",
            "ADD COLUMN IF NOT EXISTS sequence_next_at timestamp with time zone NULL",
        ):
            schema_editor.execute(f"ALTER TABLE crm_contact {ddl}")
        schema_editor.execute(
            "CREATE INDEX IF NOT EXISTS crm_contact_sequence_next_at_idx "
            "ON crm_contact (sequence_next_at)"
        )
    else:
        with conn.cursor() as cursor:
            variant_cols = {r[1] for r in cursor.execute("PRAGMA table_info(crm_emailvariant)")}
            for name, ddl in (
                ('step_number', "ADD COLUMN step_number integer NOT NULL DEFAULT 1"),
                ('track',       "ADD COLUMN track varchar(20) NOT NULL DEFAULT ''"),
                ('delay_days',  "ADD COLUMN delay_days integer NOT NULL DEFAULT 0"),
            ):
                if name not in variant_cols:
                    cursor.execute(f"ALTER TABLE crm_emailvariant {ddl}")

            contact_cols = {r[1] for r in cursor.execute("PRAGMA table_info(crm_contact)")}
            for name, ddl in (
                ('sequence_step',    "ADD COLUMN sequence_step integer NOT NULL DEFAULT 0"),
                ('sequence_track',   "ADD COLUMN sequence_track varchar(20) NOT NULL DEFAULT ''"),
                ('sequence_next_at', "ADD COLUMN sequence_next_at datetime NULL"),
            ):
                if name not in contact_cols:
                    cursor.execute(f"ALTER TABLE crm_contact {ddl}")
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS crm_contact_sequence_next_at_idx "
                "ON crm_contact (sequence_next_at)"
            )


def _backfill(apps, schema_editor):
    EmailVariant = apps.get_model('crm', 'EmailVariant')
    Campaign     = apps.get_model('crm', 'Campaign')

    for campaign in Campaign.objects.all():
        variants = list(EmailVariant.objects.filter(campaign=campaign).order_by('created_at'))
        parsed = []
        for v in variants:
            label = v.label or ''
            step_match = _STEP.search(label)
            if not step_match:
                # Nothing to infer: leave it as a single-step A/B entrant.
                continue
            track_match = _TRACK.search(label)
            day_match   = _DAY.search(label)
            parsed.append((
                v,
                int(step_match.group(1)),
                (track_match.group(1).lower() if track_match else ''),
                (int(day_match.group(1)) if day_match else None),
            ))

        if not parsed:
            continue

        # Cumulative day per step -> gap from the previous step.
        day_by_step = {}
        for _, step, _, day in parsed:
            if day is not None:
                day_by_step.setdefault(step, day)
        ordered_steps = sorted(day_by_step)

        gaps = {}
        previous_day = 0
        for step in ordered_steps:
            gaps[step] = max(0, day_by_step[step] - previous_day)
            previous_day = day_by_step[step]

        for variant, step, track, _ in parsed:
            variant.step_number = step
            variant.track       = track
            variant.delay_days  = gaps.get(step, 0)
            variant.save(update_fields=['step_number', 'track', 'delay_days'])


def _noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0047_bounce_and_complaint_suppression'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunPython(_add_columns, _noop)],
            state_operations=[
                migrations.AddField(
                    model_name='emailvariant',
                    name='step_number',
                    field=models.IntegerField(default=1),
                ),
                migrations.AddField(
                    model_name='emailvariant',
                    name='track',
                    field=models.CharField(
                        blank=True, default='', max_length=20,
                        help_text='A/B track this email belongs to; blank means all tracks'),
                ),
                migrations.AddField(
                    model_name='emailvariant',
                    name='delay_days',
                    field=models.IntegerField(
                        default=0,
                        help_text='Days after the previous step before this email sends'),
                ),
                migrations.AddField(
                    model_name='contact',
                    name='sequence_step',
                    field=models.IntegerField(default=0),
                ),
                migrations.AddField(
                    model_name='contact',
                    name='sequence_track',
                    field=models.CharField(blank=True, default='', max_length=20),
                ),
                migrations.AddField(
                    model_name='contact',
                    name='sequence_next_at',
                    field=models.DateTimeField(
                        blank=True, db_index=True, null=True,
                        help_text='When the next step in the sequence is due'),
                ),
            ],
        ),
        migrations.RunPython(_backfill, _noop),
    ]
