"""Presentation only: credit eligibility and checkout arithmetic remain authoritative."""
from decimal import Decimal
from apps.orders.pricing import checkout_payable_price


async def hardening_ids(user, brand_id, plans):
    from apps.orders.models import Order
    from apps.brands.models import BrandConfiguration
    from apps.vpn_providers.models import VPNProvider
    if not await Order.objects.filter(user=user, brand_id=brand_id, status='completed',
                                      original_price__gt=0).exclude(order_type='reward_redemption').aexists():
        return set()
    custom = await BrandConfiguration.objects.filter(brand_id=brand_id).values_list('custom_fields', flat=True).afirst() or {}
    rule = custom.get('free_plan_hardening', {}) if isinstance(custom, dict) else {}
    if rule is False:
        return set()
    rule = rule if isinstance(rule, dict) else {}
    if rule.get('enabled', True) is False:
        return set()
    excluded = set(map(str, rule.get('disabled_provider_ids', [])))
    async for provider in VPNProvider.objects.filter(brand_id=brand_id, pk__in={p.vpn_provider_id for p in plans if p.vpn_provider_id}):
        if (provider.configuration or {}).get('free_plan_hardening', True) is False:
            excluded.add(str(provider.pk))
    categories = rule.get('disabled_services', [])
    return {p.pk for p in plans if p.service_category not in categories
            and str(p.vpn_provider_id) not in excluded and not p.is_trial}


def credit_free(plan, credits, eligible):
    price = plan.discounted_price
    credit = credits.get(plan.currency, Decimal(0))
    return (plan.pk in eligible and price > 0 and credit > 0
            and checkout_payable_price(price, credit, plan.currency) == 0)


def display_pages(plans, credits, eligible, size, *, filtered=False, universe=None, next_plans=()):
    plans = list(plans)
    def chunks(items):
        return [items[i:i+size] for i in range(0,len(items),size)]
    free = [p for p in plans if credit_free(p, credits, eligible)]
    if not free:
        return chunks(plans) or [[]]
    regular = [p for p in plans if not credit_free(p, credits, eligible)]
    if filtered:
        # Hide the smallest credit-free volume per panel/currency in this service.
        minimum = {}
        for p in universe or plans:
            if p.traffic_limit_gb is not None and credit_free(p, credits, eligible):
                key = (p.vpn_provider_id, p.currency)
                minimum[key] = min(minimum.get(key, Decimal('Infinity')), p.traffic_limit_gb)
        free = [p for p in free if p.traffic_limit_gb is None
                or p.traffic_limit_gb != minimum.get((p.vpn_provider_id,p.currency))]
        seen = {p.pk for p in plans}
        # Exactly two real, smallest-volume choices in the next populated range.
        extra = sorted((p for p in next_plans if p.pk not in seen),
                       key=lambda p:(p.traffic_limit_gb, p.display_order, p.pk))[:2]
        deferred = free + extra
    else:
        deferred = free
    return (chunks(regular) + chunks(deferred)) or [[]]
