"""Challenge settings shared by text, checkout and execution."""

from apps.brands.models import BrandConfiguration

TARGET_DAYS = {1: 2, 2: 2, 4: 3, 5: 4, 8: 5}


def duration_for(tier):
    return (
        tier.duration_days
        or TARGET_DAYS.get(tier.target_referrals)
        or tier.program.duration_days
    )


def challenges_open(brand_id):
    config = BrandConfiguration.objects.filter(brand_id=brand_id).first()
    return not config or (not config.migration_mode and config.referral_system_enabled)


def require_challenges_open(brand_id):
    if not challenges_open(brand_id):
        from .gamification import ChallengeError

        raise ChallengeError(
            "معرفی دوستان و ثبت‌نام چالش فعلاً در دوره انتقال کاربران غیرفعال است."
        )
