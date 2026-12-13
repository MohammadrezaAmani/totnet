import logging
from celery import shared_task
from django.utils import timezone
from django.db.models import Q
from .inbox_models import InboxCampaign
from .inbox import publish_campaign
logger=logging.getLogger(__name__)

@shared_task
def publish_due_inbox_campaigns():
    count=0
    ids=list(InboxCampaign.objects.filter(is_active=True,starts_at__lte=timezone.now(),dispatched_at__isnull=True).filter(
        Q(expires_at__isnull=True)|Q(expires_at__gt=timezone.now())).order_by('pk').values_list('pk',flat=True)[:20])
    for pk in ids:
        try:count+=publish_campaign(pk)
        except Exception as exc:logger.warning('Inbox campaign %s failed (%s)',pk,type(exc).__name__)
    return count
