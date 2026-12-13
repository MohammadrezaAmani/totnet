"""Clinic presentation: display progress never changes financial eligibility."""
from apps.referrals.progress import active_referral_count
from apps.referrals.selectors import pill_progress

WELCOME = '👨🏽‍⚕welcome to  DR.VPN private clinic\n\n🏥اکو سیستمی برای <b>دریافت دائمی بهترین خدمات بدون هزینه</b>🏥'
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
    'register_existing_subscription': ('🩺 ثبت دیگر اشتراک های فعلی', None),
    'onboarding_existing_subscription': ('🩺 ثبت دیگر اشتراک های فعلی', None),
    'onboarding_no_subscription': ('📋 تکمیل پروفایل', 'success'),
    'useful_content': ('📚 آکادمی کلینیک', None),
}

def button_presentation(button):
    if button.get('preserve_presentation'):
        return button['text'], button.get('style')
    text, style = BUTTONS.get(button.get('callback_data'), (button['text'], None))
    return text, button.get('style') or style

def progress_bar(count):
    try:
        count = max(0, int(count))
    except (ValueError, TypeError, OverflowError):
        count = 0
    percent = min(100, count * 8)
    # 25 narrow cells keep every 8% step exact without a wide emoji row.
    filled = percent // 4
    return percent, '▰' * filled + '▱' * (25 - filled)

async def account_progress(user, brand):
    count = await active_referral_count(user.pk, brand.pk)
    percent, bar = progress_bar(count)
    pills = await pill_progress(user_id=user.pk,brand_id=brand.pk)
    slots = int(pills['outstanding']) % 3
    return (f'🧬 رایگان شدن دائمی خدمات: {percent}٪ پیشرفت\n'
            f'<code>{bar}</code>\n'
            f'📦 جعبه قرص: ({slots}/۳) · فقط {str(pills["remaining"]).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))} قرص تا نقد شدن کامل جعبه')


