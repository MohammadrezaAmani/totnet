from decimal import Decimal
from unittest import TestCase

from apps.orders.pricing import checkout_payable_price, checkout_rounded_credit


class CreditPricingTests(TestCase):
    def test_thousand_toman_step(self):
        for currency, scale in (("T", 1), ("IRT", 1), ("IRR", 10)):
            with self.subTest(currency=currency):
                credit = Decimal("84875.40") * scale
                price = Decimal("180000") * scale
                self.assertEqual(
                    checkout_rounded_credit(credit, currency), 84000 * scale
                )
                self.assertEqual(
                    checkout_payable_price(price, credit, currency), 96000 * scale
                )

    def test_round_after_capping_to_price(self):
        self.assertEqual(checkout_rounded_credit(200000, "T", due=180500), 180000)
        self.assertEqual(checkout_payable_price(180500, 200000, "T"), 500)
        self.assertEqual(checkout_payable_price(180000, 200000, "T"), 0)

    def test_no_subthousand_or_negative_debit(self):
        self.assertEqual(checkout_rounded_credit("999.99", "T"), 0)
        self.assertEqual(checkout_rounded_credit("999.99", "T", due=5000), 0)
        self.assertEqual(checkout_rounded_credit(100000, "T", due=999), 0)
        self.assertEqual(checkout_rounded_credit(-100, "T"), 0)
        self.assertEqual(checkout_rounded_credit(100000, "T", due=-100), 0)

    def test_other_currencies_keep_exact_credit(self):
        self.assertEqual(
            checkout_rounded_credit("4.75", "USD", due="3.50"), Decimal("3.50")
        )
        self.assertEqual(
            checkout_payable_price("10.00", "4.75", "USD"), Decimal("5.25")
        )
