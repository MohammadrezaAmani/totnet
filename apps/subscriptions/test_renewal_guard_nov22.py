from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase

from apps.orders.renewal import is_renewal_order
from apps.subscriptions.usage import connectix_consumption_gb, remaining_usage


class RenewalAndUsageTests(SimpleTestCase):
    def test_legacy_renewal_and_gift_are_recognized(self):
        self.assertTrue(
            is_renewal_order(SimpleNamespace(order_type="renewal", notes=None))
        )
        self.assertTrue(
            is_renewal_order(
                SimpleNamespace(
                    order_type="gift",
                    notes="Renewal/re-purchase requested from subscription 7; selected plan 9.",
                )
            )
        )
        self.assertFalse(is_renewal_order(SimpleNamespace(order_type="gift", notes="")))

    def test_usage_requires_known_unit(self):
        self.assertIsNone(connectix_consumption_gb("12", {}))
        self.assertEqual(
            connectix_consumption_gb("12", {"connectix_used_traffic_unit": "GB"}),
            Decimal(12),
        )
        self.assertEqual(connectix_consumption_gb("۱۲٫۵ GB", {}), Decimal("12.5"))
        self.assertEqual(connectix_consumption_gb("1024 MB", {}), Decimal(1))
        self.assertEqual(connectix_consumption_gb("0", {}), Decimal(0))

    def test_remaining_uses_plan_limit_if_local_limit_missing(self):
        sub = SimpleNamespace(
            remote_account=SimpleNamespace(
                metadata={"used_traffic_raw": "12 GB", "remains_days": "4"}
            ),
            vpn_provider=SimpleNamespace(provider_type="connectix", configuration={}),
            plan=SimpleNamespace(traffic_limit_gb=Decimal(30)),
            traffic_limit_gb=None,
            status="active",
        )
        self.assertEqual(remaining_usage(sub), ("18.00 گیگ", "4 روز"))

    def test_renewal_never_reaches_new_account_service(self):
        from apps.subscriptions.services import provision_order_subscription

        order = SimpleNamespace(order_type="renewal", notes=None)
        with (
            patch("apps.subscriptions.services.Order.objects.select_related") as query,
            patch(
                "apps.subscriptions.services.provision_connectix_subscription",
                new_callable=AsyncMock,
            ) as provision,
        ):
            query.return_value.aget = AsyncMock(return_value=order)
            self.assertIsNone(async_to_sync(provision_order_subscription)(1))
            provision.assert_not_awaited()
