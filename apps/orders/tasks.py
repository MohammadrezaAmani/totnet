"""Scheduled deletion of transactional Telegram messages."""

import logging

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from asgiref.sync import async_to_sync
from celery import shared_task
from django.conf import settings

from apps.brands.models import Brand

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=3, default_retry_delay=20)
def delete_transient_payment_message(
    self, *, brand_id: int, chat_id: int, message_id: int
):
    token = (
        Brand.objects.filter(pk=brand_id).values_list("bot_token", flat=True).first()
    )
    if not token:
        return False

    async def remove():
        bot = Bot(token=token, session=AiohttpSession(proxy=settings.SOCKS5_PROXY))
        try:
            return await bot.delete_message(chat_id=chat_id, message_id=message_id)
        finally:
            await bot.session.close()

    try:
        return bool(async_to_sync(remove)())
    except TelegramBadRequest, TelegramForbiddenError:
        return False
    except Exception as exc:
        logger.warning(
            "Transient payment message deletion failed for brand %s", brand_id
        )
        raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=5, default_retry_delay=60)
def delete_confirmed_admin_receipts(self, payment_id: int):
    """Remove Telegram receipt copies after confirmation; preserve DB sale/payment."""
    from django.utils import timezone

    from apps.orders.models import AdminReceiptMessage, Payment

    payment = Payment.objects.select_related("brand").filter(pk=payment_id).first()
    if not payment or payment.status not in {
        Payment.PaymentStatus.CONFIRMED,
        Payment.PaymentStatus.FAILED,
    }:
        return 0

    token = payment.brand.bot_token
    if not token:
        return 0

    async def remove(chat_id, message_id):
        bot = Bot(token=token, session=AiohttpSession(proxy=settings.SOCKS5_PROXY))
        try:
            return await bot.delete_message(chat_id=chat_id, message_id=message_id)
        finally:
            await bot.session.close()

    deleted = 0
    transient_error = None
    for receipt in AdminReceiptMessage.objects.filter(
        payment=payment, deleted_at__isnull=True
    ):
        try:
            async_to_sync(remove)(receipt.chat_id, receipt.message_id)
        except TelegramBadRequest as exc:
            # Telegram forbids deleting some older messages; retain as undeleted
            # for audit, never treat these as a successful deletion.
            logger.warning("Cannot delete admin receipt %s: %s", receipt.pk, exc)
        except TelegramForbiddenError as exc:
            logger.warning(
                "No permission to delete admin receipt %s: %s", receipt.pk, exc
            )
        except Exception as exc:
            transient_error = exc
            logger.exception("Telegram delete failed for admin receipt %s", receipt.pk)
        else:
            receipt.deleted_at = timezone.now()
            receipt.save(update_fields=["deleted_at"])
            deleted += 1
    if transient_error:
        raise self.retry(exc=transient_error)
    return deleted


@shared_task
def recover_confirmed_admin_receipt_deletions():
    """Recover deletion work even if the first queue attempt was lost."""
    from datetime import timedelta

    from django.utils import timezone

    from apps.orders.models import AdminReceiptMessage, Payment

    ids = (
        AdminReceiptMessage.objects.filter(
            deleted_at__isnull=True,
            created_at__gte=timezone.now() - timedelta(hours=47),
            payment__status__in=[
                Payment.PaymentStatus.CONFIRMED,
                Payment.PaymentStatus.FAILED,
            ],
        )
        .values_list("payment_id", flat=True)
        .distinct()[:100]
    )
    count = 0
    for payment_id in ids:
        try:
            delete_confirmed_admin_receipts.delay(payment_id)
            count += 1
        except Exception:
            logger.exception(
                "Could not enqueue deletion recovery for payment %s", payment_id
            )
    return count


@shared_task
def remind_unclaimed_paid_gifts(limit: int = 200):
    """Once-only reminder for paid links 24h after issue, if unclaimed."""
    from datetime import timedelta

    from django.utils import timezone

    from apps.orders.checkout_links import paid_gift_link
    from apps.orders.models import GiftVoucher
    from apps.referrals.tasks import _queue_once

    cutoff = timezone.now() - timedelta(hours=24)
    vouchers = (
        GiftVoucher.objects.filter(
            created_at__lte=cutoff,
            expires_at__gt=timezone.now(),
            claimed_by__isnull=True,
            order__recipient__isnull=True,
            order__brand__status="active",
        )
        .select_related("order", "order__user", "order__brand")
        .order_by("created_at")[:limit]
    )
    queued = 0
    for voucher in vouchers:
        url = paid_gift_link(voucher)
        if url and _queue_once(
            user=voucher.order.user,
            brand_id=voucher.order.brand_id,
            notification_type="custom",
            dedupe_key=f"gift-unclaimed-reminder:{voucher.pk}",
            text=(
                "⏰ ۲۴ ساعت از آماده‌شدن لینک اشتراک خرید برای دیگران گذشت. "
                "کاربر نهایی هنوز وارد ربات نشده است.\n"
                "لطفاً لینک را برای او ارسال کنید:\n" + url
            ),
            metadata={
                "gift_voucher_id": voucher.pk,
                "event": "gift_unclaimed_reminder",
            },
        ):
            queued += 1
    return queued
