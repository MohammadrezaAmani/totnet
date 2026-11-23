"""Checkout cash-credit denomination, independent of wallet accounting."""

from decimal import Decimal

# One thousand tomans, expressed in the currency of the order.
CREDIT_STEP_BY_CURRENCY = {
    "T": Decimal("1000"),
    "IRT": Decimal("1000"),
    "IRR": Decimal("10000"),
}


def checkout_rounded_credit(amount, currency, *, due=None):
    """Round down after applying the order cap; never spend the residual credit."""
    value = max(Decimal(str(amount)), Decimal("0"))
    if due is not None:
        value = min(value, max(Decimal(str(due)), Decimal("0")))
    step = CREDIT_STEP_BY_CURRENCY.get(currency)
    return (value // step) * step if step is not None else value


def checkout_payable_price(price, credit, currency):
    price = max(Decimal(str(price)), Decimal("0"))
    return price - checkout_rounded_credit(credit, currency, due=price)
