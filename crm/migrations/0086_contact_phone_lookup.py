from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('crm', '0085_manualimport_skipped_phone')]
    operations = [migrations.AddField(model_name='contact', name='phone_lookup', field=models.JSONField(default=dict, blank=True))]
