"""Persist provider observations, retaining the current term's own limits."""

from datetime import timedelta
from decimal import Decimal
from django.utils import timezone


def observe_usage(subscription, used, *, now=None):
    now = now or timezone.now()
    if used is None:
        return
    if subscription.imported_at and subscription.first_usage_at is None:
        return
    fields = []
    if used > 0 and subscription.first_usage_at is None:
        subscription.first_usage_at = now
        fields.append("first_usage_at")
    if subscription.first_usage_at and now <= subscription.first_usage_at + timedelta(
        days=4
    ):
        subscription.first_four_days_usage_gb = used
        fields.append("first_four_days_usage_gb")
    if fields:
        subscription.save(update_fields=fields)


def total_days(subscription):
    remote = getattr(subscription, "remote_account", None)
    metadata = (remote.metadata or {}) if remote else {}
    snapshot = metadata.get("current_term_days")
    if snapshot:
        return Decimal(str(snapshot))
    plan = subscription.plan
    if not plan or not plan.duration_value:
        return None
    factor = {"days": 1, "weeks": 7, "months": 30, "years": 365}.get(plan.duration_unit)
    return Decimal(plan.duration_value * factor) if factor else None
