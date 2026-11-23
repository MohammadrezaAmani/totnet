"""Display helpers for challenge progress notifications."""

import math
from datetime import datetime

from django.utils import timezone


def persian_number(value) -> str:
    return str(value).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def format_time_remaining(ends_at: datetime) -> str:
    seconds = (ends_at - timezone.now()).total_seconds()
    if seconds <= 0:
        return "به پایان رسیده"
    minutes = math.ceil(seconds / 60)
    days, rem = divmod(minutes, 24 * 60)
    hours, minutes = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days} روز")
    if hours:
        parts.append(f"{hours} ساعت")
    if minutes and not days:
        parts.append(f"{minutes} دقیقه")
    return persian_number(" و ".join(parts)) if parts else "کمتر از یک دقیقه"
