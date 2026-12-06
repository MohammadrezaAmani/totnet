"""Chosen release defaults, applied once so subsequent admin edits are preserved."""
from django.db import transaction
from apps.brands.models import BrandConfiguration
from apps.referrals.models import ChallengeProgram, NotificationRule

VERSION='dec04_final_defaults_v1'
RULES=(
    ('پیگیری تکمیل ثبت‌نام بدون خرید','joined',1440,'profile_only',
     'اگر برای انتخاب سرویس یا اولین خرید راهنمایی می‌خواهید، پشتیبانی در دسترس شماست.', 'support','پشتیبانی'),
    ('کمک به کاربر بدون مشاهده اتصال','first_active_subscription',5760,'not_connected',
     'هنوز استفاده‌ای از سرویس شما ثبت نشده است. اگر در نصب یا اتصال مشکلی دارید، راهنمای آکادمی و پشتیبانی در دسترس شماست.', 'support','کمک برای اتصال'),
    ('کمک به کاربر کم‌مصرف','first_active_subscription',5760,'low_usage',
     'اگر هنگام استفاده از سرویس مشکلی داشتید، می‌توانید برای بررسی اتصال و برنامه با پشتیبانی صحبت کنید.', 'support','بررسی اتصال'),
    ('یادآوری معرفی پس از خرید','first_purchase',10080,'no_referrals',
     'با معرفی دوستان نزدیک و مطمئن خود می‌توانید از امتیاز خریدهای واجد شرایط استفاده کنید. جزئیات و شرایط در بخش معرفی دوستان است.', 'referral_system','معرفی دوستان'),
)

@transaction.atomic
def apply_defaults(brand):
    config,_=BrandConfiguration.objects.select_for_update().get_or_create(brand=brand)
    fields=dict(config.custom_fields or {})
    if fields.get('release_policy')==VERSION:return False
    config.returning_plan_order='traffic_desc'
    config.low_usage_gb=1
    config.require_purchase_profile=True
    config.purchase_profile_fields=['birth_date','phone','locations']
    config.challenge_gifts_count=False
    config.allow_manual_referrer=True
    # Migration mode is deliberately not switched off by installation.
    fields['release_policy']=VERSION
    config.custom_fields=fields
    config.save()
    ChallengeProgram.objects.filter(brand=brand).update(offer_trigger='successful_referrals',
        offer_delay_minutes=1440,offer_referral_target=3)
    for name,trigger,delay,audience,text,action,label in RULES:
        NotificationRule.objects.get_or_create(brand=brand,name=name,defaults={
            'trigger':trigger,'delay_minutes':delay,'audience':audience,'message':text,
            'button_action':action,'button_text':label,'kind':'custom','is_active':True})
    return True
