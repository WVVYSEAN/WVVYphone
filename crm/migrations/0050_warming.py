"""
Adds WarmingPlan and WarmingEvent, the tables behind the domain warming ramp.

Two new tables rather than columns on HeatSettings, so plain CreateModel is safe
here for the same reason it was in 0049: the idempotent DDL the earlier migrations
use exists because those columns had been added to production by hand first, which
cannot be true of a table that does not yet exist.

Not on HeatSettings despite the daily cap living there, because a ramp is a
sequence of decisions with a history, and history wants rows. Squeezing it into
the settings row would mean the only record of why the cap moved is the cap.

No backfill and no plan rows created. A plan starts disabled and is opted into per
workspace, so an existing workspace keeps sending at exactly the
`cold_lead_emails_per_day` it was set to until someone turns warming on.
"""

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0049_login_token'),
    ]

    operations = [
        migrations.CreateModel(
            name='WarmingPlan',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('enabled', models.BooleanField(default=False)),
                ('ladder', models.TextField(default='[]')),
                ('stage', models.PositiveIntegerField(default=0)),
                ('stage_started_on', models.DateField(blank=True, null=True)),
                ('sending_days_at_stage', models.PositiveIntegerField(default=0)),
                ('status', models.CharField(choices=[('ramping', 'Ramping'), ('holding', 'Holding'), ('cruising', 'Cruising'), ('paused', 'Paused')], default='ramping', max_length=20)),
                ('hold_reason', models.CharField(blank=True, default='', max_length=500)),
                ('last_evaluated_on', models.DateField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('workspace', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='warming_plan', to='crm.workspace')),
            ],
            options={
                'verbose_name': 'Warming Plan',
            },
        ),
        migrations.CreateModel(
            name='WarmingEvent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('at', models.DateTimeField(auto_now_add=True)),
                ('kind', models.CharField(choices=[('started', 'Started'), ('advanced', 'Advanced'), ('held', 'Held'), ('stepped_back', 'Stepped back'), ('cruise', 'Reached cruise')], max_length=20)),
                ('from_cap', models.PositiveIntegerField(default=0)),
                ('to_cap', models.PositiveIntegerField(default=0)),
                ('detail', models.TextField(blank=True, default='')),
                ('plan', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='events', to='crm.warmingplan')),
            ],
            options={
                'verbose_name': 'Warming Event',
                'ordering': ['-at'],
            },
        ),
    ]
