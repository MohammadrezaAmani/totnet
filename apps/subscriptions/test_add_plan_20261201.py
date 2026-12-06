"""Renewal must add a plan to the existing remote client, not provision a new one."""

import json
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import httpx
from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, TestCase

from apps.accounts.models import User
from apps.brands.models import Brand
from apps.orders.models import Order, Payment
from apps.orders.renewal import RenewalUnavailable, create_renewal_order
from apps.subscriptions.models import (
    ProviderRemoteSubscription, Subscription, SubscriptionPlan, SubscriptionPlanAddition,
)
from apps.subscriptions.tasks import apply_paid_plan_addition
from apps.vpn_providers.models import VPNProvider
from apps.vpn_providers.services.connectix_client import ConnectixClient


class ConnectixAddPlanContractTests(SimpleTestCase):
    def test_exact_endpoint_payload_and_auth_header(self):
        calls = []

        async def handler(request):
            if request.url.path == "/v1/seller/auth/login":
                return httpx.Response(200, json={"token": "test-token"})
            calls.append(request)
            return httpx.Response(200, json={"success": True})

        async def exercise():
            client = ConnectixClient(
                base_url="https://api.example.invalid",
                username="test@example.invalid", password="test-password",
                transport=httpx.MockTransport(handler),
            )
            try:
                await client.add_plan(client_id="existing-uuid", plan_id="chosen-plan-uuid")
            finally:
                await client.close()

        async_to_sync(exercise)()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].method, "POST")
        self.assertEqual(calls[0].url.path, "/v1/seller/clients/add-plan")
        self.assertEqual(json.loads(calls[0].content), {
            "id": "existing-uuid", "plan_id": "chosen-plan-uuid",
        })
        self.assertEqual(calls[0].headers["Authorization"], "Bearer test-token")


class ExistingAccountRenewalTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(
            name="Renewal Brand", slug="renewal-add-plan-test", currency="T",
            bot_token="test-bot-token", contact_email="test@example.invalid",
        )
        self.user = User.objects.create_user(
            username="renewal-buyer", brand=self.brand, telegram_id=12345678,
        )
        self.other_user = User.objects.create_user(
            username="renewal-other", brand=self.brand, telegram_id=23456789,
        )
        self.provider = VPNProvider.objects.create(
            name="Seller", provider_type=VPNProvider.ProviderType.CONNECTIX,
            base_url="https://api.example.invalid", api_key="test-key", brand=self.brand,
            status=VPNProvider.ProviderStatus.ACTIVE, is_default=True,
        )
        self.plan = SubscriptionPlan.objects.create(
            brand=self.brand, vpn_provider=self.provider,
            name="Original", plan_type=SubscriptionPlan.PlanType.TIME_BASED,
            price=Decimal("100000"), currency="T", upstream_plan_id="old-plan",
        )
        self.new_plan = SubscriptionPlan.objects.create(
            brand=self.brand, vpn_provider=self.provider,
            name="New", plan_type=SubscriptionPlan.PlanType.TIME_BASED,
            price=Decimal("200000"), currency="T", upstream_plan_id="new-plan",
        )
        self.sub = Subscription.objects.create(
            brand=self.brand, user=self.user, owner=self.user,
            plan=self.plan, vpn_provider=self.provider,
            status=Subscription.SubscriptionStatus.ACTIVE,
            connectix_username="original-user", connectix_password="original-secret",
            subscription_url="https://subscription.example.invalid/old",
        )
        self.remote = ProviderRemoteSubscription.objects.create(
            subscription=self.sub, provider=self.provider,
            remote_id="existing-client-id", username="original-user",
        )

    def make_order(self, plan_id=None, use_wallet_credit=False):
        return create_renewal_order(
            brand_id=self.brand.pk, user_id=self.user.pk,
            subscription_id=self.sub.pk, plan_id=plan_id or self.new_plan.pk,
            use_wallet_credit=use_wallet_credit,
        )

    def pay(self, order):
        Payment.objects.create(
            order=order, brand=self.brand, user=self.user,
            payment_method=Payment.PaymentMethod.CARD_TRANSFER,
            status=Payment.PaymentStatus.CONFIRMED,
            amount=order.final_price, currency=order.currency,
        )
        order.refresh_from_db()

    def test_order_reuses_same_remote_client_and_payment_does_not_create_subscription(self):
        order = self.make_order()
        linked = SubscriptionPlanAddition.objects.get(order=order)
        self.assertEqual(linked.subscription_id, self.sub.pk)
        self.assertEqual(linked.remote_client_id, "existing-client-id")
        self.assertEqual(linked.remote_plan_id, "new-plan")
        self.assertEqual(Subscription.objects.count(), 1)
        self.pay(order)
        self.assertEqual(Subscription.objects.count(), 1)
        self.assertEqual(order.status, Order.OrderStatus.PAID)

    def test_remote_add_plan_is_at_most_once_on_repeated_tasks(self):
        order = self.make_order()
        self.pay(order)
        with patch("apps.vpn_providers.services.connectix.ConnectixProvider") as provider_cls:
            remote = provider_cls.return_value
            remote.add_plan = AsyncMock(return_value={"success": True})
            remote.close = AsyncMock()
            self.assertTrue(apply_paid_plan_addition.run(order.pk))
            self.assertTrue(apply_paid_plan_addition.run(order.pk))
            remote.add_plan.assert_awaited_once_with(
                client_id="existing-client-id", plan_id="new-plan",
            )
        order.refresh_from_db()
        self.sub.refresh_from_db()
        self.assertEqual(order.status, Order.OrderStatus.COMPLETED)
        self.assertEqual(Subscription.objects.count(), 1)
        self.assertEqual(self.sub.connectix_username, "original-user")
        self.assertEqual(self.sub.connectix_password, "original-secret")
        self.assertEqual(self.sub.subscription_url, "https://subscription.example.invalid/old")
        self.assertEqual(SubscriptionPlanAddition.objects.get(order=order).status, "confirmed")

    def test_ambiguous_network_result_is_not_resent(self):
        order = self.make_order()
        self.pay(order)
        with patch("apps.vpn_providers.services.connectix.ConnectixProvider") as provider_cls:
            remote = provider_cls.return_value
            remote.add_plan = AsyncMock(side_effect=TimeoutError("timeout"))
            remote.close = AsyncMock()
            self.assertFalse(apply_paid_plan_addition.run(order.pk))
            self.assertFalse(apply_paid_plan_addition.run(order.pk))
            remote.add_plan.assert_awaited_once()
        addition = SubscriptionPlanAddition.objects.get(order=order)
        self.assertEqual(addition.status, "needs_review")
        self.assertEqual(Subscription.objects.count(), 1)

    def test_no_remote_link_rejects_checkout_before_payment(self):
        self.remote.delete()
        with self.assertRaises(RenewalUnavailable):
            self.make_order()
        self.assertFalse(Order.objects.exists())

    def test_cannot_renew_someone_elses_account(self):
        with self.assertRaises(RenewalUnavailable):
            create_renewal_order(
                brand_id=self.brand.pk, user_id=self.other_user.pk,
                subscription_id=self.sub.pk, plan_id=self.new_plan.pk,
                use_wallet_credit=True,
            )
        self.assertFalse(Order.objects.exists())

    def test_remote_identity_change_blocks_add_plan(self):
        order = self.make_order()
        self.pay(order)
        self.remote.remote_id = "other-remote-id"
        self.remote.save(update_fields=["remote_id"])
        with patch("apps.vpn_providers.services.connectix.ConnectixProvider") as provider_cls:
            self.assertFalse(apply_paid_plan_addition.run(order.pk))
            provider_cls.return_value.add_plan.assert_not_called()
        self.assertEqual(SubscriptionPlanAddition.objects.get(order=order).status, "needs_review")

    def test_provider_mismatch_is_rejected_before_order(self):
        other_provider = VPNProvider.objects.create(
            name="Other seller", provider_type=VPNProvider.ProviderType.CONNECTIX,
            base_url="https://other.example.invalid", api_key="other-test-key", brand=self.brand,
            status=VPNProvider.ProviderStatus.ACTIVE,
        )
        self.new_plan.vpn_provider = other_provider
        self.new_plan.save(update_fields=["vpn_provider"])
        with self.assertRaises(RenewalUnavailable):
            self.make_order()
        self.assertFalse(Order.objects.exists())

    def test_duplicate_click_keeps_same_order_and_other_plan_is_blocked(self):
        original = self.make_order()
        duplicate = self.make_order()
        self.assertEqual(original.pk, duplicate.pk)
        with self.assertRaises(RenewalUnavailable):
            self.make_order(plan_id=self.plan.pk)
        self.assertEqual(Order.objects.count(), 1)
