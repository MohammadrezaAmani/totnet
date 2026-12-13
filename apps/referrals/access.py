"""One source of truth for referral access and earned marketing assets."""

from datetime import timedelta

from django.db.models import Exists, F, Max, OuterRef, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.orders.models import Order, Payment

from .models import Referral, ReferralAccessPolicy

PAID_STATES = (
    Order.OrderStatus.PAID, Order.OrderStatus.PROCESSING, Order.OrderStatus.COMPLETED,
)
PURCHASE_TYPES = (
    Order.OrderType.NEW_SUBSCRIPTION, Order.OrderType.RENEWAL,
    Order.OrderType.UPGRADE, Order.OrderType.GIFT,
)


def activation_message(policy):
    from html import escape
    notice = ('\nدر ماه اول فقط می‌توانید ۴ نفر از دوستان خود را معرفی نمایید (بدون احتساب چالش‌ها). '
              'پس دقت کنید افراد نزدیک و مطمئن خود را وارد این سیستم کنید.')
    body = policy.activation_text or '👥 معرفی دوستان فعال شد.'
    while body and len(escape(body+notice).encode('utf-16-le')) // 2 > 1024:
        body = body[:-1]
    return escape(body+notice)


def paid_purchase_orders(brand_id):
    """Require confirmed funds covering the complete order, not merely a paid flag."""
    return (
        Order.objects.filter(brand_id=brand_id, final_price__gt=0,
                             order_type__in=PURCHASE_TYPES, status__in=PAID_STATES)
        .annotate(
            confirmed_total=Sum(
                "payments__amount",
                filter=Q(payments__status=Payment.PaymentStatus.CONFIRMED),
            ),
            paid_at=Max(
                Coalesce("payments__verified_at", "payments__created_at"),
                filter=Q(payments__status=Payment.PaymentStatus.CONFIRMED),
            ),
        )
        .filter(confirmed_total__gte=F("final_price"), paid_at__isnull=False)
    )


def first_purchase_at(user_id, brand_id):
    from django.db.models import Case, When, DateTimeField
    return (
        paid_purchase_orders(brand_id).filter(
            Q(user_id=user_id) | Q(order_type=Order.OrderType.GIFT,
                recipient_id=user_id, recipient_claimed_at__isnull=False)
        ).annotate(access_purchase_at=Case(
            When(order_type=Order.OrderType.GIFT, recipient_id=user_id,
                 then=F('recipient_claimed_at')),
            default=F('paid_at'),output_field=DateTimeField(),
        )).order_by("access_purchase_at", "pk").values_list("access_purchase_at", flat=True).first()
    )


def access_status(user_id, brand_id, policy=None, at=None):
    """(is_available, available_at); callers must not cache across payments."""
    from apps.brands.models import BrandConfiguration
    config = BrandConfiguration.objects.filter(brand_id=brand_id).first()
    if config and (config.migration_mode or not config.referral_system_enabled):
        return False, None
    policy = policy or ReferralAccessPolicy.objects.filter(brand_id=brand_id).first()
    if policy is not None and not policy.is_active:
        return True, None
    paid_at = first_purchase_at(user_id, brand_id)
    if paid_at is None:
        from apps.subscriptions.models import Subscription
        imported = Subscription.objects.filter(owner_id=user_id,brand_id=brand_id,imported_at__isnull=False,status="active").order_by("imported_at").first()
        if imported:
            return True, None
        return False, None
    delay = policy.delay_hours if policy else 24
    available_at = paid_at + timedelta(hours=delay)
    return (at or timezone.now()) >= available_at, available_at


def successful_referrals_queryset(user_id, brand_id):
    """Distinct paid referrals or reviewed, active legacy introductions."""
    purchases = paid_purchase_orders(brand_id).filter(
        Q(user_id=OuterRef("referee_id"), paid_at__gte=OuterRef("created_at"))
        | Q(order_type=Order.OrderType.GIFT, recipient_id=OuterRef("referee_id"),
            recipient_claimed_at__isnull=False, gift_voucher__new_member_at_claim=True),
    )
    from apps.support.models import SupportTicket
    accepted_legacy=SupportTicket.objects.filter(brand_id=brand_id,customer_id=OuterRef("referrer_id"),
        legacy_referral_target_id=OuterRef("referee_id"),legacy_referral_applied_at__isnull=False)
    return (
        Referral.objects.filter(brand_id=brand_id, referrer_id=user_id)
        .exclude(status=Referral.ReferralStatus.REJECTED)
        .alias(has_purchase=Exists(purchases),has_legacy=Exists(accepted_legacy))
        .filter(Q(has_purchase=True)|Q(has_legacy=True))
    )


def successful_referral_count(user_id, brand_id):
    return successful_referrals_queryset(user_id, brand_id).count()


def reconcile_referral_access_and_materials(*, limit=250):
    """Reconcile delayed access and durable earned-content grants."""
    from html import escape
    from django.db import transaction
    from apps.brands.models import Brand, BrandConfiguration
    from .models import MarketingMaterial, MarketingUnlock
    from .tasks import _queue_once

    now = timezone.now()
    queued = 0
    for brand in Brand.objects.filter(status=Brand.BrandStatus.ACTIVE).iterator():
        config = BrandConfiguration.objects.filter(brand=brand).first()
        if config and (config.migration_mode or not config.referral_system_enabled):
            continue
        policy, _ = ReferralAccessPolicy.objects.get_or_create(brand=brand)
        materials = list(MarketingMaterial.objects.filter(
            brand=brand, is_active=True, unlock_referrals__gt=0,
        ).order_by("unlock_referrals", "pk"))
        if not policy.is_active and not materials:
            continue
        from apps.accounts.models import User
        for user in User.objects.filter(brand=brand,is_active=True,telegram_id__isnull=False).exclude(telegram_id=0).iterator(chunk_size=200):
            allowed,_ = access_status(user.pk,brand.pk,policy=policy,at=now)
            if not allowed:
                continue
            if (policy.activation_media or {}).get("kind") == "video":
                if _queue_once(
                    user=user, brand_id=brand.pk, notification_type="custom",
                    dedupe_key=f"referral-access:{brand.pk}:{user.pk}",
                    text=activation_message(policy),
                    media_payload=policy.activation_media or None,
                    buttons_data=[[{"text":"👥 معرفی دوستان","callback_data":"referral_system"}]],
                    metadata={"event":"referral_access_unlocked"}):
                    queued += 1
            if not materials:
                if queued >= limit:
                    return queued
                continue
            progress = successful_referral_count(user.pk, brand.pk)
            for item in materials:
                if item.unlock_referrals > progress:
                    break
                with transaction.atomic():
                    _, created = MarketingUnlock.objects.get_or_create(
                        user=user, brand=brand, material=item,
                    )
                    if not created:
                        continue
                    if item.notify_on_unlock:
                        _queue_once(
                            user=user, brand_id=brand.pk,
                            notification_type="custom", dedupe_key=f"marketing-unlock:{brand.pk}:{user.pk}:{item.pk}",
                            text=(f"🎁 <b>{escape(item.name)}</b> برای شما باز شد.\\n"
                                  "از بخش کارت های معرفی من می‌توانید دوباره دریافتش کنید."),
                            media_payload=item.telegram_payload,
                            buttons_data=[[{"text": "🧰 کارت های معرفی من", "callback_data": "referral_materials"}]],
                            metadata={"event": "marketing_content_unlocked", "material_id": item.pk},
                        )
                        queued += 1
            if queued >= limit:
                return queued
    return queued
