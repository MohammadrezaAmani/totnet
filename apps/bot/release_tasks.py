"""Maintenance jobs with persistent records instead of countdown-only scheduling."""

import logging
from datetime import timedelta
from asgiref.sync import async_to_sync
from celery import shared_task
from django.utils import timezone
from .models import OperationalNotice

logger = logging.getLogger(__name__)


@shared_task
def delete_operational_notices(limit=100):
    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.exceptions import TelegramBadRequest
    from django.conf import settings

    count = 0
    due = OperationalNotice.objects.filter(
        deleted_at__isnull=True,
        sent_at__lte=timezone.now() - timedelta(hours=47),
        telegram_message_id__isnull=False,
    ).select_related("brand")
    for notice in due.order_by("sent_at")[:limit]:
        if not notice.telegram_chat_id:
            continue

        async def remove():
            bot = Bot(
                notice.brand.bot_token,
                session=AiohttpSession(proxy=settings.SOCKS5_PROXY),
            )
            try:
                await bot.delete_message(
                    chat_id=notice.telegram_chat_id,
                    message_id=notice.telegram_message_id,
                )
            except TelegramBadRequest as exc:
                if "message to delete not found" not in str(exc).lower():
                    raise
            finally:
                await bot.session.close()

        try:
            async_to_sync(remove)()
        except Exception as exc:
            logger.warning(
                "Operations deletion failed id=%s error=%s",
                notice.pk,
                type(exc).__name__,
            )
            continue
        OperationalNotice.objects.filter(pk=notice.pk).update(deleted_at=timezone.now())
        count += 1
    return count


@shared_task
def recover_paid_orders(limit=100):
    from apps.orders.models import Order
    from apps.subscriptions.tasks import provision_paid_order

    ids = list(
        Order.objects.filter(
            status__in=("paid", "processing"),
            order_type__in=("new_subscription", "gift", "reward_redemption"),
        )
        .order_by("pk")
        .values_list("pk", flat=True)[:limit]
    )
    for pk in ids:
        provision_paid_order.delay(pk)
        Order.objects.filter(pk=pk).update(updated_at=timezone.now())
    return len(ids)


@shared_task
def refresh_reports():
    from apps.brands.models import Brand, BrandConfiguration
    from .reporting import refresh_segments, financial_summary
    from .operational import queue_operational_event
    from zoneinfo import ZoneInfo
    from datetime import datetime, time

    for brand in Brand.objects.filter(status="active"):
        refresh_segments(brand.pk)
        config = BrandConfiguration.objects.filter(brand=brand).first()
        if not config or not config.daily_reports_enabled:
            continue
        zone = ZoneInfo(brand.timezone)
        today = timezone.localtime(timezone.now(), zone).date()
        day = today - timedelta(days=1)
        begin = datetime.combine(day, time.min, tzinfo=zone)
        end = datetime.combine(today, time.min, tzinfo=zone)
        summary = financial_summary(brand.pk, begin, end)
        text = f"📊 گزارش روزانه {day}\n"
        from apps.accounts.models import User
        from apps.referrals.models import Referral

        text += f"کاربران جدید: {User.objects.filter(brand=brand,created_at__gte=begin,created_at__lt=end).count()}\n"
        text += f"معرفی جدید: {Referral.objects.filter(brand=brand,created_at__gte=begin,created_at__lt=end).count()}\n"
        for row in summary:
            text += f"{row['currency']}: {row['orders']} سفارش؛ فروش {row['sales']}؛ تخفیف {row['discounts']}؛ هزینه ثبت‌شده {row['cost']}\n"
        queue_operational_event(
            brand_id=brand.pk, dedupe_key=f"daily:{brand.pk}:{day}", text=text
        )
