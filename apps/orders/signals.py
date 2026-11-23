import logging

from django.db import transaction
from django.db.models import Sum
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone

from apps.orders.models import Order, Payment, Wallet, WalletTransaction
from apps.subscriptions.models import Subscription
from apps.vpn_providers.models import VPNProvider
from utils.message import broadcast_message

logger = logging.getLogger(__name__)


def _apply_payment_wallet_delta(instance, *, delta, transaction_type, key, description):
    """Apply one payment-driven wallet change once, protected by a row lock."""
    if not instance.wallet_id:
        return
    with transaction.atomic():
        wallet = Wallet.objects.select_for_update().get(pk=instance.wallet_id)
        if WalletTransaction.objects.filter(idempotency_key=key).exists():
            return
        balance_before = wallet.balance
        WalletTransaction.objects.create(
            wallet=wallet,
            transaction_type=transaction_type,
            amount=delta,
            balance_before=balance_before,
            balance_after=wallet.balance,
            reference_id=str(instance.payment_id),
            idempotency_key=key,
            description=description,
        )


# ---------------------------------------------------------------------
# Wallet Transactions
# ---------------------------------------------------------------------


@receiver(pre_save, sender=WalletTransaction)
def wallet_transaction_pre_save(sender, instance, **kwargs):
    """
    Fill balance_before / balance_after automatically if not provided.
    """

    if instance.pk:
        return

    wallet = instance.wallet

    if instance.balance_before is None:
        instance.balance_before = wallet.balance

    if instance.transaction_type in (
        WalletTransaction.TransactionType.DEPOSIT,
        WalletTransaction.TransactionType.REFUND,
        WalletTransaction.TransactionType.BONUS,
        WalletTransaction.TransactionType.REFERRAL_REWARD,
        WalletTransaction.TransactionType.ADMIN_ADJUSTMENT,
    ):
        instance.balance_after = wallet.balance + instance.amount

    elif instance.transaction_type in (
        WalletTransaction.TransactionType.WITHDRAWAL,
        WalletTransaction.TransactionType.PAYMENT,
    ):
        instance.balance_after = wallet.balance - instance.amount


@receiver(post_save, sender=WalletTransaction)
def wallet_transaction_created(sender, instance, created, **kwargs):
    """
    Synchronize wallet balance with transaction.
    """

    if not created:
        return

    wallet = instance.wallet

    with transaction.atomic():
        wallet.balance = instance.balance_after
        wallet.save(update_fields=["balance", "updated_at"])

    logger.info(
        "Wallet %s updated. Balance=%s",
        wallet.pk,
        wallet.balance,
    )


@receiver(post_delete, sender=WalletTransaction)
def wallet_transaction_deleted(sender, instance, **kwargs):
    """
    Rollback wallet balance if transaction is deleted.
    """

    # The wallet itself can be removed by an admin's full cascade delete.
    # In that case there is no balance left to restore.
    wallet = Wallet.objects.filter(pk=instance.wallet_id).first()
    if wallet is None:
        return

    wallet.balance = instance.balance_before
    wallet.save(update_fields=["balance", "updated_at"])

    logger.warning(
        "Wallet transaction %s deleted. Wallet restored.",
        instance.pk,
    )


# ---------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------


@receiver(pre_save, sender=Payment)
def payment_pre_save(sender, instance, **kwargs):
    """
    Store previous status.
    """

    if not instance.pk:
        instance._previous_status = None
        return

    try:
        old = Payment.objects.get(pk=instance.pk)
        instance._previous_status = old.status
    except Payment.DoesNotExist:
        instance._previous_status = None


@receiver(post_save, sender=Payment)
def payment_post_save(sender, instance, created, **kwargs):
    """
    React to payment state changes.
    """

    previous = getattr(instance, "_previous_status", None)

    if not created and previous == instance.status:
        return

    if instance.status == Payment.PaymentStatus.FAILED:

        def cleanup_rejected_receipts(payment_id=instance.pk):
            try:
                from apps.orders.tasks import delete_confirmed_admin_receipts

                delete_confirmed_admin_receipts.delay(payment_id)
            except Exception:
                logger.exception(
                    "Could not queue rejected receipt cleanup for %s", payment_id
                )

        transaction.on_commit(cleanup_rejected_receipts)

    # ---------------------------------------------------------------
    # Payment Confirmed
    # ---------------------------------------------------------------
    if instance.status == Payment.PaymentStatus.CONFIRMED:
        from apps.referrals.models import UserChallenge

        if UserChallenge.objects.filter(entry_payment_id=instance.pk).exists():
            from apps.referrals.gamification import activate_challenge_from_payment

            activate_challenge_from_payment(payment_id=instance.pk)

        # Includes approvals via Telegram, Django Admin and other verified paths.
        # Never delete before the payment status has committed successfully.
        def cleanup_admin_receipts(payment_id=instance.pk):
            try:
                from apps.orders.tasks import delete_confirmed_admin_receipts

                delete_confirmed_admin_receipts.delay(payment_id)
            except Exception:
                logger.exception(
                    "Could not enqueue receipt cleanup for payment %s", payment_id
                )

        transaction.on_commit(cleanup_admin_receipts)

        def notify_channel(payment_id=instance.pk):
            try:
                from apps.bot.operational import queue_confirmed_payment_event

                queue_confirmed_payment_event(payment_id=payment_id)
            except Exception:
                logger.exception("Could not queue channel payment event %s", payment_id)

        transaction.on_commit(notify_channel)
        if instance.order:
            order = instance.order
            confirmed_total = (
                Payment.objects.filter(
                    order=order, status=Payment.PaymentStatus.CONFIRMED
                ).aggregate(total=Sum("amount"))["total"]
                or 0
            )
            if confirmed_total < order.final_price:
                if order.status != Order.OrderStatus.AWAITING_PAYMENT:
                    order.status = Order.OrderStatus.AWAITING_PAYMENT
                    order.save(update_fields=["status", "updated_at"])
            else:
                if order.status != Order.OrderStatus.PAID:
                    order.status = Order.OrderStatus.PAID
                    order.save(update_fields=["status", "updated_at"])

                from apps.orders.renewal import is_renewal_order

                if is_renewal_order(order):
                    order.admin_notes = "Paid renewal requires manual provider review; do not create a new account."
                    order.save(update_fields=["admin_notes", "updated_at"])
                    from apps.bot.operational import queue_operational_event

                    queue_operational_event(
                        brand_id=order.brand_id,
                        dedupe_key=f"renewal-review:{order.pk}",
                        text=f"⚠️ تمدید نیازمند بررسی: {order.order_number}",
                    )
                    return

                # A paid gift without a recipient becomes a redeemable link,
                # never a provider account owned by its purchaser.
                if (
                    order.order_type == Order.OrderType.GIFT
                    and order.recipient_id is None
                ):
                    from apps.orders.checkout_links import issue_paid_gift

                    voucher = issue_paid_gift(order_id=order.pk)
                    if not voucher:
                        logger.error("Paid gift %s could not issue a voucher", order.pk)
                    provider = (
                        order.plan.vpn_provider
                        if order.plan.vpn_provider_id
                        else VPNProvider.objects.filter(
                            brand=order.brand,
                            status=VPNProvider.ProviderStatus.ACTIVE,
                            is_default=True,
                        ).first()
                    )
                    if (
                        provider
                        and provider.brand_id == order.brand_id
                        and provider.status == VPNProvider.ProviderStatus.ACTIVE
                    ):
                        subscription, _ = Subscription.objects.get_or_create(
                            order=order,
                            defaults={
                                "brand": order.brand,
                                "user": order.user,
                                "owner": order.user,
                                "plan": order.plan,
                                "vpn_provider": provider,
                                "is_gift": True,
                                "display_name": f"{(order.user.full_name or order.user.username)[:33]}_others"[
                                    :40
                                ],
                                "status": Subscription.SubscriptionStatus.PENDING,
                                "starts_at": timezone.now(),
                                "traffic_limit_gb": order.plan.traffic_limit_gb,
                            },
                        )
                        transaction.on_commit(
                            lambda subscription_pk=subscription.pk: (
                                _enqueue_order_provisioning(subscription_pk)
                            )
                        )
                    else:
                        logger.error(
                            "Paid gift %s has no active VPN provider", order.pk
                        )
                    from apps.referrals.services import snapshot_gift_reward

                    snapshot_gift_reward(order_id=order.pk)
                    transaction.on_commit(
                        lambda payment_id=instance.payment_id: _enqueue_referral_reward(
                            payment_id
                        )
                    )
                    return

                provider = None
                if order.plan.vpn_provider_id:
                    provider = VPNProvider.objects.filter(
                        pk=order.plan.vpn_provider_id,
                        brand=order.brand,
                        status=VPNProvider.ProviderStatus.ACTIVE,
                    ).first()
                else:
                    provider = VPNProvider.objects.filter(
                        brand=order.brand,
                        status=VPNProvider.ProviderStatus.ACTIVE,
                        is_default=True,
                    ).first()
                if provider:
                    subscription, _ = Subscription.objects.get_or_create(
                        order=order,
                        defaults={
                            "brand": order.brand,
                            "user": order.user,
                            "plan": order.plan,
                            "vpn_provider": provider,
                            "owner": order.recipient or order.user,
                            "is_gift": order.order_type == Order.OrderType.GIFT,
                            "status": Subscription.SubscriptionStatus.PENDING,
                            "starts_at": timezone.now(),
                            "traffic_limit_gb": order.plan.traffic_limit_gb,
                        },
                    )
                    transaction.on_commit(
                        lambda subscription_id=subscription.pk: (
                            _enqueue_order_provisioning(subscription_id)
                        )
                    )
                else:
                    logger.error(
                        "Payment %s confirmed for order %s, but brand %s has no active provider",
                        instance.pk,
                        order.pk,
                        order.brand_id,
                    )
                if provider:
                    transaction.on_commit(
                        lambda brand_id=instance.brand_id, telegram_id=instance.user.telegram_id: (
                            broadcast_message(
                                brand_id=brand_id,
                                user_ids=[telegram_id],
                                text="پرداخت شما تأیید شد و سفارش برای فعال‌سازی اشتراک ثبت شد.",
                                delete_after_seconds=60,
                            )
                        )
                    )
                if order.order_type == Order.OrderType.GIFT:
                    from apps.referrals.services import snapshot_gift_reward

                    snapshot_gift_reward(order_id=order.pk)
                # Referral rewards run outside the payment transaction. The task is
                # idempotent and a periodic recovery task covers enqueue failures.
                transaction.on_commit(
                    lambda payment_id=instance.payment_id: _enqueue_referral_reward(
                        payment_id
                    )
                )
        if instance.wallet_id and not instance.order_id:
            _apply_payment_wallet_delta(
                instance,
                delta=instance.amount,
                transaction_type=WalletTransaction.TransactionType.DEPOSIT,
                key=f"payment:{instance.payment_id}:confirmed-credit",
                description="Wallet top-up confirmed",
            )
            transaction.on_commit(
                lambda brand_id=instance.brand_id, telegram_id=instance.user.telegram_id: (
                    broadcast_message(
                        brand_id=brand_id,
                        user_ids=[telegram_id],
                        text="پرداختی کیف پول شما تایید شد.",
                        delete_after_seconds=60,
                    )
                )
            )

    # ---------------------------------------------------------------
    # Payment Failed
    # ---------------------------------------------------------------
    elif instance.status == Payment.PaymentStatus.FAILED:
        if instance.order:
            confirmed_total = (
                Payment.objects.filter(
                    order=instance.order, status=Payment.PaymentStatus.CONFIRMED
                ).aggregate(total=Sum("amount"))["total"]
                or 0
            )
            instance.order.status = (
                Order.OrderStatus.AWAITING_PAYMENT
                if confirmed_total > 0
                else Order.OrderStatus.FAILED
            )
            instance.order.save(update_fields=["status", "updated_at"])

        transaction.on_commit(
            lambda brand_id=instance.brand_id, telegram_id=instance.user.telegram_id: (
                broadcast_message(
                    brand_id=brand_id,
                    user_ids=[telegram_id],
                    text="پرداخت شما تأیید نشد.",
                )
            )
        )

    # ---------------------------------------------------------------
    # Payment Cancelled
    # ---------------------------------------------------------------
    elif instance.status == Payment.PaymentStatus.CANCELLED:
        if instance.order:
            confirmed_total = (
                Payment.objects.filter(
                    order=instance.order, status=Payment.PaymentStatus.CONFIRMED
                ).aggregate(total=Sum("amount"))["total"]
                or 0
            )
            instance.order.status = (
                Order.OrderStatus.AWAITING_PAYMENT
                if confirmed_total > 0
                else Order.OrderStatus.CANCELLED
            )
            instance.order.save(update_fields=["status", "updated_at"])

    # ---------------------------------------------------------------
    # Payment Refunded
    # ---------------------------------------------------------------
    elif instance.status == Payment.PaymentStatus.REFUNDED:
        if instance.order:
            instance.order.status = Order.OrderStatus.REFUNDED
            instance.order.save(update_fields=["status", "updated_at"])

        if instance.wallet:
            _apply_payment_wallet_delta(
                instance,
                delta=(instance.amount if instance.order_id else -instance.amount),
                transaction_type=WalletTransaction.TransactionType.REFUND,
                key=f"payment:{instance.payment_id}:refunded-wallet-delta",
                description=f"Refund/reversal for payment {instance.payment_id}",
            )


def _enqueue_referral_reward(payment_id):
    from apps.referrals.tasks import process_referral_reward

    process_referral_reward.delay(str(payment_id))


def _enqueue_order_provisioning(subscription_id):
    from apps.subscriptions.tasks import provision_paid_order

    try:
        order_id = Subscription.objects.values_list("order_id", flat=True).get(
            pk=subscription_id
        )
        provision_paid_order.delay(order_id)
    except Exception as exc:
        logger.error(
            "Could not queue provisioning for order %s (%s)",
            order_id,
            type(exc).__name__,
        )


# ---------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------


@receiver(pre_save, sender=Order)
def order_pre_save(sender, instance, **kwargs):

    if not instance.pk:
        instance._previous_status = None
        return

    try:
        old = Order.objects.get(pk=instance.pk)
        instance._previous_status = old.status
    except Order.DoesNotExist:
        instance._previous_status = None


@receiver(post_save, sender=Order)
def order_completed_post_save(sender, instance, created, **kwargs):
    """Provision completed orders only when free or backed by confirmed payment."""
    previous = getattr(instance, "_previous_status", None)
    if created or previous == instance.status:
        return
    if instance.status != Order.OrderStatus.COMPLETED:
        return

    confirmed_total = (
        Payment.objects.filter(
            order=instance, status=Payment.PaymentStatus.CONFIRMED
        ).aggregate(total=Sum("amount"))["total"]
        or 0
    )
    if instance.final_price > confirmed_total:
        logger.warning(
            "Completed order %s is not fully paid; provisioning was not started",
            instance.pk,
        )
        return

    from apps.orders.renewal import is_renewal_order

    if is_renewal_order(instance):
        return
    if instance.order_type == Order.OrderType.GIFT and not instance.recipient_id:
        # An unclaimed gift must NEVER be provisioned under the purchaser's ID.
        return

    subscription = Subscription.objects.filter(order=instance).first()
    if subscription and subscription.status == Subscription.SubscriptionStatus.ACTIVE:
        return

    provider = None
    if instance.plan.vpn_provider_id:
        provider = VPNProvider.objects.filter(
            pk=instance.plan.vpn_provider_id,
            brand=instance.brand,
            status=VPNProvider.ProviderStatus.ACTIVE,
        ).first()
    if provider is None:
        provider = VPNProvider.objects.filter(
            brand=instance.brand,
            status=VPNProvider.ProviderStatus.ACTIVE,
            is_default=True,
        ).first()
    if provider is None:
        logger.error(
            "Completed order %s has no active provider; provisioning was not started",
            instance.pk,
        )
        return

    subscription, _ = Subscription.objects.get_or_create(
        order=instance,
        defaults={
            "brand": instance.brand,
            "user": instance.user,
            "plan": instance.plan,
            "vpn_provider": provider,
            "owner": instance.recipient or instance.user,
            "status": Subscription.SubscriptionStatus.PENDING,
            "starts_at": timezone.now(),
            "traffic_limit_gb": instance.plan.traffic_limit_gb,
        },
    )
    # Completion in the order admin records approval. The service sets it back
    # to completed after the provider account has actually activated.
    Order.objects.filter(pk=instance.pk).update(
        status=Order.OrderStatus.PAID, updated_at=timezone.now()
    )
    transaction.on_commit(
        lambda subscription_id=subscription.pk: _enqueue_order_provisioning(
            subscription_id
        )
    )


# @receiver(post_save, sender=Order)
# def order_post_save(sender, instance, created, **kwargs):

#     previous = getattr(instance, "_previous_status", None)

#     if created:
#         return

#     if previous == instance.status:
#         return

#     messages = {
#         Order.OrderStatus.AWAITING_PAYMENT: "Awaiting payment.",
#         Order.OrderStatus.PAID: "Payment received.",
#         Order.OrderStatus.PROCESSING: "Order is processing.",
#         Order.OrderStatus.COMPLETED: "Order completed.",
#         Order.OrderStatus.CANCELLED: "Order cancelled.",
#         Order.OrderStatus.REFUNDED: "Order refunded.",
#         Order.OrderStatus.FAILED: "Order failed.",
#     }

#     if instance.status in messages:
#         broadcast_message(
#             brand_id=instance.brand_id,
#             user_ids=[instance.user.telegram_id],
#             text=messages[instance.status],
#         )
