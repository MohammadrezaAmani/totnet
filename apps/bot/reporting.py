"""Overlapping sales segments and currency-separated operational reports."""

from datetime import timedelta
from decimal import Decimal
from django.db.models import Count, Sum, Avg, Q
from django.utils import timezone
from apps.accounts.models import User, UserProfile
from apps.brands.models import BrandConfiguration
from apps.orders.models import Order
from apps.referrals.models import UserChallenge
from apps.subscriptions.models import Subscription
from .analytics import paid_orders
from .models import LeadSegment

SEGMENTS = {
    "joined_only": "ورود بدون مشخصات اولیه و بدون خرید",
    "profile_only": "مشخصات اولیه بدون خرید",
    "purchased": "خرید موفق",
    "no_referrals": "بدون معرفی موفق",
    "under_three_referrals": "کمتر از سه معرفی موفق در ۳۰ روز",
    "low_usage": "مصرف کم در چهار روز نخست اتصال",
    "no_challenge": "بدون شرکت در چالش",
    "not_connected": "اشتراک فعال بدون مشاهده اتصال پس از چهار روز",
}


def segment_keys(user, *, now=None):
    from apps.referrals.access import successful_referrals_queryset
    from apps.subscriptions.usage import consumed_traffic_gb

    now = now or timezone.now()
    profile = UserProfile.objects.filter(user=user).first()
    initial = bool(
        user.full_name and profile and (profile.devices or profile.device_type)
    )
    bought = paid_orders(user.brand_id).filter(user_id=user.pk).exists()
    keys = {"purchased"} if bought else {"profile_only" if initial else "joined_only"}
    refs = successful_referrals_queryset(user.pk, user.brand_id)
    if not refs.exists():
        keys.add("no_referrals")
    if refs.filter(converted_at__gte=now - timedelta(days=30)).count() < 3:
        keys.add("under_three_referrals")
    if not UserChallenge.objects.filter(
        user=user, status__in=("active", "succeeded", "failed")
    ).exists():
        keys.add("no_challenge")
    config = BrandConfiguration.objects.filter(brand_id=user.brand_id).first()
    threshold = config.low_usage_gb if config else Decimal("1")
    for sub in Subscription.objects.filter(owner=user, status="active").select_related(
        "vpn_provider", "remote_account"
    ):
        used = consumed_traffic_gb(sub)
        remote = getattr(sub, "remote_account", None)
        fresh = (
            remote
            and remote.last_synced_at
            and remote.last_synced_at >= now - timedelta(minutes=30)
        )
        if (
            fresh
            and sub.imported_at is None
            and sub.first_usage_at is None
            and used == 0
            and sub.starts_at
            and sub.starts_at <= now - timedelta(days=4)
        ):
            keys.add("not_connected")
        # first_usage_at is established from observed traffic, not a guessed start date.
        if sub.first_usage_at and now >= sub.first_usage_at + timedelta(days=4):
            if (
                sub.first_four_days_usage_gb is not None
                and sub.first_four_days_usage_gb < threshold
                and consumed_traffic_gb(sub) is not None
                and consumed_traffic_gb(sub) < threshold
            ):
                keys.add("low_usage")
    return keys


def refresh_segments(brand_id):
    now = timezone.now()
    for user in User.objects.filter(brand_id=brand_id, is_active=True).iterator(
        chunk_size=200
    ):
        keys = segment_keys(user, now=now)
        LeadSegment.objects.filter(user=user).exclude(key__in=keys).delete()
        for key in keys:
            LeadSegment.objects.update_or_create(
                user=user, key=key, defaults={"brand_id": brand_id, "checked_at": now}
            )


def financial_summary(brand_id, begin=None, end=None):
    from apps.referrals.access import paid_purchase_orders
    from apps.orders.models import Payment
    from apps.referrals.models import ReferralReward

    paid = paid_purchase_orders(brand_id)
    if begin:
        paid = paid.filter(paid_at__gte=begin)
    if end:
        paid = paid.filter(paid_at__lt=end)
    qs = Order.objects.filter(pk__in=paid.values("pk"))
    # Do not sum unrelated currencies or label this contribution as net profit.
    rows = list(
        qs.values("currency")
        .annotate(
            orders=Count("pk"),
            sales=Sum("final_price"),
            discounts=Sum("discount_amount"),
            cost=Sum("upstream_cost_snapshot"),
            average_order=Avg("final_price"),
            traffic_sold_gb=Sum("traffic_limit_snapshot_gb"),
            unlimited_orders=Count("pk", filter=Q(traffic_unlimited_snapshot=True)),
            unknown_traffic_orders=Count(
                "pk", filter=Q(traffic_unlimited_snapshot__isnull=True)
            ),
        )
        .order_by("currency")
    )
    for row in rows:
        payments = Payment.objects.filter(
            order_id__in=qs.values("pk"), status="confirmed", currency=row["currency"]
        )
        row["external_paid"] = payments.exclude(payment_method="wallet").aggregate(
            total=Sum("amount")
        )["total"] or Decimal(0)
        row["wallet_used"] = payments.filter(payment_method="wallet").aggregate(
            total=Sum("amount")
        )["total"] or Decimal(0)
        row["reward_value"] = ReferralReward.objects.filter(
            brand_id=brand_id,
            order_id__in=qs.values("pk"),
            currency=row["currency"],
            status="processed",
        ).aggregate(total=Sum("cash_value"))["total"] or Decimal(0)
        row["contribution_before_overhead"] = (
            row["sales"] - row["cost"] - row["reward_value"]
        )
    return rows


def growth_summary(brand_id, begin=None, end=None):
    from apps.referrals.models import Referral

    users = User.objects.filter(brand_id=brand_id)
    refs = Referral.objects.filter(brand_id=brand_id)
    if begin:
        users = users.filter(created_at__gte=begin)
        refs = refs.filter(created_at__gte=begin)
    if end:
        users = users.filter(created_at__lt=end)
        refs = refs.filter(created_at__lt=end)
    total = users.count()
    buyers = (
        paid_orders(brand_id)
        .filter(user_id__in=users.values("pk"))
        .values("user_id")
        .distinct()
        .count()
    )
    return {
        "users": total,
        "buyers": buyers,
        "referrals": refs.count(),
        "purchase_conversion_percent": round(100 * buyers / total, 2) if total else 0,
        "referrals_per_user": round(refs.count() / total, 2) if total else 0,
    }
