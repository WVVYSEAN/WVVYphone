from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('crm', '0084_assistant_attachments_and_suggestions')]
    operations = [migrations.AddField(model_name='manualimport', name='skipped_phone', field=models.IntegerField(default=0))]
