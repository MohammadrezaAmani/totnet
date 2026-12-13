"""
Profile Handler for Multi-Tenant VPN Bot
Handles user profile management and statistics
"""

import logging
from asyncio import sleep
import re
from datetime import date
from html import escape

import jdatetime
from asgiref.sync import sync_to_async

from aiogram import types
from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import UserProfile
from apps.bot.models import BotState
from apps.subscriptions.models import Subscription, SubscriptionClaim
from apps.referrals.selectors import reward_summary

from .base import BaseHandler
from utils.phone import normalize_iranian_phone, is_valid_iranian_phone

logger = logging.getLogger(__name__)


def _profile_pill_message(remaining: int) -> str:
    """Legacy caller compatibility: profile completion no longer promises a reward."""
    return "✅ پروفایل شما تکمیل شد."


class ProfileHandler(BaseHandler):
    """Handle user profile operations"""

    DEVICE_LABELS = {
        UserProfile.DeviceType.IPHONE: "آیفون",
        UserProfile.DeviceType.ANDROID_SAMSUNG: "اندروید _ سامسونگ",
        UserProfile.DeviceType.ANDROID_OTHER: "اندروید _ شیائومی و سایر",
        UserProfile.DeviceType.WINDOWS: "ویندوز",
        UserProfile.DeviceType.MACOS: "مکینتاش",
        UserProfile.DeviceType.LINUX: "لینوکس",
    }

    async def show_my_profile(self, callback: types.CallbackQuery):
        user, _ = await self.get_or_create_user(callback.from_user)

        text, keyboard = await self.profile_view(user)
        await self.render_navigation(callback.message.chat.id,user,text,keyboard,source_message_id=callback.message.message_id)
        await callback.answer()

    async def profile_view(self, user):
        now = timezone.now()
        subscription_count = await (
            Subscription.objects.filter(
                (Q(user=user, is_gift=False) | Q(owner=user)),
                brand=self.brand,
                status=Subscription.SubscriptionStatus.ACTIVE,
            )
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .acount()
        )
        pending_claim_count = await SubscriptionClaim.objects.filter(
            user=user, brand=self.brand, status=SubscriptionClaim.Status.PENDING
        ).acount()
        rewards = await reward_summary(user_id=user.pk, brand_id=self.brand.pk)
        profile, _ = await UserProfile.objects.aget_or_create(user=user)
        from apps.accounts.profile_policy import completion_fields
        required_fields = await sync_to_async(completion_fields)(self.brand.pk)
        values = {"birth_date": user.birth_date, "phone": user.phone_number,
                  "locations": profile.living_location}
        profile_complete = bool(user.full_name and all(values[f] for f in required_fields))
        completion_notice = "" if profile_complete else "پروفایل خود را تکمیل کنید\n\n"

        from apps.orders.models import Wallet

        try:
            wallet = await Wallet.objects.aget(user=user, brand=self.brand)
            wallet_balance = wallet.balance
        except Wallet.DoesNotExist:
            wallet_balance = 0

        text = ("👤 <b>پروفایل من</b>\n"
            f"نام: {escape(user.full_name or user.first_name or 'ثبت نشده')}\n"
            f"🔬 مدرک پزشک: {escape(rewards['level_title'])}\n\n"
            + completion_notice
            + "<b>وضعیت حساب</b>\n"
            + f"🩺 اشتراک فعال: {subscription_count}\n"
            + (f"⏳ در انتظار بررسی: {pending_claim_count}\n" if pending_claim_count else '')
            + f"💰 کیف پول: {self.format_price(wallet_balance,self.brand.currency)}")

        keyboard = self.create_keyboard([
            [{"text":"✏️ ویرایش/تکمیل پروفایل","callback_data":"edit_profile"}],
            [{"text":"📱 اشتراک‌های من","callback_data":"my_subscriptions"},
             {"text":"👥 معرفی دوستان","callback_data":"referral_system"}],
            [{"text":"➕ ثبت اشتراک های فعلی","callback_data":"register_existing_subscription"},
             {"text":"🎯 نحوه کسب امتیاز","callback_data":"how_to_earn"}],
            [{"text":"💰 کیف پول","callback_data":"wallet"},
             {"text":"🔙 بازگشت","callback_data":"main_menu"}],
        ])

        return text, keyboard

    async def edit_profile(self, callback: types.CallbackQuery):
        user, _ = await self.get_or_create_user(callback.from_user)

        await self.update_user_state(
            user, BotState.StateType.PROFILE_EDIT, {"step": "menu"}
        )

        text, keyboard = self.profile_edit_menu()

        await self._render(callback, text, keyboard)
        await callback.answer()

    def profile_edit_menu(self):
        text = """
✏️ ویرایش و تکمیل پروفایل

کدام بخش را می‌خواهید تغییر دهید یا تکمیل کنید؟
        """

        keyboard = self.create_keyboard([
            [
                {"text": "🎂 تاریخ تولد", "callback_data": "edit_birth_date"},
                {"text": "👨‍💼 نام کامل", "callback_data": "edit_full_name"},
            ],
            [
                {"text": "📱 شماره تلفن", "callback_data": "edit_phone"},
                {"text": "📍 استان محل زندگی", "callback_data": "edit_locations"},
            ],
            [
                {"text": "📱 دستگاه‌ها", "callback_data": "edit_device"},
            ],
            [{"text": "🔙 بازگشت", "callback_data": "my_profile"}],
        ])

        return text, keyboard

    async def show_device_options(self, callback):
        user, _ = await self.get_or_create_user(callback.from_user)
        profile, _ = await UserProfile.objects.aget_or_create(user=user)
        selected = profile.devices or (
            [profile.device_type] if profile.device_type else []
        )
        rows = [
            [
                {
                    "text": ("✅ " if value in selected else "") + label,
                    "callback_data": f"set_device_{value}",
                }
            ]
            for value, label in self.DEVICE_LABELS.items()
        ]
        rows.append([{"text": "🔙 بازگشت", "callback_data": "edit_profile"}])
        await self._render(
            callback,
            "📱 <b>دستگاه‌ها</b>\n\nمی‌توانید چند دستگاه انتخاب کنید؛ با انتخاب مجدد، دستگاه حذف می‌شود.",
            self.create_keyboard(rows),
        )
        await callback.answer()

    async def set_device_type(self, callback, device_type):
        if device_type not in self.DEVICE_LABELS:
            await callback.answer("دستگاه نامعتبر است.", show_alert=True)
            return
        user, _ = await self.get_or_create_user(callback.from_user)
        await self._toggle_device(user.pk, device_type)
        await self.show_device_options(callback)

    @sync_to_async
    def _toggle_device(self, user_id, device_type):
        from django.db import transaction

        with transaction.atomic():
            profile, _ = UserProfile.objects.select_for_update().get_or_create(
                user_id=user_id
            )
            selected = profile.devices or (
                [profile.device_type] if profile.device_type else []
            )
            profile.devices = (
                [d for d in selected if d != device_type]
                if device_type in selected
                else selected + [device_type]
            )
            profile.device_type = profile.devices[0] if profile.devices else None
            profile.save(update_fields=["devices", "device_type", "updated_at"])

    FIELD_PROMPTS = {
        "full_name": "👤 نام و نام خانوادگی خود را وارد کنید:",
        "birth_date": "🎂 تاریخ تولدتان را به صورت سال/ماه/روز وارد کنید.\nبرای تبریک این روز زیبا\n\nمثال: ۱۳۷۶/۰۹/۱۱",
        "phone": "📱 شماره موبایل خود را وارد کنید.\nدر صورت نیاز به اطلاع‌رسانی‌های ضروری در شرایط خاص\n\nمثال: ۰۹۱۲۳۴۵۶۷۸۹",
        "locations": "📍 نام استان محل زندگی خود را وارد کنید.\nجهت تشخیص زودتر اختلالات منطقه‌ای، در صورت تجمیع گزارش کاربران در یک محل",
    }
    COMPLETION_FIELDS = ("birth_date", "phone", "locations")

    async def begin_completion(self, callback):
        user, _ = await self.get_or_create_user(callback.from_user)
        from apps.accounts.profile_policy import completion_fields
        fields = await sync_to_async(completion_fields)(self.brand.pk)
        if not user.full_name:fields=("full_name",)+tuple(fields)
        first_field = fields[0]
        await self.update_user_state(user, BotState.StateType.PROFILE_EDIT)
        await self.update_user_state(
            user,
            BotState.StateType.PROFILE_EDIT,
            {"completion_flow": True, "completion_fields": list(fields), "field": first_field, "step": "waiting_input"},
        )
        await self._render(
            callback,
            self.FIELD_PROMPTS[first_field],
            self.get_back_keyboard("edit_profile"),
        )
        await callback.answer()

    async def request_field_update(self, callback, field):
        if field not in self.FIELD_PROMPTS:
            await callback.answer("فیلد نامعتبر است.")
            return
        user, _ = await self.get_or_create_user(callback.from_user)
        from apps.accounts.profile_policy import completion_fields
        fields = await sync_to_async(completion_fields)(self.brand.pk)
        first_field = fields[0]
        await self.update_user_state(user, BotState.StateType.PROFILE_EDIT)
        await self.update_user_state(
            user,
            BotState.StateType.PROFILE_EDIT,
            {"field": field, "step": "waiting_input"},
        )
        await self._render(
            callback, self.FIELD_PROMPTS[field], self.get_back_keyboard("edit_profile")
        )
        await callback.answer()

    async def handle_profile_contact(self, message, user, state):
        if (
            state.state_data.get("field") != "phone"
            or message.contact.user_id != message.from_user.id
        ):
            await message.reply("لطفاً شماره تلفن خودتان را ارسال کنید.")
            return
        await self._save_field(message, user, state, message.contact.phone_number)

    async def handle_profile_field_message(self, message, user, state):
        await self._save_field(message, user, state, (message.text or "").strip())

    async def _save_field(self, message, user, state, value):
        if state.state_data.get("step") != "waiting_input":
            await message.reply("بخش موردنظر را از منوی ویرایش پروفایل انتخاب کنید.")
            return
        field = state.state_data.get("field")
        error = None
        profile = None
        if field == "full_name":
            if not 2 <= len(value) <= 255:
                error = "نام باید بین ۲ تا ۲۵۵ کاراکتر باشد."
            else:
                user.full_name = value
        elif field == "birth_date":
            try:
                normalized = value.translate(
                    str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
                )
                year, month, day = map(int, re.split(r"[/\-.]", normalized))
                born = (
                    jdatetime.date(year, month, day).togregorian()
                    if year < 1700
                    else date(year, month, day)
                )
                if born > timezone.localdate() or born.year < 1900:
                    raise ValueError()
                user.birth_date = born
            except (ValueError, OverflowError):
                error = "تاریخ تولد معتبر نیست؛ آن را به شکل سال/ماه/روز وارد کنید."
        elif field == "phone":
            phone = normalize_iranian_phone(value)
            if not is_valid_iranian_phone(phone):
                error = "شماره تلفن معتبر نیست."
            else:
                user.phone_number = phone
        elif field == "locations":
            province = value.strip()
            if "\n" in province or not 2 <= len(province) <= 100:
                error = "فقط نام استان محل زندگی را در یک خط وارد کنید."
            else:
                profile, _ = await UserProfile.objects.aget_or_create(user=user)
                profile.living_location = province
        else:
            error = "ابتدا فیلد موردنظر را از منو انتخاب کنید."
        if error:
            await self.send_profile_prompt(
                message.chat.id,
                user,
                f"❌ {error}",
                self.get_back_keyboard("edit_profile"),
            )
            return
        if profile:
            await profile.asave(
                update_fields=["living_location", "updated_at"]
            )
        else:
            field_name = {"phone": "phone_number"}.get(field, field)
            await user.asave(update_fields=[field_name, "updated_at"])
        from apps.accounts.profile_policy import completion_fields, resume_paid_orders
        fields = tuple(state.state_data.get("completion_fields") or await sync_to_async(completion_fields)(self.brand.pk))
        await sync_to_async(resume_paid_orders)(user.pk, self.brand.pk)
        if (
            state.state_data.get("completion_flow")
            and field in fields[:-1]
        ):
            next_field = fields[fields.index(field) + 1]
            await self.update_user_state(
                user,
                BotState.StateType.PROFILE_EDIT,
                {"completion_flow": True, "completion_fields": list(fields), "field": next_field, "step": "waiting_input"},
            )
            await self.send_profile_prompt(
                message.chat.id,
                user,
                self.FIELD_PROMPTS[next_field],
                self.get_back_keyboard("edit_profile"),
            )
            return
        await self.clear_previous_keyboard(message.chat.id, user)
        await self.update_user_state(user, BotState.StateType.PROFILE_EDIT)
        await self.update_user_state(user, BotState.StateType.PROFILE_EDIT, {"step": "menu"})
        await self.send_profile_prompt(
            message.chat.id, user, "✅ پروفایل شما ذخیره شد.", None
        )
        saved_screen = (await self.get_user_state(user)).last_message_id
        await sleep(2)
        current = await self.get_user_state(user)
        if (current.last_message_id != saved_screen
                or current.current_state != BotState.StateType.PROFILE_EDIT
                or current.state_data != {"step": "menu"}):
            return
        await self.update_user_state(user, BotState.StateType.MAIN_MENU)
        text, keyboard = await self.profile_view(user)
        await self.render_navigation(message.chat.id, user, text, keyboard)

    async def _render(self, callback, text, keyboard):
        """Edit and remember the real active card, including a replacement ID."""
        user, _ = await self.get_or_create_user(callback.from_user)
        return await self.render_navigation(callback.message.chat.id,user,text,keyboard,
            source_message_id=callback.message.message_id)

    async def _render_message(self, message, text, keyboard):
        """Replace user message context with single bot message"""
        try:
            await self.send_message_with_keyboard(message.chat.id, text, keyboard)
        except Exception as e:
            logger.warning(f"render_message failed: {e}")
