from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('crm', '0062_newsletters')]

    operations = [
        migrations.AddField('warmingplan', 'days_per_stage', models.PositiveIntegerField(default=5)),
        migrations.AddField('warmingplan', 'calendar_days', models.BooleanField(default=False)),
        migrations.AddField('warmingplan', 'send_weekends', models.BooleanField(default=False)),
    ]
