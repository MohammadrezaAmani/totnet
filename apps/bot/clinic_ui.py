"""Clinic presentation: display progress never changes financial eligibility."""
from aiogram import types
from apps.brands.models import BrandConfiguration
from apps.referrals.models import Referral
from apps.referrals.selectors import pill_progress

WELCOME = '🩺 خوش آمدید به DR.VPN private clinic\n\nاکو سیستمی برای دریافت دائمی بهترین خدمات بدون هزینه'
QUICK_LABELS = {'🩺 منوی اصلی': 'main_menu', '👤 پروفایل من': 'my_profile',
                '💊 اشتراک‌های من': 'my_subscriptions', '🛟 پشتیبانی': 'support'}
BUTTONS = {
    'purchase_subscription': ('💊 خرید اشتراک', 'success'),
    'my_profile': ('👤 پروفایل من', None),
    'my_subscriptions': ('💊 اشتراک‌های من', None),
    'rewards': ('🔬 مدرک پزشک و امتیازات', None),
    'support': ('🩹 پشتیبانی', None),
    'referral_system': ('👥 معرفی دوستان', None),
    'main_menu': ('🩺 منوی اصلی', None),
    'register_existing_subscription': ('🩺 ثبت اشتراک فعلی', None),
    'onboarding_existing_subscription': ('🩺 ثبت اشتراک فعلی', None),
    'onboarding_no_subscription': ('📋 تکمیل پروفایل', 'primary'),
    'useful_content': ('📚 آکادمی کلینیک', None),
}

def button_presentation(button):
    text, style = BUTTONS.get(button.get('callback_data'), (button['text'], None))
    return text, button.get('style') or style

def progress_bar(count, target=15):
    try: target = max(1, min(int(target), 10000))
    except (ValueError, TypeError, OverflowError): target = 15
    percent = min(100, max(0, int(count) * 100 // target))
    filled = percent // 10
    return percent, '🟩' * filled + '⬜' * (10-filled)

async def account_progress(user, brand):
    config = await BrandConfiguration.objects.filter(brand_id=brand.pk).afirst()
    target = (config.custom_fields or {}).get('display_progress_target', 15) if config else 15
    count = await Referral.objects.filter(brand_id=brand.pk,referrer_id=user.pk).exclude(status='rejected').acount()
    percent, bar = progress_bar(count, target)
    pills = await pill_progress(user_id=user.pk,brand_id=brand.pk)
    slots = int(pills['outstanding']) % 3
    return (f'🧬 مسیر رایگان شدن دائمی خدمات - حدود {percent}٪ پیشرفت\n'
            f'{bar}\n'
            f'📦 جعبه قرص 💊💊💊 ({slots}/۳) · {pills["remaining"]} امتیاز تا نقد شدن کامل جعبه')


def quick_keyboard():
    labels=list(QUICK_LABELS)
    return types.ReplyKeyboardMarkup(keyboard=[
        [types.KeyboardButton(text=labels[0]),types.KeyboardButton(text=labels[1])],
        [types.KeyboardButton(text=labels[2]),types.KeyboardButton(text=labels[3])],
    ],resize_keyboard=True,is_persistent=True,input_field_placeholder='🩺 خدمات کلینیک را انتخاب کنید')
