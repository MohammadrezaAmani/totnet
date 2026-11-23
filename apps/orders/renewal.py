"""Do not route renewal orders into new-account provisioning."""

RENEWAL_UNAVAILABLE = (
    "تمدید این اشتراک فعلاً از طریق ربات امکان‌پذیر نیست. با پشتیبانی تماس بگیرید."
)


def is_renewal_order(order):
    return order.order_type == "renewal" or (order.notes or "").startswith(
        "Renewal/re-purchase requested from subscription "
    )
