"""
Rewards Handler for Multi-Tenant VPN Bot
Handles loyalty program, achievements, and levels
"""

import logging
import uuid

from aiogram import types
from asgiref.sync import sync_to_async
from django.db.models import Sum
from apps.orders.services import confirmed_reward_discounts, available_purchase_credit

from apps.referrals.models import (
    RewardAccount,
    RewardPointLedger,
)
from apps.referrals.selectors import referral_level_progress
from apps.referrals.services import (
    AchievementClaimError,
    RewardRedemptionError,
    claim_user_achievement,
    redeem_reward_service,
    refresh_user_achievements,
)

from utils.display_numbers import format_point_count

from .base import BaseHandler

logger = logging.getLogger(__name__)


class RewardsHandler(BaseHandler):
    """Handle rewards, achievements, and loyalty programs"""

    async def show_rewards(self, callback: types.CallbackQuery):
        """Show the medical grade and the current three-point cash box."""
        user, _ = await self.get_or_create_user(callback.from_user)
        progress_data = await referral_level_progress(
            user_id=user.pk, brand_id=self.brand.pk
        )
        current = progress_data["current_level"]
        level_name = f"{current.badge} {current.name}" if current else "در حال تعیین"

        from apps.referrals.models import ReferralReward

        spent_discounts = await sync_to_async(confirmed_reward_discounts)(
            user_id=user.pk, brand_id=self.brand.pk
        )
        open_box = await ReferralReward.objects.filter(
            user=user,
            brand=self.brand,
            reward_type__in=["normal_point", "profile_point"],
            status=ReferralReward.RewardStatus.PROCESSED,
            is_cashed_out=False,
        ).aaggregate(total=Sum("amount"))
        box_points = open_box["total"] or 0
        from apps.orders.models import Wallet
        wallet_cash = await Wallet.objects.filter(user_id=user.pk,brand_id=self.brand.pk,
            currency=self.brand.currency).values_list('balance',flat=True).afirst() or 0
        pills_needed = 3 - (int(box_points) % 3)
        text = f"""
🔬 <b>مدرک پزشک و امتیازات</b>

📦 <b>جعبه قرص</b>
💊 قرص‌های موجود در جعبه فعلی: {int(box_points)}
• تعداد قرص لازم برای نقد شدن کامل جعبه: {pills_needed}
💰 موجودی نقد: {self.format_price(wallet_cash, self.brand.currency)}

جمع ارزش هر ۳ قرص = یک امتیاز نقدی

🔬 <b>مدرک پزشکی:</b> {level_name}
با فعالیت بیشتر و افزایش اعتبار شما در این جامعه، دسترسی به مزایای بیشتر، جالب و مفیدی برای شما باز میشود!
حتی فکرشم نمیکنی!

🧾 <b>جمع کل تخفیفات نقدی خرج‌شده:</b> {self.format_price(spent_discounts, self.brand.currency)}
        """

        keyboard = self.create_keyboard(
            [
                [
                    {
                        "text": "🎯 نحوه کسب امتیاز و رایگان‌شدن خدمات",
                        "callback_data": "how_to_earn",
                    }
                ],
                [{"text": "👥 معرفی دوستان", "callback_data": "referral_system"}],
                [{"text": "🔙 بازگشت", "callback_data": "main_menu"}],
            ]
        )
        try:
            await self.edit_message_with_keyboard(
                callback.message.chat.id, callback.message.message_id, text, keyboard
            )
        except Exception as exc:
            logger.warning("Could not edit rewards message: %s", exc)
            await self.send_message_with_keyboard(callback.message.chat.id, text, keyboard)
        await callback.answer()

    async def redeem_reward(self, callback: types.CallbackQuery, request_key: str):
        """Redeem completed points once and start provisioning the reward order."""
        user, _ = await self.get_or_create_user(callback.from_user)
        try:
            key = uuid.UUID(hex=request_key)
            await sync_to_async(redeem_reward_service)(
                user_id=user.pk, brand_id=self.brand.pk, request_key=key
            )
        except (ValueError, RewardRedemptionError) as exc:
            await callback.answer(str(exc) if isinstance(exc, RewardRedemptionError) else "درخواست نامعتبر است.", show_alert=True)
            return
        except Exception as exc:
            logger.error("Reward redemption failed (%s)", type(exc).__name__)
            await callback.answer("❌ دریافت جایزه انجام نشد.", show_alert=True)
            return

        await callback.answer("✅ امتیازها ثبت شد؛ اشتراک در حال فعال‌سازی است.")
        await self.edit_message_with_keyboard(
            callback.message.chat.id,
            callback.message.message_id,
            "✅ جایزه ثبت شد و اشتراک در صف فعال‌سازی قرار گرفت. وضعیت را از بخش «اشتراک‌های من» ببینید.",
            self.create_keyboard([[{"text": "📱 اشتراک‌های من", "callback_data": "my_subscriptions"}], [{"text": "🎁 امتیازها", "callback_data": "rewards"}]]),
        )

    async def show_achievements(
        self, callback: types.CallbackQuery, page: int = 1, answer_callback: bool = True
    ):
        """Show configured achievements, real progress, and claimable rewards."""
        user, _ = await self.get_or_create_user(callback.from_user)
        achievements = await sync_to_async(
            refresh_user_achievements, thread_sensitive=True
        )(user_id=user.pk, brand_id=self.brand.pk)
        if not achievements:
            text = "🏅 برای این برند هنوز دستاوردی پیکربندی نشده است."
            rows = [[{"text": "🔙 بازگشت", "callback_data": "rewards"}]]
        else:
            requirement_labels = {
                "referrals": "معرفی",
                "conversions": "خرید دوستان",
                "purchases": "خرید",
                "lifetime_points": "تمام امتیازات کسب‌شده",
                "total_spent": "مجموع خرید",
                "wallet_deposits": "شارژ کیف پول",
            }
            lines = ["🏅 <b>دستاوردهای شما</b>"]
            rows = []
            per_page = 8
            page = max(1, page)
            total_pages = max(1, (len(achievements) + per_page - 1) // per_page)
            page = min(page, total_pages)
            visible = achievements[(page - 1) * per_page : page * per_page]
            for item in visible:
                achievement = item.achievement
                requirements = achievement.requirements or {}
                target = "، ".join(
                    f"{requirement_labels.get(key, key)}: {value}"
                    for key, value in requirements.items()
                ) or "بدون شرط تعریف‌شده"
                reward = []
                if achievement.reward_points:
                    reward.append(f"{format_point_count(achievement.reward_points)} امتیاز")
                if achievement.reward_amount:
                    reward.append(
                        f"{format_point_count(achievement.reward_amount)} {self.brand.currency} کیف پول"
                    )
                reward_text = " + ".join(reward) or "نشان افتخاری"
                if item.is_completed and not item.reward_claimed and reward:
                    status = "✅ تکمیل شده"
                    rows.append(
                        [{"text": f"🎁 دریافت {achievement.name}", "callback_data": f"claim_achievement_{achievement.pk}"}]
                    )
                elif item.is_completed:
                    status = "✅ دریافت شده" if item.reward_claimed else "✅ تکمیل شده"
                else:
                    status = f"📈 پیشرفت {format_point_count(item.progress)}%"
                claim_text = f"؛ دفعات دریافت {item.claim_count}" if achievement.is_repeatable and item.claim_count else ""
                lines.append(
                    f"\n<b>{achievement.name}</b> — {status}{claim_text}\n"
                    f"شرط: {target}\nپاداش: {reward_text}"
                )
            text = "\n".join(lines)
            if page > 1:
                rows.append([{"text": "⬅️ قبلی", "callback_data": f"achievements_page_{page - 1}"}])
            if page < total_pages:
                rows.append([{"text": "بعدی ➡️", "callback_data": f"achievements_page_{page + 1}"}])
            rows.append([{"text": "🎁 امتیازها", "callback_data": "rewards"}])
            text = f"{text}\n\nصفحه {page} از {total_pages}"
        keyboard = self.create_keyboard(rows)
        try:
            await self.edit_message_with_keyboard(
                callback.message.chat.id, callback.message.message_id, text, keyboard
            )
        except Exception:
            await self.send_message_with_keyboard(
                callback.message.chat.id, text, keyboard
            )
        if answer_callback:
            await callback.answer()

    async def claim_achievement(self, callback: types.CallbackQuery, achievement_id: int):
        """Claim a completed achievement once, with a database idempotency lock."""
        user, _ = await self.get_or_create_user(callback.from_user)
        try:
            await sync_to_async(claim_user_achievement, thread_sensitive=True)(
                user_id=user.pk,
                brand_id=self.brand.pk,
                achievement_id=achievement_id,
            )
        except AchievementClaimError:
            await callback.answer("این پاداش آمادهٔ دریافت نیست یا قبلاً دریافت شده است.", show_alert=True)
            return
        except Exception as exc:
            logger.error("Achievement claim failed (%s)", type(exc).__name__)
            await callback.answer("❌ دریافت پاداش انجام نشد.", show_alert=True)
            return
        await callback.answer("✅ پاداش دستاورد به حسابتان اضافه شد.")
        await self.show_achievements(callback, answer_callback=False)

    async def show_how_to_earn(self, callback: types.CallbackQuery):
        text = """👨🏾‍⚕️<b>شما عضو این کادر پزشکی هستید ، پس در سودی که باعثش هستید سهیم خواهید بود!</b>

🦠هرکاربری که معرفی میکنی ، با هربار خرید اون ، بخش عادلانه ای از <b>سود</b> اون خرید به شما تعلق میگیره!

🩻تا هر زمان که کاربر معرفی شده از خدمات ما استفاده میکنه،با هر خریدش یک قرص دریافت میکنید.نه یکبار و نه مقدار ثابت،<b>شما کاملا سهیم هستید</b>

💊با پر شدن جعبه قرص شما، <b>جمع ارزش قرص های داخل جعبه</b> ، نقد شده و به کیف پول نقدی شما منتقل میشود!
💉شما در خرید های خودت از این امتیازات استفاده میکنی و مبلغ دریافت خدماتت برای همیشه صفر میشه!

👨🏾‍⚕️سهم دکتر ساخت این سیستم بود،
و تو فقط کافیه با ربات و اتفاقات داخلش پیش بری و فعالیت کافی و مداومی داشته باشی!"""
        keyboard = self.create_keyboard(
            [
                [{"text": "یک تجویز مهم!", "callback_data": "important_prescription", "style": "success"}],
                [{"text": "👥 معرفی دوستان", "callback_data": "referral_system"}],
                [{"text": "🏆 چالش‌های فعال", "callback_data": "active_challenges"}],
                [{"text": "🔙 بازگشت", "callback_data": "rewards"}],
                [{"text": "🩺 منوی اصلی", "callback_data": "main_menu"}],
            ]
        )
        try:
            await self.edit_message_with_keyboard(
                callback.message.chat.id, callback.message.message_id, text, keyboard
            )
        except Exception as exc:
            logger.warning("Could not edit reward help message: %s", exc)
            await self.send_message_with_keyboard(callback.message.chat.id, text, keyboard)
        await callback.answer()

    async def show_important_prescription(self, callback: types.CallbackQuery):
        text = ("دیر یا زود برای همیشه هزینه هات صفر میشه ، لینکت فقط به افراد نزدیک و مطمئنت هدیه بده!\n\n"
                "افرادی که پر مصرفند و افرادی که دوستای زیادی دارند برای معرفیت مفید تر هستند!😉")
        keyboard = self.create_keyboard([
            [{"text":"معرفی دوستان","callback_data":"referral_system","style":"success","preserve_presentation":True}],
            [{"text":"منو اصلی","callback_data":"main_menu","preserve_presentation":True}],
        ])
        await self.render_navigation(callback.message.chat.id,
            (await self.get_or_create_user(callback.from_user))[0], text, keyboard,
            source_message_id=callback.message.message_id)
        await callback.answer()

    async def show_leaderboard(self, callback: types.CallbackQuery):
        """Show top users leaderboard"""
        user, _ = await self.get_or_create_user(callback.from_user)
        account = await RewardAccount.objects.filter(user=user, brand=self.brand).afirst()
        user_points = account.lifetime_points if account else 0
        top_accounts = []
        async for item in RewardAccount.objects.filter(brand=self.brand).select_related("user").order_by("-lifetime_points", "created_at")[:10]:
            top_accounts.append(item)

        text = """
🏆 جدول امتیازات

<b>۱۰ نفر برتر:</b>
"""

        for top_account in top_accounts:
            is_you = " (شما)" if top_account.user_id == user.id else ""
            rank = await RewardAccount.objects.filter(
                brand=self.brand,
                lifetime_points__gt=top_account.lifetime_points,
            ).acount() + 1
            rank_medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank, f"{rank}️⃣")
            text += f"\n{rank_medal} {top_account.user.username}{is_you}\n"
            text += f"   📊 {format_point_count(top_account.lifetime_points)} امتیاز\n"

        user_position = await RewardAccount.objects.filter(
            brand=self.brand, lifetime_points__gt=user_points
        ).acount()
        user_position += 1

        text += f"""

👤 <b>شما:</b>
📍 رتبه: {user_position}
📊 تمام امتیازات کسب‌شده: {format_point_count(user_points)}

💡 رتبه بر اساس مجموع امتیازات ثبت‌شده محاسبه می‌شود.
        """

        keyboard = self.create_keyboard(
            [
                [{"text": "🎯 نحوه کسب امتیاز", "callback_data": "how_to_earn"}],
                [{"text": "🔙 بازگشت", "callback_data": "rewards"}],
            ]
        )

        try:
            await self.edit_message_with_keyboard(
                callback.message.chat.id, callback.message.message_id, text, keyboard
            )
        except Exception as e:
            logger.warning(f"Could not edit message: {e}")
            await self.send_message_with_keyboard(
                callback.message.chat.id, text, keyboard
            )

        await callback.answer()

    def _create_progress_bar(self, percentage: int, length: int = 10) -> str:
        """Create a visual progress bar"""
        filled = int(length * percentage / 100)
        empty = length - filled
        bar = "█" * filled + "░" * empty
        return f"[{bar}]"
