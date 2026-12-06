from datetime import timedelta
from decimal import Decimal
from django.utils import timezone
from apps.brands.models import BrandConfiguration
from apps.orders.models import Wallet


def customer_plan_order(plans, user):
    config = BrandConfiguration.objects.filter(brand_id=user.brand_id).first()
    if (
        not config
        or config.returning_plan_order == "default"
        or user.created_at > timezone.now() - timedelta(days=30)
    ):
        return plans
    if not Wallet.objects.filter(
        user=user, brand_id=user.brand_id, balance__gt=0
    ).exists():
        return plans
    if config.returning_plan_order == "traffic_desc":
        return sorted(
            plans,
            key=lambda p: (
                -(
                    p.traffic_limit_gb
                    if p.traffic_limit_gb is not None
                    else Decimal("Infinity")
                ),
                p.display_order,
                p.pk,
            ),
        )
    return sorted(plans, key=lambda p: (-p.price, p.display_order, p.pk))
