"""Current subscriber reach for presentation, independent of financial rewards."""
from django.db.models import F, Q
from django.utils import timezone

from apps.subscriptions.models import Subscription
from apps.subscriptions.usage import is_subscription_expired
from .models import Referral


async def active_referral_count(user_id, brand_id, *, at=None):
    now = at or timezone.now()
    referred_users = Referral.objects.filter(
        brand_id=brand_id, referrer_id=user_id, referrer__brand_id=brand_id,
        referee__brand_id=brand_id, referee__is_active=True,
    ).exclude(status=Referral.ReferralStatus.REJECTED).exclude(
        referee_id=user_id,
    ).values('referee_id')
    subscriptions = Subscription.objects.filter(
        brand_id=brand_id, owner_id__in=referred_users,
        vpn_provider__brand_id=brand_id, status=Subscription.SubscriptionStatus.ACTIVE,
    ).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=now),
    ).filter(
        Q(starts_at__isnull=True) | Q(starts_at__lte=now),
    ).filter(
        Q(is_gift=False) | Q(order__recipient_id=F('owner_id'), order__recipient_claimed_at__isnull=False),
    ).select_related('plan', 'vpn_provider', 'remote_account').defer('connectix_password')
    active_users = set()
    async for subscription in subscriptions.aiterator(chunk_size=200):
        if subscription.owner_id not in active_users and not is_subscription_expired(subscription, now=now):
            active_users.add(subscription.owner_id)
    return len(active_users)
