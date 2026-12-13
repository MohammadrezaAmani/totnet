"""Retryable referral rewards and scheduled gamification notifications."""

import logging
import math
from datetime import timedelta
from decimal import Decimal
from html import escape

from asgiref.sync import async_to_sync
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from celery import shared_task
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import CharField, DecimalField, Exists, F, Max, OuterRef, Q, Sum, Value
from django.db.models.functions import Cast, Concat
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.orders.models import Order, Payment
from apps.orders.services import WalletOperationError
from apps.subscriptions.models import Subscription

from .gamification import ChallengeError, settle_challenge
from .models import (
    ChallengeProgram,
    ChallengeBroadcast,
    GamificationNotification,
    Referral,
    ReferralProgram,
    ReferralReward,
    UserChallenge,
)
from .services import RewardConfigurationError, award_level_one_referral_for_payment

logger = logging.getLogger(__name__)


def _publish_notification(notification_id):
    try:
        deliver_gamification_notification.delay(notification_id)
    except Exception as exc:
        logger.warning(
            "Notification %s enqueue failed (%s)", notification_id, type(exc).__name__
        )


def _mirror_inbox(notification,payload):
    # A secondary inbox write must not roll back a successful Telegram delivery.
    try:
        with transaction.atomic():
            from apps.bot.inbox import mirror_notification
            mirror_notification(notification,payload)
    except Exception as exc:
        logger.warning('Notification %s inbox copy failed (%s)',notification.pk,type(exc).__name__)


def _queue_delivery(notification):
    metadata = dict(notification.metadata or {})
    if notification.rule_id and not notification.rule.is_active:
        return False
    if notification.sent_at or metadata.get("delivery_abandoned"):
        return False
    queued_at = parse_datetime(str(metadata.get("delivery_queued_at", "")))
    if (
        queued_at
        and timezone.is_aware(queued_at)
        and queued_at > timezone.now() - timedelta(minutes=5)
    ):
        return False
    metadata["delivery_queued_at"] = timezone.now().isoformat()
    notification.metadata = metadata
    notification.save(update_fields=["metadata"])
    transaction.on_commit(lambda: _publish_notification(notification.pk))
    return True


@shared_task(
    bind=True,
    max_retries=5,
    default_retry_delay=60,
    acks_late=True,
    reject_on_worker_lost=True,
)
def deliver_gamification_notification(self, notification_id):
    """Mark a durable notification sent only after Telegram accepts it."""
    try:
        with transaction.atomic():
            notification = (
                GamificationNotification.objects.select_for_update(of=("self",))
                .select_related("user", "brand")
                .get(pk=notification_id)
            )
            metadata = dict(notification.metadata or {})
            if notification.sent_at or metadata.get("delivery_abandoned"):
                return False
            if metadata.get('inbox_message_id'):
                from apps.bot.inbox_models import InboxMessage
                from apps.bot.inbox import message_available
                item=InboxMessage.objects.filter(pk=metadata['inbox_message_id'],user_id=notification.user_id,
                    brand_id=notification.brand_id).select_related('campaign','notification').first()
                if not item or not message_available(item) or (item.campaign_id and not item.campaign.send_to_chat):
                    metadata['delivery_abandoned']=True
                    notification.metadata=metadata;notification.save(update_fields=['metadata'])
                    return False
            # Retire promotional profile incentives, including jobs queued before upgrade.
            if metadata.get("event") != "purchase_profile_required" and (
                notification.notification_type == "profile_completion"
                or (notification.rule_id and (notification.rule.kind == "profile_completion"
                    or notification.rule.button_action == "complete_profile"))
            ):
                metadata.update(delivery_abandoned=True, abandonment_reason="profile_incentive_retired")
                notification.metadata=metadata
                notification.save(update_fields=["metadata"])
                return False
            # Retired legacy reminder: don't send a 5-day alert in addition to
            # the consolidated 6-day/10% message, even if already queued.
            if notification.notification_type == GamificationNotification.NotificationType.EXPIRY_5D:
                metadata["delivery_abandoned"] = True
                notification.metadata = metadata
                notification.save(update_fields=["metadata"])
                return False
            if notification.notification_type == GamificationNotification.NotificationType.SUBSCRIPTION_LOW:
                from apps.subscriptions.models import Subscription
                from apps.subscriptions.reminders import warning_cycle, warning_reason
                subscription = (
                    Subscription.objects.select_related("vpn_provider", "remote_account")
                    .filter(pk=metadata.get("subscription_id"), owner_id=notification.user_id)
                    .first()
                )
                if (
                    subscription is None
                    or warning_cycle(subscription) != metadata.get("warning_cycle")
                    or warning_reason(subscription) is None
                ):
                    metadata["delivery_abandoned"] = True
                    notification.metadata = metadata
                    notification.save(update_fields=["metadata"])
                    return False
            payload = metadata.get("delivery_payload")
            from apps.accounts.models import UserProfile
            opted_out = UserProfile.objects.filter(user_id=notification.user_id, notification_enabled=False).exists()
            # A purchased gift handover is a transactional fulfillment notice,
            # not opt-in marketing. The buyer must still receive the unique
            # voucher even when promotional notifications are disabled.
            transactional = metadata.get("event") in {"gift_handover", "gift_referral_handover", "gift_unclaimed_reminder", "challenge_started", "challenge_settled", "challenge_pill", "purchase_profile_required", "renewal_completed"}
            if (opted_out and not transactional) or not notification.user.is_active:
                metadata["delivery_abandoned"] = True
                notification.metadata = metadata
                notification.save(update_fields=["metadata"])
                return False
            if notification.rule_id:
                if not notification.rule.is_active:
                    return False
                from .scheduling import audience_users
                if not audience_users(notification.brand_id, notification.rule.audience).filter(pk=notification.user_id).exists():
                    return False
            if metadata.get("event") == "referral_access_unlocked":
                from .access import access_status
                from .models import ReferralAccessPolicy
                policy = ReferralAccessPolicy.objects.filter(brand_id=notification.brand_id).first()
                if policy and not policy.is_active:
                    metadata["delivery_abandoned"] = True
                    notification.metadata = metadata
                    notification.save(update_fields=["metadata"])
                    return False
                allowed, _ = access_status(notification.user_id, notification.brand_id, policy=policy)
                if not allowed:
                    return False
            if metadata.get("event") == "marketing_content_unlocked":
                from .models import MarketingMaterial, MarketingUnlock
                if not MarketingMaterial.objects.filter(
                    pk=metadata.get("material_id"), brand_id=notification.brand_id, is_active=True,
                ).exists() or not MarketingUnlock.objects.filter(
                    user_id=notification.user_id, brand_id=notification.brand_id,
                    material_id=metadata.get("material_id"),
                ).exists():
                    metadata["delivery_abandoned"] = True
                    notification.metadata = metadata
                    notification.save(update_fields=["metadata"])
                    return False
            if metadata.get("event") == "gift_unclaimed_reminder":
                from apps.orders.models import GiftVoucher
                if not GiftVoucher.objects.filter(
                    pk=metadata.get("gift_voucher_id"),
                    claimed_by__isnull=True,
                    order__recipient__isnull=True,
                    expires_at__gt=timezone.now(),
                ).exists():
                    metadata["delivery_abandoned"] = True
                    notification.metadata = metadata
                    notification.save(update_fields=["metadata"])
                    return False
            if notification.notification_type == "challenge_offer":
                from .challenge_policy import challenges_open
                if not challenges_open(notification.brand_id):
                    return False
                challenge_id = metadata.get("challenge_id")
                if challenge_id and not UserChallenge.objects.filter(
                    pk=challenge_id, status=UserChallenge.Status.OFFERED,
                    offer_expires_at__isnull=True, program__is_active=True,
                ).exists():
                    metadata["delivery_abandoned"] = True
                    notification.metadata = metadata
                    notification.save(update_fields=["metadata"])
                    return False
            if metadata.get("event") == "challenge_offer_reminder":
                if not UserChallenge.objects.filter(
                    pk=metadata.get("challenge_id"), status=UserChallenge.Status.OFFERED,
                    offer_expires_at__gt=timezone.now(), program__is_active=True,
                ).exists():
                    metadata["delivery_abandoned"] = True
                    notification.metadata = metadata
                    notification.save(update_fields=["metadata"])
                    return False
            if metadata.get("event") == "challenge_active_reminder":
                challenge = UserChallenge.objects.filter(
                    pk=metadata.get("challenge_id"), status=UserChallenge.Status.ACTIVE,
                    successful_referrals__lt=F("target_referrals"), ends_at__gt=timezone.now(),
                ).first()
                if (not challenge or (metadata.get("phase") == "first" and
                                      challenge.final_reminder_at and challenge.final_reminder_at <= timezone.now())):
                    metadata["delivery_abandoned"] = True
                    notification.metadata = metadata
                    notification.save(update_fields=["metadata"])
                    return False
            if not payload or notification.brand.status != "active":
                return False

            # Store validated transactional/info content before the chat attempt.
            # Initial challenge offers keep their original send-time activation clock.
            if notification.notification_type != GamificationNotification.NotificationType.CHALLENGE_OFFER:
                _mirror_inbox(notification,payload)

            async def send():
                bot = Bot(
                    notification.brand.bot_token,
                    session=AiohttpSession(proxy=settings.SOCKS5_PROXY),
                )
                try:
                    buttons = payload.get("buttons_data")
                    keyboard = (
                        InlineKeyboardMarkup(
                            inline_keyboard=[
                                [InlineKeyboardButton(**button) for button in row]
                                for row in buttons
                            ]
                        )
                        if buttons
                        else None
                    )
                    media = payload.get("media_payload") or {}
                    kind = media.get("kind")
                    if kind == "text":
                        content = escape(media.get("text") or "")
                        rendered = "\n\n".join(filter(None, (payload["text"], content)))
                        if len(rendered.encode("utf-16-le")) // 2 > 4096:
                            rendered = content
                        return await bot.send_message(
                            chat_id=notification.user.telegram_id, text=rendered,
                            reply_markup=keyboard, parse_mode="HTML",
                        )
                    if kind:
                        from apps.support.academy import MEDIA, CAPTIONED
                        if kind not in MEDIA or str(media.get("bot_id")) != str(bot.id):
                            raise ValueError("Telegram media belongs to another bot or is invalid")
                        if not media.get("file_id"):
                            raise ValueError("Telegram media has no file ID")
                        arguments = {kind: media["file_id"], "chat_id": notification.user.telegram_id,
                                     "reply_markup": keyboard}
                        if kind in CAPTIONED:
                            extra = media.get("caption") or ""
                            caption = "\n\n".join(filter(None, (payload["text"], escape(extra))))
                            # Telegram's caption limit counts UTF-16 code units.
                            if len(caption.encode("utf-16-le")) // 2 > 1024:
                                caption = payload["text"]
                            if len(caption.encode("utf-16-le")) // 2 > 1024:
                                raise ValueError("Notification caption exceeds Telegram limit")
                            arguments.update(caption=caption, parse_mode="HTML")
                        return await getattr(bot, f"send_{kind}")(**arguments)
                    return await bot.send_message(
                        chat_id=notification.user.telegram_id,
                        text=payload["text"],
                        reply_markup=keyboard,
                        parse_mode="HTML",
                    )
                finally:
                    await bot.session.close()

            try:
                result = async_to_sync(send)()
            except TelegramForbiddenError:
                metadata["delivery_abandoned"] = True
                notification.metadata = metadata
                notification.save(update_fields=["metadata"])
                return False
            metadata["telegram_message_id"] = result.message_id
            notification.metadata = metadata
            notification.sent_at = timezone.now()
            notification.save(update_fields=["sent_at", "metadata"])
            if notification.notification_type == GamificationNotification.NotificationType.CHALLENGE_OFFER:
                challenge = UserChallenge.objects.select_related("program").filter(
                    pk=metadata.get("challenge_id"), status=UserChallenge.Status.OFFERED,
                    offer_expires_at__isnull=True,
                ).first()
                if challenge:
                    challenge.offered_at = notification.sent_at
                    challenge.offer_expires_at = notification.sent_at + timedelta(
                        hours=challenge.program.offer_valid_hours,
                    )
                    challenge.offer_reminder_at = notification.sent_at + timedelta(
                        hours=challenge.program.offer_reminder_after_hours,
                    )
                    challenge.save(update_fields=["offered_at", "offer_expires_at", "offer_reminder_at", "updated_at"])
            _mirror_inbox(notification,payload)
            return True
    except GamificationNotification.DoesNotExist:
        return False
    except Exception as exc:
        with transaction.atomic():
            failed = GamificationNotification.objects.select_for_update().filter(pk=notification_id).first()
            if failed and not failed.sent_at:
                metadata = dict(failed.metadata or {})
                metadata["delivery_failures"] = int(metadata.get("delivery_failures", 0)) + 1
                metadata["last_error_type"] = type(exc).__name__
                metadata["last_failed_at"] = timezone.now().isoformat()
                failed.metadata = metadata
                failed.save(update_fields=["metadata"])
        delay = max(1, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 60
        raise self.retry(
            exc=RuntimeError(type(exc).__name__), countdown=delay
        ) from None


def _queue_once(
    *,
    user,
    brand_id: int,
    notification_type: str,
    dedupe_key: str,
    text: str,
    buttons_data=None,
    metadata=None,
    rule_id=None,
    media_payload=None,
) -> bool:
    """Publish one Telegram notification with a durable, retryable dedupe marker."""
    if not user.telegram_id:
        return False
    try:
        with transaction.atomic():
            notification, created = (
                GamificationNotification.objects.select_for_update().get_or_create(
                    dedupe_key=dedupe_key,
                    defaults={
                        "user": user,
                        "brand_id": brand_id,
                        "notification_type": notification_type,
                        "metadata": metadata or {},
                        "rule_id": rule_id,
                    },
                )
            )
            if not created and notification.sent_at is not None:
                return False
            if not created and notification_type == GamificationNotification.NotificationType.SUBSCRIPTION_LOW:
                # The earliest detected threshold owns the message. A later
                # threshold must not replace its content while delivery retries.
                return _queue_delivery(notification)

            notification.metadata = {
                **(notification.metadata or {}),
                **(metadata or {}),
                "delivery_payload": {"text": text, "buttons_data": buttons_data,
                                     "media_payload": media_payload},
            }
            return _queue_delivery(notification)
    except IntegrityError:
        # A concurrent create for the same unique dedupe key won. The next beat
        # run can retry if that winner failed before setting sent_at.
        return False



def _confirmed_referral_target(order):
    """The purchaser's inviter, with legacy referred_by fallback (alerts only)."""
    if order.order_type not in (
        Order.OrderType.NEW_SUBSCRIPTION,
        Order.OrderType.RENEWAL,
        Order.OrderType.UPGRADE,
        Order.OrderType.GIFT,
    ):
        return None
    referral = Referral.objects.select_related("referrer").filter(
        brand_id=order.brand_id,
        referee_id=order.user_id,
    ).first()
    if referral:
        if referral.status == Referral.ReferralStatus.REJECTED:
            return None
        user = referral.referrer
    else:
        # Older accounts may only have User.referred_by. Do not create points
        # or a new referral relation as a side effect of notification.
        from apps.accounts.models import User

        inviter_id = User.objects.filter(
            pk=order.user_id, brand_id=order.brand_id
        ).values_list("referred_by_id", flat=True).first()
        user = User.objects.filter(pk=inviter_id, brand_id=order.brand_id).first() if inviter_id else None
    if not user or user.brand_id != order.brand_id or user.pk == order.user_id:
        return None
    return user if user.is_active and user.telegram_id else None


def _claimed_gift_referral_target(order):
    """The gift purchaser, only when a *new* member claims their gift link."""
    if order.order_type != Order.OrderType.GIFT or not order.recipient_id or not order.recipient_claimed_at:
        return None
    from apps.orders.models import GiftVoucher
    from apps.accounts.models import User

    if not GiftVoucher.objects.filter(
        order_id=order.pk, claimed_by_id=order.recipient_id, new_member_at_claim=True
    ).exists():
        return None
    if not Referral.objects.filter(
        brand_id=order.brand_id, referee_id=order.recipient_id,
        referrer_id=order.user_id,
    ).exclude(status=Referral.ReferralStatus.REJECTED).exists():
        return None
    buyer = User.objects.filter(pk=order.user_id, brand_id=order.brand_id).first()
    if not buyer or not buyer.is_active or not buyer.telegram_id:
        return None
    return buyer


def _already_delivered_legacy_reward(order, user_id):
    reward_ids = list(ReferralReward.objects.filter(
        order_id=order.pk, user_id=user_id,
    ).values_list("pk", flat=True))
    return bool(reward_ids) and GamificationNotification.objects.filter(
        dedupe_key__in=[f"referral-reward:{pk}" for pk in reward_ids],
        sent_at__isnull=False,
    ).exists()


def _earned_pill_purchase_message(*, order, referrer):
    """Render the pill alert only for an actually processed point for this order.

    Rank by the time a point entered the ordinary box, including already
    cashed-out points, so delayed delivery reports the original position.
    """
    reward = (
        ReferralReward.objects.filter(
            order_id=order.pk,
            user_id=referrer.pk,
            brand_id=order.brand_id,
            reward_type="normal_point",
            status=ReferralReward.RewardStatus.PROCESSED,
            amount=Decimal("1"),
            # Challenge pills are announced by the challenge-settlement notice.
            # They are not a separate ordinary purchase notification.
            challenge_event__isnull=True,
        )
        .order_by("pk")
        .first()
    )
    if reward is None:
        return None

    placed_at = reward.processed_at or reward.created_at
    awarded_count = (
        ReferralReward.objects.filter(
            user_id=referrer.pk,
            brand_id=order.brand_id,
            reward_type__in=["normal_point", "profile_point"],
            status=ReferralReward.RewardStatus.PROCESSED,
        )
        .annotate(placed_at=Coalesce("processed_at", "created_at"))
        .filter(
            Q(placed_at__lt=placed_at)
            | Q(placed_at=placed_at, pk__lte=reward.pk)
        )
        .count()
    )
    from .gamification import POINTS_PER_PILL

    remaining = (-awarded_count) % POINTS_PER_PILL
    persian_remaining = str(remaining).translate(
        str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
    )
    return (
        "<b>شما یک 💊دریافت کردید</b>"
        "\n\n🦠به واسطه خرید کاربری که با لینک شما عضو شده یک قرص دریافت کردید"
        f"\n\n📦تنها {persian_remaining}قرص دیگر مانده تا نقد شدن کامل یک امتیاز"
    )


def _queue_confirmed_referral_purchase(order):
    """Notify each rightful inviter once per settled order, never on a partial payment.

    Buying a gift counts as a purchase by the buyer. A *separate* notification
    about a newly invited recipient is only sent after the gift is claimed.
    """
    if order.status not in (
        Order.OrderStatus.PAID,
        Order.OrderStatus.PROCESSING,
        Order.OrderStatus.COMPLETED,
    ) or order.final_price <= 0:
        return False
    paid = Payment.objects.filter(
        order_id=order.pk, status=Payment.PaymentStatus.CONFIRMED,
    ).aggregate(total=Sum("amount"))["total"] or Decimal("0")
    if paid < order.final_price:
        return False

    queued = False
    referrer = _confirmed_referral_target(order)
    if referrer and not _already_delivered_legacy_reward(order, referrer.pk):
        text = _earned_pill_purchase_message(order=order, referrer=referrer)
        if text is not None:
            queued = _queue_once(
                user=referrer,
                brand_id=order.brand_id,
                notification_type=GamificationNotification.NotificationType.REFERRAL_PURCHASE,
                dedupe_key=f"referral-purchase:{order.pk}",
                text=text,
                buttons_data=[[{"text": "🏅 امتیازات معرفی", "callback_data": "rewards"}]],
                metadata={"order_id": order.pk, "referee_id": order.user_id},
            ) or queued

    # Gift handover has a dedicated task, which determines reward eligibility
    # before notifying the purchaser. Never send a second generic pill alert.
    return queued



def _queue_gift_transfer_notice(order):
    """Notify the purchaser once the gift is owned by the recipient."""
    if order.order_type != Order.OrderType.GIFT or not order.recipient_id:
        return False
    from apps.orders.models import GiftVoucher
    gift = GiftVoucher.objects.filter(order_id=order.pk, claimed_by_id=order.recipient_id).first()
    if not gift or not Subscription.objects.filter(
        order_id=order.pk, owner_id=order.recipient_id, is_gift=True
    ).exists():
        return False
    reward = ReferralReward.objects.filter(
        order_id=order.pk, user_id=order.user_id,
        reward_type="normal_point", status=ReferralReward.RewardStatus.PROCESSED,
        amount=Decimal("1"),
    ).exists()
    reward_line = (
        "یک 💊 بابت این معرفی موفق دریافت کردید.\n"
        if reward else "امتیاز معرفی برای این ورود ثبت نشده است.\n"
    )
    from apps.accounts.models import User
    buyer = User.objects.filter(pk=order.user_id, brand_id=order.brand_id).first()
    if not buyer:
        return False
    return _queue_once(
        user=buyer,
        brand_id=order.brand_id,
        notification_type=GamificationNotification.NotificationType.REFERRAL_PURCHASE,
        dedupe_key=f"gift-claim-referral:{order.pk}",
        text=(
            "🎁 کاربری که برایش اشتراک خریده بودید با لینک اختصاصی وارد ربات شد؛ لینک اکنون غیرفعال است.\n"
            + reward_line
            + "اشتراک اکنون برای ایشان ثبت شده و از فهرست اشتراک‌های شما حذف شده است."
        ),
        buttons_data=[[{"text": "📱 اشتراک‌های من", "callback_data": "my_subscriptions"}]],
        metadata={"order_id": order.pk, "referee_id": order.recipient_id,
                  "event": "gift_referral_handover"},
    )


@shared_task(bind=True, max_retries=4, default_retry_delay=60)
def notify_gift_transfer(self, order_id: int):
    """Idempotently award an eligible gifted referral then confirm transfer."""
    from apps.orders.models import GiftVoucher
    order = Order.objects.filter(pk=order_id).first()
    if not order or order.order_type != Order.OrderType.GIFT or not order.recipient_id:
        return False
    if GiftVoucher.objects.filter(
        order_id=order.pk, claimed_by_id=order.recipient_id,
        new_member_at_claim=True,
    ).exists():
        from .services import award_level_one_referral_for_payment
        payment_id = (Payment.objects.filter(
            order_id=order.pk, status=Payment.PaymentStatus.CONFIRMED
        ).order_by("-created_at").values_list("payment_id", flat=True).first())
        if payment_id:
            try:
                award_level_one_referral_for_payment(payment_id=str(payment_id))
            except (RewardConfigurationError, ChallengeError, WalletOperationError) as exc:
                if self.request.retries < self.max_retries:
                    raise self.retry(exc=exc)
                logger.warning("Gift %s reward unavailable: %s", order.pk, type(exc).__name__)
    return _queue_gift_transfer_notice(order)



@shared_task
def recover_missing_gift_transfer_notices(limit: int = 200):
    """Recover transfer notices after a worker/broker outage without duplicate sends."""
    from apps.orders.models import GiftVoucher
    since = timezone.now() - timedelta(days=30)
    candidates = (GiftVoucher.objects.filter(
        order__recipient__isnull=False, claimed_at__gte=since,
        order__brand__status="active",
    ).values_list("order_id", "order__recipient_id").order_by("claimed_at")[:limit])
    queued = 0
    for order_pk, recipient_id in candidates:
        if GamificationNotification.objects.filter(
            dedupe_key=f"gift-claim-referral:{order_pk}"
        ).exists():
            continue
        if not Subscription.objects.filter(
            order_id=order_pk, owner_id=recipient_id,
            is_gift=True,
        ).exists():
            continue
        try:
            notify_gift_transfer.delay(order_pk)
            queued += 1
        except Exception:
            logger.exception("Could not enqueue gift transfer recovery for %s", order_pk)
    return queued

def _queue_referral_purchase_for_payment(payment_id: str):
    payment = Payment.objects.select_related("order").filter(payment_id=payment_id).first()
    if not payment or payment.status != Payment.PaymentStatus.CONFIRMED or not payment.order_id:
        return False
    return _queue_confirmed_referral_purchase(payment.order)


@shared_task(bind=True, max_retries=5, default_retry_delay=60)
def process_referral_reward(self, payment_id: str):
    """Process one confirmed purchase and notify its direct referrer once."""
    # Notify after the reward commits. A purchase must not be described as
    # earning a pill if the ledger has no processed pill for that order.
    try:
        result = award_level_one_referral_for_payment(payment_id=payment_id)
    except (RewardConfigurationError, ChallengeError, WalletOperationError) as exc:
        logger.warning("Referral reward deferred for payment %s: %s", payment_id, exc)
        raise self.retry(exc=exc)
    try:
        _queue_referral_purchase_for_payment(payment_id)
    except Exception:
        logger.exception("Unable to queue referred purchase notification for payment %s", payment_id)
    return str(result)


@shared_task
def recover_missing_referrer_join_notifications(limit: int = 200):
    """Backfill recent *real* first-touch referrals; no rewards are created."""
    from .services import _queue_referrer_join_safely
    since = timezone.now() - timedelta(days=7)
    refs = Referral.objects.filter(
        created_at__gte=since, brand__status="active",
        status__in=[Referral.ReferralStatus.PENDING, Referral.ReferralStatus.CONVERTED,
                    Referral.ReferralStatus.REWARDED],
        referrer__is_active=True, referrer__telegram_id__isnull=False,
    ).select_related("referee").order_by("created_at", "pk")[:limit]
    queued = 0
    for ref in refs:
        if _queue_referrer_join_safely(
            referrer_id=ref.referrer_id, referee_id=ref.referee_id,
            brand_id=ref.brand_id,
        ):
            queued += 1
    return queued


@shared_task
def delete_expired_referrer_join_messages(limit: int = 100):
    """Delete inviter-only join notices ten hours after Telegram delivery.

    Scans from the durable notification ledger rather than using a ten-hour
    Celery countdown, so broker restarts cannot permanently lose deletions.
    The claim lease prevents concurrent beat/workers from double-deleting.
    """
    now = timezone.now()
    candidates = (
        GamificationNotification.objects.filter(
            metadata__event="referral_joined",
            sent_at__isnull=False,
            sent_at__lte=now - timedelta(hours=10),
        )
        .exclude(metadata__has_key="auto_deleted_at")
        .exclude(metadata__has_key="auto_delete_terminal_at")
        .order_by("sent_at", "pk")[:limit * 3]
    )
    deleted = 0
    attempted = 0
    for candidate in candidates:
        if attempted >= limit:
            break

        with transaction.atomic():
            notice = (
                GamificationNotification.objects.select_for_update(of=("self",))
                .select_related("brand", "user")
                .get(pk=candidate.pk)
            )
            metadata = dict(notice.metadata or {})
            if metadata.get("auto_deleted_at") or metadata.get("auto_delete_terminal_at"):
                continue
            lease_started = parse_datetime(str(metadata.get("auto_delete_claimed_at", "")))
            if lease_started and timezone.is_aware(lease_started) and lease_started > now - timedelta(minutes=5):
                continue
            metadata["auto_delete_claimed_at"] = now.isoformat()
            notice.metadata = metadata
            notice.save(update_fields=["metadata"])
            try:
                message_id = int(metadata.get("telegram_message_id"))
            except (TypeError, ValueError):
                message_id = None
            chat_id = notice.user.telegram_id
            token = notice.brand.bot_token

        attempted += 1
        terminal = not (message_id and chat_id)
        success = False
        if not terminal and token:
            async def delete_telegram_message():
                bot = Bot(token, session=AiohttpSession(proxy=settings.SOCKS5_PROXY))
                try:
                    return await bot.delete_message(
                        chat_id=chat_id, message_id=message_id,
                    )
                finally:
                    await bot.session.close()

            try:
                success = bool(async_to_sync(delete_telegram_message)())
            except (TelegramBadRequest, TelegramForbiddenError):
                # Message removed by the user, older than Telegram's limit,
                # or inaccessible: further attempts cannot succeed.
                terminal = True
            except Exception:
                logger.exception("Could not delete referral join notification %s", notice.pk)

        with transaction.atomic():
            current = GamificationNotification.objects.select_for_update().get(pk=notice.pk)
            updated = dict(current.metadata or {})
            updated.pop("auto_delete_claimed_at", None)
            if success:
                updated["auto_deleted_at"] = timezone.now().isoformat()
                deleted += 1
            elif terminal:
                updated["auto_delete_terminal_at"] = timezone.now().isoformat()
            else:
                updated["auto_delete_last_failed_at"] = timezone.now().isoformat()
            current.metadata = updated
            current.save(update_fields=["metadata"])

    return deleted


@shared_task
def recover_missing_referrer_purchase_notifications(limit: int = 200):
    """Catch missed queues, including orders whose reward already exists.

    Recovery only examines recently confirmed purchases to avoid retroactively
    messaging users about months-old sales after a deployment.
    """
    since = timezone.now() - timedelta(days=7)
    orders = (
        Order.objects.filter(
            status__in=[
                Order.OrderStatus.PAID,
                Order.OrderStatus.PROCESSING,
                Order.OrderStatus.COMPLETED,
            ],
            final_price__gt=0,
            payments__status=Payment.PaymentStatus.CONFIRMED,
        )
        .filter(
            Q(payments__verified_at__gte=since)
            | Q(payments__created_at__gte=since)
            | Q(recipient_claimed_at__gte=since)
        )
        .distinct().order_by("-pk")[:limit * 4]
    )
    queued = 0
    for order in orders:
        if _queue_confirmed_referral_purchase(order):
            queued += 1
            if queued >= limit:
                break
    return queued


@shared_task
def recover_pending_referral_rewards(limit: int = 100):
    """Recover confirmed referred purchases if enqueueing or processing failed."""
    rewarded_orders = ReferralReward.objects.filter(order_id=OuterRef("order_id"))
    eligible_referrals = Referral.objects.filter(
        referee_id=OuterRef("order__user_id"),
        brand_id=OuterRef("order__brand_id"),
        status__in=[
            Referral.ReferralStatus.PENDING,
            Referral.ReferralStatus.CONVERTED,
            Referral.ReferralStatus.REWARDED,
        ],
    )
    active_programs = ReferralProgram.objects.filter(
        brand_id=OuterRef("order__brand_id"), is_active=True
    )
    payments = (
        Payment.objects.filter(
            status=Payment.PaymentStatus.CONFIRMED,
            order__isnull=False,
            order__status__in=[
                Order.OrderStatus.PAID,
                Order.OrderStatus.PROCESSING,
                Order.OrderStatus.COMPLETED,
            ],
        )
        .annotate(has_reward=Exists(rewarded_orders))
        .annotate(has_referral=Exists(eligible_referrals))
        .annotate(has_program=Exists(active_programs))
        .filter(has_reward=False)
        .filter(
            Q(
                has_referral=True,
                has_program=True,
                order__order_type__in=[
                    Order.OrderType.NEW_SUBSCRIPTION,
                    Order.OrderType.RENEWAL,
                    Order.OrderType.UPGRADE,
                ],
            )
            | Q(
                order__order_type=Order.OrderType.GIFT,
                order__recipient_claimed_at__isnull=False,
            )
        )
        .order_by("created_at")
        .values_list("payment_id", flat=True)[:limit]
    )
    queued = 0
    for payment_id in payments:
        process_referral_reward.delay(str(payment_id))
        queued += 1
    return queued


def _first_purchase_pairs(
    *,
    cutoff,
    limit: int,
    brand_id: int | None = None,
    sent_notification_type: str | None = None,
):
    """Return user/brand pairs whose first *fully-paid subscription* purchase is old enough.

    A single confirmed partial wallet payment is not a completed purchase. The
    notification clock therefore starts at the final confirmed payment that
    brings a positive-price subscription order to at least ``final_price``.
    """
    subscription_order_types = (
        Order.OrderType.NEW_SUBSCRIPTION,
        Order.OrderType.RENEWAL,
        Order.OrderType.UPGRADE,
        Order.OrderType.GIFT,
    )
    paid_statuses = (
        Order.OrderStatus.PAID,
        Order.OrderStatus.PROCESSING,
        Order.OrderStatus.COMPLETED,
    )
    confirmed_filter = Q(payments__status=Payment.PaymentStatus.CONFIRMED)
    base_orders = Order.objects.filter(
        order_type__in=subscription_order_types,
        status__in=paid_statuses,
        final_price__gt=0,
        user__telegram_id__isnull=False,
    ).exclude(user__telegram_id=0)
    if brand_id is not None:
        base_orders = base_orders.filter(brand_id=brand_id)
    if sent_notification_type is not None:
        sent_notification = GamificationNotification.objects.filter(
            user_id=OuterRef("user_id"),
            brand_id=OuterRef("brand_id"),
            notification_type=sent_notification_type,
            sent_at__isnull=False,
        )
        base_orders = base_orders.annotate(
            already_notified=Exists(sent_notification)
        ).filter(already_notified=False)

    completed_orders = (
        base_orders.annotate(
            confirmed_total=Coalesce(
                Sum("payments__amount", filter=confirmed_filter),
                Value(Decimal("0.00")),
                output_field=DecimalField(max_digits=25, decimal_places=10),
            ),
            paid_at=Max(
                Coalesce("payments__verified_at", "payments__created_at"),
                filter=confirmed_filter,
            ),
        )
        .filter(confirmed_total__gte=F("final_price"), paid_at__lte=cutoff)
        .select_related("user")
        .order_by("user_id", "brand_id", "paid_at", "pk")
    )

    seen = set()
    yielded = 0
    for order in completed_orders.iterator(chunk_size=200):
        pair = (order.user_id, order.brand_id)
        if pair in seen:
            continue
        seen.add(pair)
        final_payment = (
            Payment.objects.filter(
                order_id=order.pk,
                status=Payment.PaymentStatus.CONFIRMED,
                created_at__lte=order.paid_at,
            )
            .select_related("user")
            .order_by("-created_at", "-pk")
            .first()
        )
        if final_payment is None:
            continue
        yield order.user_id, order.brand_id, final_payment
        yielded += 1
        if yielded >= limit:
            break


def reconcile_confirmed_challenge_purchases(*, challenge_id: int) -> int:
    """Finish verified in-window purchase rewards before the expiry settlement.

    Payment callbacks can be processed after the seven-day window, so the
    settlement runner must not assume the asynchronous rewards queue is drained.
    """
    challenge = UserChallenge.objects.filter(
        pk=challenge_id, status=UserChallenge.Status.ACTIVE,
    ).first()
    if not challenge or not challenge.starts_at or not challenge.ends_at:
        return 0
    referrals = Referral.objects.filter(
        brand_id=challenge.brand_id,
        referrer_id=challenge.user_id,
        created_at__lte=challenge.ends_at,
    )
    if challenge.require_referral_join_during_challenge:
        referrals = referrals.filter(created_at__gte=challenge.starts_at)
    referee_ids = referrals.values_list("referee_id", flat=True)
    confirmed = Q(payments__status=Payment.PaymentStatus.CONFIRMED)
    eligible_orders = (Order.objects.filter(
        brand_id=challenge.brand_id, user_id__in=referee_ids,
        final_price__gt=0,
        status__in=(Order.OrderStatus.PAID, Order.OrderStatus.PROCESSING,
                    Order.OrderStatus.COMPLETED),
    ).exclude(order_type=Order.OrderType.GIFT)
     .annotate(
        confirmed_total=Sum("payments__amount", filter=confirmed),
        paid_at=Max(Coalesce("payments__verified_at", "payments__created_at"),
                    filter=confirmed),
     ).filter(confirmed_total__gte=F("final_price"),
              paid_at__gte=challenge.starts_at, paid_at__lte=challenge.ends_at)
     .order_by("paid_at", "pk"))
    recovered = 0
    for order in eligible_orders.iterator(chunk_size=200):
        # Idempotent if the original Celery reward job already won the race.
        if not UserChallenge.objects.filter(
            pk=challenge_id, status=UserChallenge.Status.ACTIVE,
        ).exists():
            break
        payment = Payment.objects.filter(
            order_id=order.pk, status=Payment.PaymentStatus.CONFIRMED,
        ).order_by("-verified_at", "-created_at", "-pk").first()
        if payment is not None:
            recovered += int(award_level_one_referral_for_payment(
                payment_id=str(payment.payment_id)
            ) > 0)
    return recovered


def _not_yet_notified(queryset, *, prefix):
    exists = GamificationNotification.objects.filter(
        dedupe_key=Concat(Value(prefix), Cast(OuterRef("pk"), CharField())),
    )
    return queryset.annotate(_notification_exists=Exists(exists)).filter(_notification_exists=False)


@shared_task
def run_gamification_notifications(limit: int = 500):
    """Drive survey/referral/challenge/expiry notifications and challenge settlement."""
    now = timezone.now()
    # Recover an interrupted delivery even after its original reminder window.
    pending_ids = (
        GamificationNotification.objects.filter(
            sent_at__isnull=True,
            metadata__has_key="delivery_payload",
        )
        .filter(Q(rule__isnull=True) | Q(rule__is_active=True))
        .filter(
            Q(metadata__delivery_abandoned__isnull=True)
            | Q(metadata__delivery_abandoned=False)
        )
        .order_by("pk")
        .values_list("pk", flat=True)[:limit]
    )
    for notification_id in list(pending_ids):
        with transaction.atomic():
            pending = (
                GamificationNotification.objects.select_for_update()
                .filter(pk=notification_id)
                .first()
            )
            if pending:
                _queue_delivery(pending)
    counters = {
        "profile_completion": 0,
        "survey": 0,
        "referral_intro": 0,
        "challenge_offer": 0,
        "challenge_reminder": 0,
        "challenge_offer_reminder": 0,
        "expired_offers": 0,
        "expiry": 0,
        "settled": 0,
    }

    from .scheduling import lifecycle_candidates, run_notification_rules
    counters["rules"] = run_notification_rules(limit=limit)
    from .access import reconcile_referral_access_and_materials
    counters["marketing_unlocks"] = reconcile_referral_access_and_materials(limit=limit)

    from .broadcast import recover_challenge_broadcasts
    recover_challenge_broadcasts()

    for program in ChallengeProgram.objects.filter(is_active=True, brand__status="active").select_related("brand"):
        from .challenge_policy import challenges_open
        if not challenges_open(program.brand_id):
            continue
        from django.core.exceptions import ValidationError
        from .rate_policy import validate_challenge_configuration
        try:
            validate_challenge_configuration(program)
        except ValidationError:
            logger.warning("Skipping unconfigured challenge program %s", program.pk)
            continue
        queued = 0
        for user, occurrence, anchor_at in lifecycle_candidates(
            brand_id=program.brand_id, trigger=program.offer_trigger,
            delay_minutes=program.offer_delay_minutes, limit=limit,
            referral_target=program.offer_referral_target,
        ):
            from .broadcast import queue_challenge_offer
            if queue_challenge_offer(
                program=program, user=user, trigger=program.offer_trigger,
                anchor_at=anchor_at,
            ):
                queued += 1
                counters["challenge_offer"] += 1
            if queued >= limit:
                break

    # Reconcile delayed paid orders before deciding whether an expired
    # challenge met its target. Do not settle on a reconciliation failure.
    for challenge in UserChallenge.objects.filter(
        status=UserChallenge.Status.ACTIVE, ends_at__lte=now
    ).values_list("pk", flat=True)[:limit]:
        try:
            reconcile_confirmed_challenge_purchases(challenge_id=challenge)
            settle_challenge(challenge_id=challenge)
            counters["settled"] += 1
        except Exception:
            logger.exception("Could not reconcile or settle expired challenge %s", challenge)

    # Recover recently settled notices missing from the pre-outbox deployment.
    # Never send ancient historical notices or repeat an existing ledger entry.
    from .gamification import queue_challenge_end_notification
    recent_settlements = _not_yet_notified(UserChallenge.objects.filter(
        status__in=(UserChallenge.Status.SUCCEEDED, UserChallenge.Status.FAILED),
        settled_at__gte=now - timedelta(hours=72), user__telegram_id__isnull=False,
    ), prefix="challenge-ended:").select_related("user", "program").order_by("settled_at", "pk")
    for challenge in recent_settlements[:limit]:
        queue_challenge_end_notification(challenge)

    # Offer expiration is measured from successful Telegram delivery, not from queueing.
    from .gamification import expire_challenge_offer
    expired = UserChallenge.objects.filter(
        status__in=(UserChallenge.Status.OFFERED, UserChallenge.Status.AWAITING_FUNDS),
        offer_expires_at__lte=now,
    ).exclude(entry_payment__status__in=(
        Payment.PaymentStatus.PENDING, Payment.PaymentStatus.AWAITING_CONFIRMATION,
    )).order_by("offer_expires_at", "pk")
    for pk in list(expired.values_list("pk", flat=True)[:limit]):
        if expire_challenge_offer(challenge_id=pk).status == UserChallenge.Status.EXPIRED:
            counters["expired_offers"] += 1

    from .notifications import persian_number
    offer_candidates = _not_yet_notified(
        UserChallenge.objects.filter(
            status=UserChallenge.Status.OFFERED,
            offer_reminder_at__lte=now,
            offer_expires_at__gt=now,
            tier__isnull=True,
            program__is_active=True,
        ), prefix="challenge-offer-reminder:",
    ).select_related("user", "program").order_by("offer_reminder_at", "pk")
    for challenge in offer_candidates[:limit]:
        remaining_hours = max(1, math.ceil((challenge.offer_expires_at - now).total_seconds() / 3600))
        if _queue_once(
            user=challenge.user, brand_id=challenge.brand_id,
            notification_type=GamificationNotification.NotificationType.CHALLENGE_REMINDER,
            dedupe_key=f"challenge-offer-reminder:{challenge.pk}",
            text=f"فقط {persian_number(remaining_hours)} ساعت فرصت دارید تا در چالش {escape(challenge.program.name)} شرکت کنید!",
            buttons_data=[[{"text": "🏆 بخش چالش‌ها", "callback_data": "active_challenges"}]],
            metadata={"challenge_id": challenge.pk, "event": "challenge_offer_reminder"},
        ):
            counters["challenge_offer_reminder"] += 1

    # Reminders only while the challenge is active and its selected target is incomplete.
    active = UserChallenge.objects.filter(
        status=UserChallenge.Status.ACTIVE, ends_at__gt=now,
        successful_referrals__lt=F("target_referrals"),
    )
    for phase, field, prefix, line in (
        ("first", "first_reminder_at", "challenge-active-first:",
         "تکمیل موفق این چالش قدم بزرگی برای رایگان شدن دائمی اشتراک شماست"),
        ("final", "final_reminder_at", "challenge-active-final:",
         "خیلی راحت و سریع می‌تونید اشتراک خودتون برای ماه بعد و برای همیشه رایگان کنید!"),
    ):
        conditions = {f"{field}__lte": now, f"{field}__isnull": False}
        qs = active.filter(**conditions)
        if phase == "first":
            qs = qs.filter(final_reminder_at__gt=now)
        qs = _not_yet_notified(qs, prefix=prefix).select_related("user", "program").order_by(field, "pk")
        for challenge in qs[:limit]:
            remaining_hours = max(1, math.ceil((challenge.ends_at - now).total_seconds() / 3600))
            left = max(0, challenge.target_referrals - challenge.successful_referrals)
            if _queue_once(
                user=challenge.user, brand_id=challenge.brand_id,
                notification_type=GamificationNotification.NotificationType.CHALLENGE_REMINDER,
                dedupe_key=f"{prefix}{challenge.pk}",
                text=("یادآوری برای تکمیل چالش:\n\n"
                      f"تنها {persian_number(remaining_hours)} ساعت و {persian_number(left)} معرفی موفق "
                      f"برای دریافت امتیاز ویژه {escape(challenge.program.name)} فرصت دارید!\n\n{line}"),
                buttons_data=[[{"text": "🏆 بخش چالش‌ها", "callback_data": "active_challenges"}]],
                metadata={"challenge_id": challenge.pk, "event": "challenge_active_reminder", "phase": phase},
            ):
                counters["challenge_reminder"] += 1

    return counters


@shared_task(bind=True, max_retries=5, default_retry_delay=60,
             acks_late=True, reject_on_worker_lost=True)
def process_challenge_broadcast(self, broadcast_id):
    """Scan a bounded page; commit cursor and queued notifications atomically."""
    from .broadcast import eligible_challenge_users, publish_challenge_broadcast, queue_challenge_offer
    try:
        with transaction.atomic():
            job = (ChallengeBroadcast.objects.select_for_update()
                   .select_related("program").get(pk=broadcast_id))
            if job.status not in (ChallengeBroadcast.Status.QUEUED, ChallengeBroadcast.Status.RUNNING):
                return {"status": job.status}
            if not job.program.is_active:
                job.status = ChallengeBroadcast.Status.CANCELLED
                job.finished_at = timezone.now()
                job.save(update_fields=["status", "finished_at", "updated_at"])
                return {"status": job.status}
            ids = list(eligible_challenge_users(job.program).filter(
                pk__gt=job.last_user_id
            ).values_list("pk", flat=True)[:100])
            if not ids:
                job.status = ChallengeBroadcast.Status.COMPLETED
                job.finished_at = timezone.now()
                job.save(update_fields=["status", "finished_at", "updated_at"])
                return {"status": job.status, "queued": job.queued_count}
            from apps.accounts.models import User
            users = User.objects.in_bulk(ids)
            for user_id in ids:
                if queue_challenge_offer(
                    program=job.program, user=users[user_id], trigger="admin_broadcast",
                ):
                    job.queued_count += 1
            job.last_user_id = ids[-1]
            job.scanned_count += len(ids)
            job.status = ChallengeBroadcast.Status.RUNNING
            job.save(update_fields=["last_user_id", "scanned_count", "queued_count",
                                    "status", "updated_at"])
            transaction.on_commit(lambda: publish_challenge_broadcast(job.pk))
            return {"status": job.status, "scanned": job.scanned_count,
                    "queued": job.queued_count}
    except ChallengeBroadcast.DoesNotExist:
        return {"status": "missing"}
    except Exception as exc:
        logger.exception("Challenge broadcast %s failed", broadcast_id)
        raise self.retry(exc=exc) from exc
