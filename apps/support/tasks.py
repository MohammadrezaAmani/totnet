from celery import shared_task
from .models import SupportTicket
from .ticket_policy import apply_legacy_ticket

@shared_task
def reconcile_legacy_referral_tickets(limit=200):
    ids=list(SupportTicket.objects.filter(category__kind='legacy_referrals',legacy_referral_approved_at__isnull=False,
        legacy_referral_applied_at__isnull=True,legacy_referral_error='',status='pending_internal').order_by('legacy_referral_approved_at').values_list('pk',flat=True)[:limit])
    return sum(bool(apply_legacy_ticket(pk)) for pk in ids)
