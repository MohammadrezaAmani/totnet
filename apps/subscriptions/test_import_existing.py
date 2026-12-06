"""Importing externally purchased accounts must not create purchases or transfer ownership."""

import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.test import TestCase, override_settings

from apps.accounts.models import User
from apps.brands.models import Brand
from apps.subscriptions.import_existing import ImportErrorCode, import_existing_account
from apps.subscriptions.models import ProviderRemoteSubscription, Subscription, SubscriptionPlan
from apps.vpn_providers.models import VPNProvider
from apps.vpn_providers.services.connectix_client import ConnectixClientPage, ConnectixClientRecord
from apps.orders.models import Order


@override_settings(SUBSCRIPTION_IMPORT_MAX_ATTEMPTS=5, SUBSCRIPTION_IMPORT_ATTEMPT_WINDOW_SECONDS=3600)
class ExistingSubscriptionImportTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(
            name=f"Imported-{uuid.uuid4().hex[:8]}",
            slug=f"imported-{uuid.uuid4().hex[:8]}",
            contact_email="test@example.invalid",
            bot_token=f"bot-{uuid.uuid4().hex}",
        )
        self.user = User.objects.create_user(username=f"user-{uuid.uuid4().hex[:8]}", brand=self.brand)
        self.other = User.objects.create_user(username=f"other-{uuid.uuid4().hex[:8]}", brand=self.brand)
        self.provider = VPNProvider.objects.create(
            brand=self.brand, name="Connectix", base_url="https://seller.example.invalid",
            provider_type=VPNProvider.ProviderType.CONNECTIX, status=VPNProvider.ProviderStatus.ACTIVE,
        )
        self.record = ConnectixClientRecord(
            remote_id="legacy-101", username="old-account", password="pwd-123",
            is_active=True, is_expired=False, plan_name="Plan A", group_name="Group A",
            remains_days="17", used_traffic="2 GB",
            subscription_link="https://sub.example.invalid/legacy",
        )
        cache.delete(f"existing-subscription-verify:{self.brand.pk}:{self.user.pk}")
        cache.delete(f"existing-subscription-verify:{self.brand.pk}:{self.other.pk}")

    def verify(self, user=None, password="pwd-123", record=None, *, expect=None):
        current = self.record if record is None else record
        page = ConnectixClientPage(clients=(current,), current_page=1, last_page=1, total=1)
        with patch("apps.subscriptions.import_existing.ConnectixProvider") as provider_cls:
            instance = provider_cls.return_value
            instance.client.get_clients = AsyncMock(return_value=page)
            instance.close = AsyncMock()
            if expect:
                with self.assertRaises(ImportErrorCode) as cm:
                    async_to_sync(import_existing_account)(
                        brand_id=self.brand.pk, user_id=(user or self.user).pk,
                        username="old-account", password=password,
                    )
                self.assertEqual(cm.exception.code, expect)
            else:
                result = async_to_sync(import_existing_account)(
                    brand_id=self.brand.pk, user_id=(user or self.user).pk,
                    username="old-account", password=password,
                )
                return result

    def test_exact_credentials_attach_without_order_or_payment(self):
        result = self.verify()
        subscription = Subscription.objects.get(pk=result.subscription_id)
        remote = ProviderRemoteSubscription.objects.get(subscription=subscription)
        self.assertFalse(result.already_owned)
        self.assertEqual(subscription.owner_id, self.user.pk)
        self.assertEqual(subscription.brand_id, self.brand.pk)
        self.assertIsNone(subscription.order_id)
        self.assertIsNone(subscription.plan_id)
        self.assertIsNone(subscription.starts_at)
        self.assertIsNotNone(subscription.imported_at)
        self.assertEqual(subscription.connectix_password, "pwd-123")
        self.assertEqual(subscription.traffic_used_gb, Decimal("2"))
        self.assertEqual(remote.remote_id, "legacy-101")
        self.assertEqual(remote.metadata["remains_days"], "17")
        self.assertEqual(Order.objects.count(), 0)

    def test_matching_local_plan_is_reused_without_duplicate_order(self):
        plan = SubscriptionPlan.objects.create(
            brand=self.brand, vpn_provider=self.provider,
            name="Plan A", upstream_plan_name="Plan A", upstream_group_name="Group A",
            plan_type=SubscriptionPlan.PlanType.TIME_BASED, price=Decimal(0),
        )
        result = self.verify()
        self.assertEqual(Subscription.objects.get(pk=result.subscription_id).plan_id, plan.pk)
        self.assertFalse(Order.objects.exists())

    def test_repeated_import_is_idempotent(self):
        initial = self.verify()
        repeated = self.verify()
        self.assertEqual(initial.subscription_id, repeated.subscription_id)
        self.assertTrue(repeated.already_owned)
        self.assertEqual(Subscription.objects.count(), 1)
        self.assertEqual(ProviderRemoteSubscription.objects.count(), 1)

    def test_wrong_password_cannot_import(self):
        self.verify(password="wrong", expect="invalid")
        self.assertFalse(Subscription.objects.exists())

    def test_missing_panel_password_does_not_count_as_verified(self):
        import dataclasses
        self.verify(record=dataclasses.replace(self.record, password=""), expect="unavailable")
        self.assertFalse(Subscription.objects.exists())

    def test_existing_owner_cannot_be_replaced(self):
        self.verify()
        self.verify(user=self.other, expect="conflict")
        self.assertEqual(Subscription.objects.get().owner_id, self.user.pk)

    def test_suspended_and_expired_accounts_are_rejected(self):
        import dataclasses
        self.record = dataclasses.replace(self.record, is_active=False, is_expired=True)
        self.verify(expect="inactive")
        self.assertFalse(Subscription.objects.exists())

    @override_settings(SUBSCRIPTION_IMPORT_MAX_ATTEMPTS=1)
    def test_repeated_guessing_is_limited(self):
        self.verify(password="wrong", expect="invalid")
        self.verify(password="pwd-123", expect="rate_limited")
        self.assertEqual(Subscription.objects.count(), 0)

    def test_existing_unlinked_account_with_same_owner_is_reconciled(self):
        sub = Subscription.objects.create(
            brand=self.brand, user=self.user, owner=self.user,
            vpn_provider=self.provider, plan=None, order=None,
            starts_at=None, connectix_username="old-account",
        )
        result = self.verify()
        self.assertEqual(result.subscription_id, sub.pk)
        self.assertTrue(result.already_owned)
        self.assertEqual(Subscription.objects.count(), 1)

    def test_prior_username_only_claim_is_approved_only_after_verification(self):
        from apps.subscriptions.models import SubscriptionClaim
        claim = SubscriptionClaim.objects.create(
            brand=self.brand, user=self.user, username="old-account",
        )
        self.verify(password="wrong", expect="invalid")
        claim.refresh_from_db()
        self.assertEqual(claim.status, SubscriptionClaim.Status.PENDING)
        result = self.verify()
        claim.refresh_from_db()
        self.assertEqual(claim.status, SubscriptionClaim.Status.APPROVED)
        self.assertEqual(claim.matched_subscription_id, result.subscription_id)

    def test_invalid_remote_expiry_does_not_invent_date(self):
        import dataclasses
        self.record = dataclasses.replace(self.record, expire_date="1405/09/20")
        result = self.verify()
        sub = Subscription.objects.get(pk=result.subscription_id)
        self.assertIsNone(sub.expires_at)
        self.assertEqual(sub.remote_account.metadata["expire_date"], "1405/09/20")
