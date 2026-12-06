"""Renew existing Connectix accounts without creating remote clients."""

from django.db import transaction

from apps.orders.models import Order
from apps.subscriptions.models import (
    ProviderRemoteSubscription, Subscription, SubscriptionPlan, SubscriptionPlanAddition,
)
from apps.vpn_providers.models import VPNProvider
from apps.vpn_providers.services.capabilities import capabilities_for


RENEWAL_UNAVAILABLE = "تمدید این اشتراک در حال حاضر امکان‌پذیر نیست. با پشتیبانی تماس بگیرید."


class RenewalUnavailable(ValueError):
    pass


def is_renewal_order(order):
    return order.order_type == "renewal" or (order.notes or "").startswith(
        "Renewal/re-purchase requested from subscription "
    )


def validate_renewal_order(order):
    """Fail closed for legacy payments and malformed renewal links."""
    addition = SubscriptionPlanAddition.objects.select_related("subscription", "provider").filter(order=order).first()
    if not addition:
        raise RenewalUnavailable(RENEWAL_UNAVAILABLE)
    sub = addition.subscription
    if (
        order.order_type != Order.OrderType.RENEWAL
        or sub.brand_id != order.brand_id or sub.owner_id != order.user_id
        or addition.provider_id != sub.vpn_provider_id
        or addition.provider.provider_type != VPNProvider.ProviderType.CONNECTIX
        or addition.provider.status != VPNProvider.ProviderStatus.ACTIVE
        or order.plan.brand_id != order.brand_id
        or order.plan.vpn_provider_id != addition.provider_id
        or not addition.remote_client_id or not addition.remote_plan_id
    ):
        raise RenewalUnavailable(RENEWAL_UNAVAILABLE)
    if addition.status != SubscriptionPlanAddition.Status.PENDING:
        raise RenewalUnavailable("این تمدید قبلاً ثبت شده و در حال پردازش است.")
    return addition


@transaction.atomic
def create_renewal_order(*, brand_id, user_id, subscription_id, plan_id, use_wallet_credit):
    """Freeze provider identity and plan mapping before collecting payment."""
    subscription = (
        Subscription.objects.select_for_update(of=("self",))
        .select_related("vpn_provider")
        .filter(pk=subscription_id, brand_id=brand_id, owner_id=user_id)
        .first()
    )
    if not subscription:
        raise RenewalUnavailable("اشتراک یافت نشد.")
    if subscription.is_gift and (not subscription.order_id or not subscription.order.recipient_id):
        raise RenewalUnavailable("این اشتراک هدیه هنوز دریافت نشده است.")
    provider = subscription.vpn_provider
    if not (provider.status == VPNProvider.ProviderStatus.ACTIVE
            and provider.provider_type == VPNProvider.ProviderType.CONNECTIX
            and capabilities_for(provider.provider_type).renew):
        raise RenewalUnavailable(RENEWAL_UNAVAILABLE)
    remote = ProviderRemoteSubscription.objects.filter(
        subscription=subscription, provider=provider
    ).first()
    if not remote or not remote.remote_id:
        raise RenewalUnavailable("ابتدا اشتراک قدیمی را با نام کاربری و رمز عبور ثبت کنید.")
    plan = SubscriptionPlan.objects.select_related("vpn_provider").filter(
        pk=plan_id, brand_id=brand_id, vpn_provider=provider,
        is_active=True, is_visible=True,
    ).first()
    if not plan or not plan.upstream_plan_id or plan.is_trial:
        raise RenewalUnavailable("پلن انتخابی برای این پنل در دسترس نیست.")
    from apps.subscriptions.policy import temporary_duration_blocked
    if temporary_duration_blocked(plan):
        raise RenewalUnavailable("این مدت اشتراک در حال حاضر قابل خرید نیست.")
    unresolved = SubscriptionPlanAddition.objects.select_related("order").filter(
        subscription=subscription,
        status__in=[
            SubscriptionPlanAddition.Status.PENDING,
            SubscriptionPlanAddition.Status.SUBMITTED,
            SubscriptionPlanAddition.Status.NEEDS_REVIEW,
        ],
    ).exclude(order__status__in=[Order.OrderStatus.CANCELLED, Order.OrderStatus.FAILED, Order.OrderStatus.REFUNDED]).order_by("-pk").first()
    if unresolved:
        if (unresolved.status == SubscriptionPlanAddition.Status.PENDING
                and unresolved.order.status in (Order.OrderStatus.PENDING, Order.OrderStatus.AWAITING_PAYMENT)
                and unresolved.order.plan_id == plan.pk
                and unresolved.order.use_wallet_credit == use_wallet_credit):
            return unresolved.order
        raise RenewalUnavailable("برای این اشتراک یک تمدید باز وجود دارد. ابتدا همان سفارش را تعیین تکلیف کنید.")
    order = Order.objects.create(
        brand_id=brand_id, user_id=user_id, plan=plan,
        order_type=Order.OrderType.RENEWAL,
        original_price=plan.price,
        discount_amount=plan.price-plan.discounted_price,
        final_price=plan.discounted_price,
        currency=plan.currency,
        use_wallet_credit=use_wallet_credit,
        status=Order.OrderStatus.PENDING,
    )
    SubscriptionPlanAddition.objects.create(
        order=order, subscription=subscription, provider=provider,
        remote_client_id=remote.remote_id, remote_plan_id=plan.upstream_plan_id,
    )
    if order.final_price <= 0:
        order.status = Order.OrderStatus.PAID
        order.save(update_fields=["status", "updated_at"])
        from apps.subscriptions.tasks import apply_paid_plan_addition
        transaction.on_commit(lambda order_pk=order.pk: apply_paid_plan_addition.delay(order_pk))
    return order
