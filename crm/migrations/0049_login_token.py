"""
Adds LoginToken, the table behind emailed sign-in links.

A new table rather than columns on an existing one, so the plain CreateModel is
safe here — the idempotent DDL the neighbouring migrations use exists because those
columns had been added out of band on production first, which cannot be true of a
table that does not yet exist.

Nothing to backfill: tokens are minted on request and expire within minutes, so an
empty table is the correct starting state.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0048_campaign_sequences'),
    ]

    operations = [
        migrations.CreateModel(
            name='LoginToken',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('email', models.EmailField(db_index=True, max_length=254)),
                ('token_hash', models.CharField(max_length=64, unique=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('expires_at', models.DateTimeField()),
                ('used_at', models.DateTimeField(blank=True, null=True)),
                ('requested_ip', models.GenericIPAddressField(blank=True, null=True)),
            ],
            options={
                'verbose_name': 'Login Token',
                'ordering': ['-created_at'],
            },
        ),
    ]
