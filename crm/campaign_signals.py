from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver
from django.utils import timezone

from .models import Campaign, EmailVariant


@receiver(post_save, sender=EmailVariant)
@receiver(post_delete, sender=EmailVariant)
def touch_campaign(sender, instance, **kwargs):
    if kwargs.get('raw'):
        return
    Campaign.objects.filter(pk=instance.campaign_id).update(last_edited_at=timezone.now())
