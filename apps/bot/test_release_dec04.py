"""Behavioral acceptance checks for the December change request, without live services."""

import hashlib
import hmac
import json
import time
from datetime import timedelta, date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock, Mock
from asgiref.sync import async_to_sync
from django.test import TestCase, RequestFactory
from django.utils import timezone
from apps.accounts.models import User, UserProfile
from apps.accounts.profile_policy import purchase_profile_ready, queue_profile_request
from apps.brands.models import Brand, BrandConfiguration, BrandPaymentMethod
from apps.orders.models import Order, Payment, PaymentVerification
from apps.orders.approval import review_order_payment, ReceiptReviewError
from apps.orders.hosted_payments import verified_callback, invoice_for
from apps.referrals.models import (
    ReferralAccessPolicy,
    ChallengeProgram,
    ChallengeTier,
)
from apps.referrals.access import access_status
from apps.referrals.challenge_policy import duration_for, challenges_open
from apps.subscriptions.models import (
    Subscription,
    SubscriptionPlan,
    ProviderRemoteSubscription,
)
from apps.subscriptions.reminders import warning_reason, warning_key
from apps.vpn_providers.models import VPNProvider
from .reporting import refresh_segments


class ReleaseTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(
            name="Release",
            slug="release",
            bot_token="test-release",
            currency="T",
            status="active",
            contact_email="test@example.invalid",
        )
        self.config = BrandConfiguration.objects.create(
            brand=self.brand, migration_mode=False
        )
        self.user = User.objects.create_user(
            username="release-buyer",
            brand=self.brand,
            telegram_id=54321,
            full_name="Buyer",
        )
        self.profile = UserProfile.objects.create(
            user=self.user, device_type="windows", devices=["windows"]
        )
        self.provider = VPNProvider.objects.create(
            brand=self.brand,
            name="Provider",
            provider_type="connectix",
            status="active",
            base_url="https://provider.invalid",
            api_key="test",
        )
        self.plan = SubscriptionPlan.objects.create(
            brand=self.brand,
            vpn_provider=self.provider,
            name="30 days",
            price=200000,
            upstream_cost=100000,
            currency="T",
            plan_type="hybrid",
            duration_value=30,
            duration_unit="days",
            traffic_limit_gb=100,
        )
        self.sub = Subscription.objects.create(
            brand=self.brand,
            user=self.user,
            owner=self.user,
            vpn_provider=self.provider,
            plan=self.plan,
            status="active",
            starts_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=20),
            traffic_limit_gb=100,
        )
        self.remote = ProviderRemoteSubscription.objects.create(
            subscription=self.sub,
            provider=self.provider,
            remote_id="client-id",
            username="buyer",
            state="active",
            remote_status="active",
            last_synced_at=timezone.now(),
            metadata={"used_traffic_raw": "5 GB", "remains_days": "20"},
        )

    def order(self):
        return Order.objects.create(
            user=self.user,
            brand=self.brand,
            plan=self.plan,
            original_price=200000,
            final_price=200000,
            currency="T",
        )

    def test_gender_is_removed_from_model(self):
        self.assertNotIn("gender", [f.name for f in UserProfile._meta.fields])

    def test_name_advances_to_device_selection(self):
        from .handlers.start import StartHandler

        handler = StartHandler.__new__(StartHandler)
        handler._update_user_name = AsyncMock()
        handler.show_device_setup = AsyncMock()
        handler.finish_initial_devices = AsyncMock()
        handler.delete_user_input = AsyncMock(return_value=True)
        msg = SimpleNamespace(text="Test Buyer", chat=SimpleNamespace(id=1))
        async_to_sync(handler._handle_name_step)(msg, self.user)
        handler.show_device_setup.assert_awaited_once_with(1, self.user)
        handler.finish_initial_devices.assert_not_awaited()
        handler.delete_user_input.assert_awaited_once_with(msg)

    def test_profile_gate_requires_later_fields(self):
        self.assertFalse(purchase_profile_ready(self.user.pk, self.brand.pk))
        self.user.birth_date = date(2000, 1, 1)
        self.user.phone_number = "09123456789"
        self.user.save()
        self.profile.living_location = "تهران"
        self.profile.save()
        self.assertTrue(purchase_profile_ready(self.user.pk, self.brand.pk))

    def test_configurable_completion_fields(self):
        self.config.purchase_profile_fields = ["locations"]
        self.config.save()
        self.profile.living_location = "تهران"
        self.profile.save()
        self.assertTrue(purchase_profile_ready(self.user.pk, self.brand.pk))

    def test_profile_notification_has_single_durable_marker(self):
        from apps.referrals.models import GamificationNotification

        queue_profile_request(self.user.pk, self.brand.pk)
        queue_profile_request(self.user.pk, self.brand.pk)
        self.assertEqual(
            GamificationNotification.objects.filter(
                dedupe_key=f"purchase-profile:{self.brand.pk}:{self.user.pk}"
            ).count(),
            1,
        )

    def test_migration_lock_overrides_disabled_delay_policy(self):
        self.config.migration_mode = True
        self.config.save()
        policy = ReferralAccessPolicy.objects.create(brand=self.brand, is_active=False)
        self.assertFalse(access_status(self.user.pk, self.brand.pk, policy)[0])
        self.assertFalse(challenges_open(self.brand.pk))

    def test_verified_import_unlocks_after_migration(self):
        self.sub.imported_at = timezone.now()
        self.sub.save()
        self.assertTrue(access_status(self.user.pk, self.brand.pk)[0])

    def test_target_durations(self):
        program = ChallengeProgram.objects.create(brand=self.brand, duration_days=4)
        for target, days in [(1, 2), (2, 2), (4, 3), (5, 4), (8, 5)]:
            tier = ChallengeTier(
                program=program, target_referrals=target, entry_fee=100
            )
            self.assertEqual(duration_for(tier), days)

    def test_configured_target_duration_overrides_default(self):
        program = ChallengeProgram.objects.create(brand=self.brand, duration_days=4)
        self.assertEqual(
            duration_for(
                ChallengeTier(
                    program=program, target_referrals=1, entry_fee=100, duration_days=3
                )
            ),
            3,
        )

    def test_volume_threshold_is_fifteen_percent(self):
        self.remote.metadata = {"used_traffic_raw": "85 GB", "remains_days": "20"}
        self.remote.save()
        self.sub.refresh_from_db()
        self.assertEqual(warning_reason(self.sub, now=timezone.now())[0], "traffic")

    def test_time_threshold_is_fifteen_percent(self):
        self.remote.metadata = {"used_traffic_raw": "5 GB", "remains_days": "4.5"}
        self.remote.save()
        self.sub.refresh_from_db()
        self.assertEqual(warning_reason(self.sub, now=timezone.now())[0], "time")

    def test_no_early_warning(self):
        self.assertIsNone(warning_reason(self.sub, now=timezone.now()))

    def test_zero_time_does_not_send_expiring_warning(self):
        self.remote.metadata = {"used_traffic_raw": "90 GB", "remains_days": "0"}
        self.remote.save()
        self.sub.refresh_from_db()
        self.assertIsNone(warning_reason(self.sub, now=timezone.now()))

    def test_warning_key_is_shared_between_reasons(self):
        key = warning_key(self.sub)
        self.sub.traffic_used_gb = 99
        self.assertEqual(warning_key(self.sub), key)

    def test_profile_only_segment_is_removed_after_purchase(self):
        from .models import LeadSegment

        refresh_segments(self.brand.pk)
        self.assertTrue(
            LeadSegment.objects.filter(user=self.user, key="profile_only").exists()
        )
        order = self.order()
        order.status = "paid"
        order.save()
        Payment.objects.create(
            user=self.user,
            brand=self.brand,
            order=order,
            payment_method="card_transfer",
            status="confirmed",
            amount=200000,
            currency="T",
        )
        refresh_segments(self.brand.pk)
        self.assertFalse(
            LeadSegment.objects.filter(user=self.user, key="profile_only").exists()
        )
        self.assertTrue(
            LeadSegment.objects.filter(user=self.user, key="purchased").exists()
        )

    def test_confirmation_cannot_be_overwritten_by_rejection(self):
        order = self.order()
        payment = Payment.objects.create(
            user=self.user,
            brand=self.brand,
            order=order,
            payment_method="card_transfer",
            amount=200000,
            currency="T",
        )
        review_order_payment(
            payment_id=payment.pk,
            brand_id=self.brand.pk,
            reviewer_id=self.user.pk,
            approve=True,
        )
        with self.assertRaises(ReceiptReviewError):
            review_order_payment(
                payment_id=payment.pk,
                brand_id=self.brand.pk,
                reviewer_id=self.user.pk,
                approve=False,
            )
        payment.refresh_from_db()
        self.assertEqual(payment.status, "confirmed")

    def bridge(self):
        override=self.settings(PAYMENT_MODE="all");override.enable();self.addCleanup(override.disable)
        self.method = BrandPaymentMethod.objects.create(
            brand=self.brand,
            name="Crypto",
            payment_type="cryptocurrency",
            configuration={
                "api_base": "https://bridge.invalid",
                "api_key": "test-key",
                "webhook_secret": "test-secret",
            },
        )
        self.payment = Payment.objects.create(
            user=self.user,
            brand=self.brand,
            order=self.order(),
            payment_method="cryptocurrency",
            amount=200000,
            currency="T",
            gateway_name=f"bridge:{self.method.pk}",
        )
        self.verified = {
            "status": "confirmed",
            "payment_id": str(self.payment.payment_id),
            "amount": "200000",
            "currency": "T",
            "transaction_id": "chain-transaction",
        }

    def callback(self, signature=True):
        stamp = str(int(time.time()))
        body = json.dumps({"payment_id": str(self.payment.payment_id)}).encode()
        sig = (
            hmac.new(
                b"test-secret", stamp.encode() + b"." + body, hashlib.sha256
            ).hexdigest()
            if signature
            else "bad"
        )
        req = RequestFactory().post(
            "/",
            data=body,
            content_type="application/json",
            HTTP_X_PAYMENT_TIMESTAMP=stamp,
            HTTP_X_PAYMENT_SIGNATURE=sig,
        )
        return verified_callback(req, self.method.pk)

    def test_unsigned_crypto_notification_is_rejected_without_network(self):
        self.bridge()
        with patch("apps.orders.hosted_payments.requests.get") as get:
            self.assertEqual(self.callback(False).status_code, 401)
            get.assert_not_called()

    def test_crypto_confirmation_is_verified_and_idempotent(self):
        self.bridge()
        with patch(
            "apps.orders.hosted_payments.requests.get",
            return_value=Mock(json=lambda: self.verified),
        ):
            self.assertEqual(self.callback().status_code, 200)
            self.assertEqual(self.callback().status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "confirmed")
        self.assertEqual(PaymentVerification.objects.count(), 1)

    def test_crypto_underpayment_is_not_approved(self):
        self.bridge()
        self.verified["amount"] = "1"
        with patch(
            "apps.orders.hosted_payments.requests.get",
            return_value=Mock(json=lambda: self.verified),
        ):
            self.assertEqual(self.callback().status_code, 409)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "pending")

    def test_crypto_only_account_cannot_open_bank_gateway(self):
        self.bridge()
        self.user.crypto_only = True
        self.user.save()
        self.method.payment_type = "online_gateway"
        self.method.save()
        with self.assertRaises(ValueError):
            invoice_for(
                brand_id=self.brand.pk,
                user_id=self.user.pk,
                method_id=self.method.pk,
                order_id=self.payment.order.order_id,
            )

    def test_current_term_observation_does_not_guess_connection_from_time(self):
        from apps.subscriptions.observations import observe_usage

        observe_usage(self.sub, Decimal(0))
        self.assertIsNone(self.sub.first_usage_at)
        observe_usage(self.sub, Decimal("0.2"))
        self.assertIsNotNone(self.sub.first_usage_at)

    def test_operations_messages_removed_after_47_hours(self):
        from .models import OperationalNotice
        from .release_tasks import delete_operational_notices

        notice = OperationalNotice.objects.create(
            brand=self.brand,
            dedupe_key="expiry-test",
            text="event",
            sent_at=timezone.now() - timedelta(hours=47, minutes=1),
            telegram_chat_id="-1001",
            telegram_message_id=10,
        )
        with patch(
            "aiogram.Bot",
            return_value=SimpleNamespace(
                delete_message=AsyncMock(), session=SimpleNamespace(close=AsyncMock())
            ),
        ) as bot:
            self.assertEqual(delete_operational_notices.run(), 1)
            bot.return_value.delete_message.assert_awaited_once()
        notice.refresh_from_db()
        self.assertIsNotNone(notice.deleted_at)

    def test_other_brands_cannot_access_report(self):
        from .report_admin import LeadSegmentAdmin
        from .models import LeadSegment
        from django.contrib.admin import site
        from django.core.exceptions import PermissionDenied

        manager = User.objects.create_user(
            username="manager", brand=self.brand, is_staff=True
        )
        request = RequestFactory().get("/report/", {"brand": self.brand.pk})
        request.user = manager
        with self.assertRaises(PermissionDenied):
            LeadSegmentAdmin(LeadSegment, site).report(request)

    def test_long_emoji_caption_keeps_link_within_telegram_limit(self):
        from .marketing_share import personal_caption

        link = "https://t.me/test_bot?start=test"
        caption = personal_caption("😀" * 2000, link)
        self.assertTrue(caption.endswith(link))
        self.assertLessEqual(len(caption.encode("utf-16-le")) // 2, 1024)

    def test_postgres_renewal_lock_targets_subscription_only(self):
        from django.db.backends.postgresql.base import DatabaseWrapper

        connection = DatabaseWrapper(
            {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": "compile-only",
                "OPTIONS": {},
                "TIME_ZONE": "UTC",
            },
            alias="compile-only",
        )
        connection.get_autocommit = lambda: False
        query = (
            Subscription.objects.select_for_update(of=("self",))
            .select_related("vpn_provider")
            .filter(pk=self.sub.pk)
        )
        sql, _ = query.query.get_compiler(connection=connection).as_sql()
        self.assertIn('FOR UPDATE OF "subscriptions"', sql)
        self.assertNotIn("LEFT OUTER JOIN", sql)

    def test_bank_form_rejects_plan_from_another_brand(self):
        from apps.orders.admin import OrderAdminForm

        other = Brand.objects.create(
            name="Other",
            slug="other",
            bot_token="other-token",
            contact_email="other@example.invalid",
        )
        form = OrderAdminForm(
            data={
                "brand": other.pk,
                "user": self.user.pk,
                "plan": self.plan.pk,
                "order_type": "new_subscription",
                "status": "pending",
                "original_price": 200000,
                "final_price": 200000,
                "discount_amount": 0,
                "tax_amount": 0,
                "currency": "T",
                "use_wallet_credit": True,
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("plan", form.errors)

    def test_paid_gift_claim_without_phone_keeps_same_subscription(self):
        from apps.orders.models import GiftVoucher
        from apps.orders.checkout_links import claim_gift

        order = self.order()
        order.order_type = "gift"
        order.save()
        Payment.objects.create(
            user=self.user,
            brand=self.brand,
            order=order,
            payment_method="card_transfer",
            status="confirmed",
            amount=200000,
            currency="T",
        )
        gift = GiftVoucher.objects.get(order=order)
        original = Subscription.objects.get(order=order)
        recipient = User.objects.create_user(
            username="giftee-no-phone",
            brand=self.brand,
            full_name="Recipient",
            telegram_id=54322,
        )
        UserProfile.objects.create(
            user=recipient, device_type="windows", devices=["windows"]
        )
        claim_gift(
            token=gift.token,
            brand_id=self.brand.pk,
            user_id=recipient.pk,
            newly_registered=False,
        )
        original.refresh_from_db()
        self.assertEqual(original.owner_id, recipient.pk)
        self.assertEqual(Subscription.objects.filter(order=order).count(), 1)
        self.assertIsNone(recipient.phone_number)

    def test_admin_manual_referrer_creates_auditable_referral_during_migration(self):
        from apps.accounts.admin import UserAdmin
        from django.contrib.admin import site
        from apps.referrals.models import Referral

        self.config.migration_mode = True
        self.config.save()
        inviter = User.objects.create_user(
            username="manual-inviter", brand=self.brand, telegram_id=98765
        )
        self.user.referred_by = inviter
        request = RequestFactory().post("/")
        request.user = inviter
        UserAdmin(User, site).save_model(request, self.user, None, True)
        referral = Referral.objects.get(referee=self.user)
        self.assertEqual(referral.referrer_id, inviter.pk)
        self.assertEqual(referral.source, f"manual-admin:{inviter.pk}")

    def test_manual_referrer_is_accessible_while_referrals_locked(self):
        from .handlers.referrals import ReferralsHandler

        self.config.migration_mode = True
        self.config.allow_manual_referrer = True
        self.config.save()
        handler = ReferralsHandler.__new__(ReferralsHandler)
        handler.brand = self.brand
        handler.get_or_create_user = AsyncMock(return_value=(self.user, False))
        handler.update_user_state = AsyncMock()
        handler.edit_message_with_keyboard = AsyncMock()
        callback = SimpleNamespace(
            from_user=None,
            message=SimpleNamespace(chat=SimpleNamespace(id=1), message_id=1),
            answer=AsyncMock(),
        )
        async_to_sync(handler.start_manual_referrer)(callback)
        handler.update_user_state.assert_awaited_once()

    def test_low_usage_segment_is_removed_when_user_starts_using_service(self):
        from .reporting import segment_keys

        self.sub.first_usage_at = timezone.now() - timedelta(days=5)
        self.sub.first_four_days_usage_gb = Decimal("0.2")
        self.sub.save()
        self.remote.metadata = {"used_traffic_raw": "0.2 GB"}
        self.remote.save()
        self.assertIn("low_usage", segment_keys(self.user))
        self.remote.metadata = {"used_traffic_raw": "2 GB"}
        self.remote.save()
        self.assertNotIn("low_usage", segment_keys(self.user))

    def test_financial_report_uses_payment_date_and_immutable_traffic_snapshot(self):
        from .reporting import financial_summary

        order = self.order()
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(days=5)
        )
        Payment.objects.create(
            user=self.user,
            brand=self.brand,
            order=order,
            payment_method="card_transfer",
            status="confirmed",
            amount=200000,
            currency="T",
        )
        self.plan.traffic_limit_gb = 999
        self.plan.save()
        row = financial_summary(self.brand.pk, timezone.now() - timedelta(hours=1))[0]
        self.assertEqual(row["traffic_sold_gb"], 100)
        self.assertEqual(row["external_paid"], 200000)
        self.assertEqual(row["average_order"], 200000)

    def test_renewal_notice_is_durable_and_not_duplicated(self):
        from .models import OperationalNotice
        from apps.referrals.models import GamificationNotification
        from apps.subscriptions.lifecycle import queue_renewal_notice

        addition = SimpleNamespace(
            order_id=8765,
            subscription=self.sub,
            subscription_id=self.sub.pk,
            provider=self.provider,
        )
        queue_renewal_notice(addition)
        queue_renewal_notice(addition)
        notice = GamificationNotification.objects.get(
            dedupe_key="renewal-completed:8765"
        )
        self.assertEqual(notice.metadata["event"], "renewal_completed")

    def test_expired_remaining_day_formats_are_parsed(self):
        from apps.subscriptions.usage import parse_remaining_days

        for value in ("۰ روز", "0.00 days", "-1", "-۰.۵ روز"):
            self.assertLessEqual(parse_remaining_days(value), 0)
        self.assertIsNone(parse_remaining_days("پس از اولین اتصال"))

    def test_other_provider_gift_copy_does_not_instruct_connectix(self):
        from apps.subscriptions.lifecycle import account_message

        self.provider.provider_type = "hiddify"
        self.provider.name = "Provider"
        self.provider.save()
        self.sub.refresh_from_db()
        self.assertNotIn("کانکتیکس", account_message(self.sub))

    def test_not_connected_segment_requires_fresh_zero_usage(self):
        from .reporting import segment_keys

        self.sub.starts_at = timezone.now() - timedelta(days=5)
        self.sub.save()
        self.remote.metadata = {"used_traffic_raw": "0 GB"}
        self.remote.save()
        self.assertIn("not_connected", segment_keys(self.user))
        self.remote.last_synced_at = timezone.now() - timedelta(hours=1)
        self.remote.save()
        self.assertNotIn("not_connected", segment_keys(self.user))

    def test_custom_content_section_pagination_reaches_every_item(self):
        from apps.support.models import ContentSection, UsefulContent
        from .handlers.useful_content import UsefulContentHandler

        section = ContentSection.objects.create(brand=self.brand, title="New lessons")
        for index in range(20):
            UsefulContent.objects.create(
                brand=self.brand,
                section=section,
                category="faq",
                title=f"Lesson {index}",
            )
        handler = UsefulContentHandler.__new__(UsefulContentHandler)
        handler.brand = self.brand
        handler._render = AsyncMock()
        callback = SimpleNamespace(answer=AsyncMock())
        found = []
        for page in (1, 2):
            async_to_sync(handler.show_custom_section)(callback, section.pk, page)
            rows = handler._render.await_args.args[2]
            found.extend(
                button["callback_data"]
                for row in rows
                for button in row
                if button["callback_data"].startswith("useful_item_")
            )
        self.assertEqual(len(found), 20)
        self.assertEqual(len(set(found)), 20)


    def test_crypto_restriction_also_protects_challenge_bank_receipts(self):
        from apps.referrals.gamification import create_challenge_entry_payment, ChallengeError
        self.user.crypto_only = True
        self.user.save()
        with self.assertRaises(ChallengeError):
            create_challenge_entry_payment(user_id=self.user.pk, brand_id=self.brand.pk,
                challenge_id=1, card_id=1, receipt_file='synthetic-receipt')
        self.assertFalse(Payment.objects.exists())


    def test_activation_notice_keeps_four_invite_copy_within_caption_limit(self):
        from apps.referrals.access import activation_message
        text = activation_message(SimpleNamespace(activation_text='😀' * 900))
        self.assertIn('۴ نفر', text)
        self.assertLessEqual(len(text.encode('utf-16-le')) // 2, 1024)


class FinalPolicyTests(TestCase):
    setUp = ReleaseTests.setUp
    order = ReleaseTests.order
    # Separate policy regressions use the same realistic isolated fixture.
    def test_defaults_are_one_time_and_preserve_migration_lock(self):
        from .release_policy import apply_defaults
        from apps.referrals.models import NotificationRule
        self.config.migration_mode=True
        self.config.save()
        program=ChallengeProgram.objects.create(brand=self.brand)
        self.assertTrue(apply_defaults(self.brand))
        self.config.refresh_from_db();program.refresh_from_db()
        self.assertTrue(self.config.migration_mode)
        self.assertEqual(program.offer_trigger,'successful_referrals')
        self.assertEqual(program.offer_referral_target,3)
        self.assertEqual(program.offer_delay_minutes,1440)
        self.assertEqual(NotificationRule.objects.filter(brand=self.brand).count(),4)
        self.config.low_usage_gb=7;self.config.save()
        self.assertFalse(apply_defaults(self.brand))
        self.config.refresh_from_db()
        self.assertEqual(self.config.low_usage_gb,7)

    def test_processing_receipt_can_be_approved_once(self):
        order=self.order();order.status='processing';order.save()
        payment=Payment.objects.create(brand=self.brand,user=self.user,order=order,
            payment_method='card_transfer',status='awaiting_confirmation',amount=200000,currency='T')
        reviewed=review_order_payment(payment_id=payment.pk,brand_id=self.brand.pk,
            reviewer_id=self.user.pk,approve=True)
        self.assertEqual(reviewed.status,'confirmed')
        with self.assertRaises(ReceiptReviewError):
            review_order_payment(payment_id=payment.pk,brand_id=self.brand.pk,
                reviewer_id=self.user.pk,approve=True)

    def test_second_receipt_cannot_overpay_confirmed_order(self):
        order=self.order()
        Payment.objects.create(brand=self.brand,user=self.user,order=order,
            payment_method='card_transfer',status='confirmed',amount=200000,currency='T')
        # Even if a stale worker writes processing, aggregate confirmed money guards approval.
        Order.objects.filter(pk=order.pk).update(status='processing')
        extra=Payment.objects.create(brand=self.brand,user=self.user,order=order,
            payment_method='card_transfer',status='pending',amount=200000,currency='T')
        with self.assertRaises(ReceiptReviewError):
            review_order_payment(payment_id=extra.pk,brand_id=self.brand.pk,
                reviewer_id=self.user.pk,approve=True)
        extra.refresh_from_db();self.assertEqual(extra.status,'pending')

    def test_manual_card_mode_blocks_hosted_adapter(self):
        from django.test import override_settings
        from apps.orders.hosted_payments import bridge_config
        with override_settings(PAYMENT_MODE='manual_card'):
            with self.assertRaises(ValueError):
                bridge_config(self.brand)
