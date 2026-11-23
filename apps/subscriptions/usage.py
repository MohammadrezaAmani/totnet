"""Render provider usage without assigning an invented unit to unlabelled traffic."""

import re
from decimal import Decimal, InvalidOperation

from django.utils import timezone

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def labelled_traffic_gb(value):
    text = (
        str(value if value is not None else "")
        .translate(_DIGITS)
        .strip()
        .replace(",", "")
        .replace("٫", ".")
        .replace("٬", "")
    )
    match = re.fullmatch(
        r"([0-9]+(?:\.[0-9]+)?)\s*(bytes?|b|[kmgt]i?b|گیگ(?:ابایت)?|مگ(?:ابایت)?)",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    try:
        number = Decimal(match[1])
    except InvalidOperation:
        return None
    unit = match[2].lower()
    factors = {
        "byte": Decimal(1) / 1024**3,
        "bytes": Decimal(1) / 1024**3,
        "b": Decimal(1) / 1024**3,
        "kb": Decimal(1) / 1024**2,
        "kib": Decimal(1) / 1024**2,
        "mb": Decimal(1) / 1024,
        "mib": Decimal(1) / 1024,
        "gb": Decimal(1),
        "gib": Decimal(1),
        "tb": Decimal(1024),
        "tib": Decimal(1024),
        "گیگ": Decimal(1),
        "گیگابایت": Decimal(1),
        "مگ": Decimal(1) / 1024,
        "مگابایت": Decimal(1) / 1024,
    }
    return max(Decimal(0), number * factors[unit])


def connectix_consumption_gb(raw, configuration):
    parsed = labelled_traffic_gb(raw)
    if parsed is not None:
        return parsed
    value = (
        str(raw if raw is not None else "")
        .translate(_DIGITS)
        .strip()
        .replace("٫", ".")
        .replace("٬", "")
        .replace(",", "")
    )
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        return None
    if Decimal(value) == 0:
        return Decimal(0)
    unit = (
        configuration.get("connectix_used_traffic_unit")
        if isinstance(configuration, dict)
        else None
    )
    if not isinstance(unit, str) or unit not in {
        "bytes",
        "KB",
        "MB",
        "GB",
        "KiB",
        "MiB",
        "GiB",
    }:
        return None
    return labelled_traffic_gb(f"{value} {unit}")


def consumed_traffic_gb(subscription):
    """Total consumption in GB or None if Connectix returns an unknown unit."""
    remote = getattr(subscription, "remote_account", None)
    metadata = (remote.metadata or {}) if remote else {}
    if subscription.vpn_provider.provider_type != "connectix":
        return subscription.traffic_used_gb
    parsed = connectix_consumption_gb(
        metadata.get("used_traffic_raw"),
        getattr(subscription.vpn_provider, "configuration", {}) or {},
    )
    if parsed is not None:
        return parsed
    if remote is not None and str(metadata.get("used_traffic_raw", "")).strip() in {
        "0",
        "0.0",
        "0.00",
    }:
        return Decimal(0)
    return None


def remaining_usage(subscription):
    remote = getattr(subscription, "remote_account", None)
    metadata = (remote.metadata or {}) if remote else {}
    used = consumed_traffic_gb(subscription)
    connectix = subscription.vpn_provider.provider_type == "connectix"
    limit = subscription.traffic_limit_gb
    if (
        connectix
        and limit is None
        and getattr(subscription.plan, "plan_type", None) != "unlimited"
    ):
        limit = getattr(subscription.plan, "traffic_limit_gb", None)
    if limit is None:
        traffic = "نامحدود"
    elif used is None:
        traffic = "در انتظار اطلاعات مصرف"
    else:
        traffic = f"{max(Decimal(0), limit - used):.2f} گیگ"
    raw_days = str(metadata.get("remains_days") or "").translate(_DIGITS).strip()
    match = re.fullmatch(r"([\d.]+)\s*(?:days?|روز)?", raw_days, re.IGNORECASE)
    if subscription.status == "expired":
        time_left = "منقضی شده"
    elif connectix and match:
        time_left = f"{Decimal(match[1]):g} روز"
    elif connectix and raw_days:
        time_left = raw_days[:80]
    elif subscription.expires_at:
        seconds = max(
            0, int((subscription.expires_at - timezone.now()).total_seconds())
        )
        days, rest = divmod(seconds, 86400)
        time_left = f"{days} روز و {rest // 3600} ساعت" if seconds else "منقضی شده"
    elif subscription.status == "pending":
        time_left = "در انتظار فعال‌سازی"
    elif subscription.plan.duration_value:
        time_left = "پس از اولین اتصال محاسبه می‌شود"
    else:
        time_left = "نامحدود"
    return traffic, time_left


def is_subscription_expired(subscription, *, now=None):
    """Use provider-reported traffic only when its unit is verified."""
    now = now or timezone.now()
    if subscription.status in {"expired", "cancelled"}:
        return True
    if subscription.expires_at and subscription.expires_at <= now:
        return True
    used = consumed_traffic_gb(subscription)
    return bool(
        used is not None
        and subscription.traffic_limit_gb is not None
        and used >= subscription.traffic_limit_gb
    )
