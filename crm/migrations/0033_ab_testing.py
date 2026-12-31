from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0032_contact_log_entry'),
    ]

    operations = [
        # 1. Campaign (without drift_winner_variant — added after EmailVariant exists)
        migrations.CreateModel(
            name='Campaign',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=255)),
                ('status', models.CharField(choices=[('active', 'Active'), ('paused', 'Paused'), ('archived', 'Archived')], default='active', max_length=20)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('auto_winner_enabled', models.BooleanField(default=False)),
                ('auto_winner_min_sends', models.IntegerField(default=100)),
                ('auto_winner_min_gap', models.FloatField(default=5.0)),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='campaigns', to='crm.workspace')),
            ],
            options={'ordering': ['-created_at']},
        ),

        # 2. EmailVariant (references Campaign)
        migrations.CreateModel(
            name='EmailVariant',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('label', models.CharField(max_length=100)),
                ('subject_line', models.CharField(max_length=500)),
                ('body', models.TextField()),
                ('status', models.CharField(choices=[('active', 'Active'), ('paused', 'Paused')], default='active', max_length=20)),
                ('is_winner', models.BooleanField(default=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('last_edited_at', models.DateTimeField(auto_now=True)),
                ('campaign', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='variants', to='crm.campaign')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='email_variants', to='crm.workspace')),
            ],
            options={'ordering': ['created_at']},
        ),

        # 3. VariantSend
        migrations.CreateModel(
            name='VariantSend',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('sent_at', models.DateTimeField(auto_now_add=True)),
                ('subject_line_used', models.CharField(blank=True, max_length=500)),
                ('opened', models.BooleanField(default=False)),
                ('opened_at', models.DateTimeField(blank=True, null=True)),
                ('replied', models.BooleanField(default=False)),
                ('replied_at', models.DateTimeField(blank=True, null=True)),
                ('reply_was_positive', models.BooleanField(blank=True, null=True)),
                ('booked', models.BooleanField(default=False)),
                ('booked_at', models.DateTimeField(blank=True, null=True)),
                ('bounced', models.BooleanField(default=False)),
                ('bounced_at', models.DateTimeField(blank=True, null=True)),
                ('unsubscribed', models.BooleanField(default=False)),
                ('unsubscribed_at', models.DateTimeField(blank=True, null=True)),
                ('open_tracking_token', models.CharField(blank=True, max_length=64, unique=True)),
                ('contact', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='variant_sends', to='crm.contact')),
                ('variant', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='sends', to='crm.emailvariant')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='crm.workspace')),
            ],
            options={'unique_together': {('variant', 'contact')}},
        ),

        # 4. DriftVariantEmail
        migrations.CreateModel(
            name='DriftVariantEmail',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('order', models.IntegerField()),
                ('delay_days', models.IntegerField(default=3)),
                ('subject_line', models.CharField(max_length=500)),
                ('body', models.TextField()),
                ('variant', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='drift_emails', to='crm.emailvariant')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='crm.workspace')),
            ],
            options={'ordering': ['order']},
        ),

        # 5. CampaignActivityLog
        migrations.CreateModel(
            name='CampaignActivityLog',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('occurred_at', models.DateTimeField(auto_now_add=True)),
                ('event_type', models.CharField(max_length=100)),
                ('detail', models.TextField(blank=True)),
                ('campaign', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='activity_logs', to='crm.campaign')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='crm.workspace')),
            ],
            options={'ordering': ['-occurred_at']},
        ),

        # 6. Campaign.drift_winner_variant (added after EmailVariant exists)
        migrations.AddField(
            model_name='campaign',
            name='drift_winner_variant',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='drift_winner_for', to='crm.emailvariant'),
        ),

        # 7. Contact.campaign + Contact.variant
        migrations.AddField(
            model_name='contact',
            name='campaign',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='contacts', to='crm.campaign'),
        ),
        migrations.AddField(
            model_name='contact',
            name='variant',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='contacts', to='crm.emailvariant'),
        ),

        # 8. ApifyRun.campaign
        migrations.AddField(
            model_name='apifyrun',
            name='campaign',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='apify_runs', to='crm.campaign'),
        ),
    ]
