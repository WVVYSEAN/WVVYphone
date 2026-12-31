from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('crm', '0034_campaign_is_default'),
    ]

    operations = [
        migrations.RenameField(
            model_name='heatsettings',
            old_name='resend_api_key',
            new_name='mailtrap_api_token',
        ),
        migrations.RenameField(
            model_name='heatsettings',
            old_name='resend_from_email',
            new_name='from_email',
        ),
        migrations.RenameField(
            model_name='heatsettings',
            old_name='resend_webhook_secret',
            new_name='mailtrap_webhook_secret',
        ),
    ]
