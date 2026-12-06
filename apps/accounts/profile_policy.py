"""Shared onboarding and paid-delivery policy; never start a paid term prematurely."""

from django.db import transaction
from .models import User, UserProfile
from apps.brands.models import BrandConfiguration

DEFAULT_FIELDS = ("birth_date", "phone", "locations")


def completion_fields(brand_id):
    config = BrandConfiguration.objects.filter(brand_id=brand_id).first()
    fields = config.purchase_profile_fields if config else []
    return tuple(f for f in (fields or DEFAULT_FIELDS) if f in DEFAULT_FIELDS)


def purchase_profile_ready(user_id, brand_id):
    config = BrandConfiguration.objects.filter(brand_id=brand_id).first()
    if config and not config.require_purchase_profile:
        return True
    user = User.objects.filter(pk=user_id, brand_id=brand_id).first()
    profile = UserProfile.objects.filter(user_id=user_id).first()
    if (
        not user
        or not profile
        or not user.full_name
    ):
        return False
    values = {
        "birth_date": user.birth_date,
        "phone": user.phone_number,
        "locations": profile.living_location,
    }
    return all(values[field] for field in completion_fields(brand_id))


def queue_profile_request(user_id, brand_id):
    from apps.referrals.tasks import _queue_once

    user = User.objects.get(pk=user_id, brand_id=brand_id)
    return _queue_once(
        user=user,
        brand_id=brand_id,
        notification_type="custom",
        dedupe_key=f"purchase-profile:{brand_id}:{user_id}",
        text="👤 برای دریافت اشتراک، پروفایل خود را تکمیل کنید. پس از تأیید پرداخت و تکمیل اطلاعات، اشتراک شما ارسال می‌شود.",
        buttons_data=[
            [
                {
                    "text": "👤 تکمیل پروفایل و دریافت اشتراک",
                    "callback_data": "purchase_complete_profile",
                }
            ]
        ],
        metadata={"event": "purchase_profile_required"},
    )


def resume_paid_orders(user_id, brand_id):
    from apps.orders.models import Order
    from apps.subscriptions.tasks import provision_paid_order

    if not purchase_profile_ready(user_id, brand_id):
        return
    for pk in Order.objects.filter(
        user_id=user_id, brand_id=brand_id, status__in=("paid", "processing")
    ).values_list("pk", flat=True):
        transaction.on_commit(lambda pk=pk: provision_paid_order.delay(pk))
