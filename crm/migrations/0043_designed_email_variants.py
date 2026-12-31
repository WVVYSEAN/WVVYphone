"""
Adds designed-email storage and client review state to EmailVariant.

`body_html` holds built HTML for emails that were designed rather than typed,
leaving `body` as the plain-text alternative. Splitting them is what makes the
send genuinely multipart: previously an HTML body stored in `body` was also used
as the text/plain part, which reads as raw markup to anyone whose client shows
text and counts against spam scoring.

The review columns record per-email client sign-off so approval is auditable
instead of remembered from a call.
"""
from django.db import migrations, models


def _add_columns(apps, schema_editor):
    conn = schema_editor.connection
    if conn.vendor == 'postgresql':
        for ddl in (
            "ADD COLUMN IF NOT EXISTS body_html text NOT NULL DEFAULT ''",
            "ADD COLUMN IF NOT EXISTS preheader varchar(255) NOT NULL DEFAULT ''",
            "ADD COLUMN IF NOT EXISTS review_status varchar(20) NOT NULL DEFAULT 'pending'",
            "ADD COLUMN IF NOT EXISTS review_comment text NOT NULL DEFAULT ''",
            "ADD COLUMN IF NOT EXISTS reviewed_at timestamp with time zone NULL",
            "ADD COLUMN IF NOT EXISTS reviewed_by varchar(254) NOT NULL DEFAULT ''",
        ):
            schema_editor.execute(f"ALTER TABLE crm_emailvariant {ddl}")
    else:
        with conn.cursor() as cursor:
            cols = {row[1] for row in cursor.execute("PRAGMA table_info(crm_emailvariant)")}
            for name, ddl in (
                ('body_html', "ADD COLUMN body_html text NOT NULL DEFAULT ''"),
                ('preheader', "ADD COLUMN preheader varchar(255) NOT NULL DEFAULT ''"),
                ('review_status', "ADD COLUMN review_status varchar(20) NOT NULL DEFAULT 'pending'"),
                ('review_comment', "ADD COLUMN review_comment text NOT NULL DEFAULT ''"),
                ('reviewed_at', "ADD COLUMN reviewed_at datetime NULL"),
                ('reviewed_by', "ADD COLUMN reviewed_by varchar(254) NOT NULL DEFAULT ''"),
            ):
                if name not in cols:
                    cursor.execute(f"ALTER TABLE crm_emailvariant {ddl}")


def _noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0042_contact_sequence_started'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(_add_columns, _noop),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='emailvariant',
                    name='body_html',
                    field=models.TextField(blank=True, default=''),
                ),
                migrations.AddField(
                    model_name='emailvariant',
                    name='preheader',
                    field=models.CharField(blank=True, default='', max_length=255),
                ),
                migrations.AddField(
                    model_name='emailvariant',
                    name='review_status',
                    field=models.CharField(
                        choices=[
                            ('pending', 'Awaiting review'),
                            ('approved', 'Approved'),
                            ('changes_requested', 'Changes requested'),
                        ],
                        default='pending',
                        max_length=20,
                    ),
                ),
                migrations.AddField(
                    model_name='emailvariant',
                    name='review_comment',
                    field=models.TextField(blank=True, default=''),
                ),
                migrations.AddField(
                    model_name='emailvariant',
                    name='reviewed_at',
                    field=models.DateTimeField(blank=True, null=True),
                ),
                migrations.AddField(
                    model_name='emailvariant',
                    name='reviewed_by',
                    field=models.CharField(blank=True, default='', max_length=254),
                ),
            ],
        ),
    ]
