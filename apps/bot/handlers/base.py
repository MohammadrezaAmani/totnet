"""
Base handler class for the Multi-Tenant VPN Bot
"""

import logging
from decimal import Decimal, InvalidOperation

from asgiref.sync import sync_to_async
from aiogram import Bot, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from django.core.cache import cache
from django.db.models import Q

from apps.accounts.models import User
from apps.bot.models import BotState
from apps.bot.admission import (
    INVITE_REQUIRED_MESSAGE,
    InvitationRequired,
    registration_allowed,
)
from apps.brands.models import Brand
from apps.orders.services import available_purchase_credit
from apps.orders.pricing import checkout_payable_price

logger = logging.getLogger(__name__)


class BaseHandler:
    """Base class for all bot handlers"""

    def __init__(self, bot: Bot, brand: Brand):
        self.bot = bot
        self.brand = brand

    async def get_or_create_user(
        self,
        telegram_user: types.User,
        use_cache: bool = True,
        cache_ttl: int = 300,
        referral_code: str | None = None,
    ) -> tuple[User, bool]:
        """Get or create user from Telegram user data."""
        CACHE_KEY: str = f"{self.brand.id}:{telegram_user.id}"
        created = False

        if use_cache:
            cached = await cache.aget(CACHE_KEY)
            if cached:
                # Cache only identity, never a serialized ORM instance. Cached model
                # objects made profile/wallet/admin changes appear stale for up to the TTL.
                cached_pk = (
                    cached if isinstance(cached, int) else getattr(cached, "pk", None)
                )
                if cached_pk:
                    try:
                        user = await User.objects.aget(
                            pk=cached_pk, brand=self.brand, telegram_id=telegram_user.id
                        )
                        return user, created
                    except User.DoesNotExist:
                        await cache.adelete(CACHE_KEY)
        user = await User.objects.filter(
            telegram_id=telegram_user.id, brand=self.brand
        ).order_by("pk").afirst()
        if user is None:
            from apps.bot.admission import is_service_representative
            representative = await is_service_representative(self.brand.pk, telegram_user.id)
            if not representative and not await registration_allowed(self.brand.pk, referral_code):
                raise InvitationRequired(INVITE_REQUIRED_MESSAGE)
            user, created = await self._register_telegram_user(telegram_user, representative)
        if created and user.user_type == User.UserType.CUSTOMER:
            from apps.bot.models import BehaviorEvent
            await BehaviorEvent.objects.aget_or_create(dedupe_key=f"joined:{self.brand.pk}:{user.pk}", defaults={"user": user, "brand": self.brand, "event": "joined", "outcome": "completed"})
        if use_cache:
            await cache.aset(CACHE_KEY, user.pk, timeout=cache_ttl)
        return user, created

    @sync_to_async
    def _register_telegram_user(self, telegram_user, representative):
        from django.db import transaction, IntegrityError
        from apps.accounts.models import UserProfile
        from apps.brands.models import BrandConfiguration
        import uuid
        try:
            with transaction.atomic():
                # Serialize first registration across application workers.
                Brand.objects.select_for_update().get(pk=self.brand.pk)
                existing = User.objects.filter(
                    brand=self.brand, telegram_id=telegram_user.id
                ).order_by("pk").first()
                if existing:
                    return existing, False
                fallback = f"tg_{self.brand.pk}_{telegram_user.id}"
                username = telegram_user.username or fallback
                if User.objects.filter(username=username).exists():
                    username = fallback
                while User.objects.filter(username=username).exists():
                    username = f"{fallback}_{uuid.uuid4().hex[:12]}"
                user = User.objects.create(
                    telegram_id=telegram_user.id, username=username,
                    first_name=telegram_user.first_name or "",
                    last_name=telegram_user.last_name or "", brand=self.brand,
                    user_type=User.UserType.SUPPORT_AGENT if representative else User.UserType.CUSTOMER,
                )
                BotState.objects.create(user=user, brand=self.brand,
                    current_state=BotState.StateType.MAIN_MENU)
                custom_fields = BrandConfiguration.objects.filter(
                    brand_id=self.brand.pk).values_list("custom_fields", flat=True).first() or {}
                required = bool(not representative and isinstance(custom_fields, dict)
                                and custom_fields.get("required_channel_id"))
                UserProfile.objects.create(user=user, channel_join_required=required,
                                           channel_join_verified=not required)
                return user, True
        except IntegrityError:
            existing = User.objects.filter(
                brand=self.brand, telegram_id=telegram_user.id
            ).order_by("pk").first()
            if existing:
                return existing, False
            raise

    @sync_to_async
    def _first_section_visit(self, user_id: int, section: str, version: int = 1) -> bool:
        from django.db import transaction
        with transaction.atomic():
            state = BotState.objects.select_for_update().get(user_id=user_id, brand_id=self.brand.pk)
            seen = dict(state.seen_sections or {})
            if seen.get(section, 0) >= version:
                return False
            seen[section] = version
            state.seen_sections = seen
            state.save(update_fields=["seen_sections", "updated_at"])
            return True

    async def section_intro_once(self, user, section: str, default_message: str = "") -> str:
        """Show only the first-visit text explicitly configured for this section.

        Caller-provided defaults must not turn into unsolicited onboarding copy.
        Do not consume the first-visit marker until there is actual configured text.
        """
        from apps.brands.models import BrandConfiguration
        from html import escape

        custom_fields = (
            await BrandConfiguration.objects.filter(brand_id=self.brand.pk)
            .values_list("custom_fields", flat=True)
            .afirst()
            or {}
        )
        notices = custom_fields.get("first_visit_messages", {}) if isinstance(custom_fields, dict) else {}
        message = notices.get(section) if isinstance(notices, dict) else None
        if not isinstance(message, str) or not message.strip():
            return ""
        if not await self._first_section_visit(user.pk, section):
            return ""
        return f"{escape(message.strip()[:800])}\n\n"

    async def get_user_state(self, user: User) -> BotState:
        """Get user's current bot state"""
        state, _ = await BotState.objects.aget_or_create(
            user=user, brand=self.brand,
            defaults={"current_state":BotState.StateType.MAIN_MENU},
        )
        return state

    async def update_user_state(
        self, user: User, new_state: str, state_data: dict = None
    ):
        """Update user's bot state"""
        state = await self.get_user_state(user)
        state.current_state = new_state
        if state_data:
            state.state_data.update(state_data)
        else:
            state.state_data = {}
        await state.asave()

    async def has_admin_access(self, user: User) -> bool:
        """Check platform-wide and brand-scoped admin grants from current data."""
        try:
            current = await User.objects.only(
                "is_staff", "is_superuser", "user_type", "brand_id"
            ).aget(pk=user.pk)
            if current.is_superuser:
                return True
            if current.is_staff and current.brand_id == self.brand.pk:
                return True
            if current.brand_id == self.brand.pk and current.user_type in {
                User.UserType.BRAND_MANAGER,
                User.UserType.BRAND_ADMIN,
            }:
                return True
            return await current.admin_brands.filter(pk=self.brand.pk).aexists()
        except User.DoesNotExist:
            return False
        except Exception as exc:
            logger.warning("Admin access lookup failed for user %s: %s", user.pk, exc)
            return False

    async def clear_previous_keyboard(self, chat_id: int, user: User):
        """Remove only the tracked bot profile prompt, without touching unrelated chat."""
        state = await self.get_user_state(user)
        if state.last_message_id is None:
            return
        try:
            await self.bot.delete_message(chat_id=chat_id, message_id=state.last_message_id)
        except TelegramBadRequest as exc:
            # Telegram disallows deleting messages older than 48 hours.
            # Retire their buttons instead of leaving actionable stale prompts.
            try:
                await self.bot.edit_message_reply_markup(
                    chat_id=chat_id, message_id=state.last_message_id, reply_markup=None
                )
            except TelegramBadRequest:
                logger.debug("Could not retire old profile prompt: %s", exc.message)
        state.last_message_id = None
        await state.asave(update_fields=["last_message_id"])

    async def remember_profile_prompt(self, user: User, message_id: int):
        state = await self.get_user_state(user)
        state.last_message_id = message_id
        await state.asave(update_fields=["last_message_id"])

    async def send_profile_prompt(self, chat_id: int, user: User, text: str, keyboard):
        await self.clear_previous_keyboard(chat_id, user)
        message = await self.send_message_with_keyboard(chat_id, text, keyboard)
        await self.remember_profile_prompt(user, message.message_id)

    def get_brand_admin_recipients(self):
        """Return Telegram-reachable admins whose current grants include this brand."""
        brand_admin_scope = Q(
            Q(
                brand_id=self.brand.pk,
                user_type__in=(User.UserType.BRAND_MANAGER, User.UserType.BRAND_ADMIN),
            )
            | Q(admin_brands__pk=self.brand.pk)
        )
        return (
            User.objects.filter(
                Q(is_staff=True, brand_id=self.brand.pk) | Q(is_superuser=True) | brand_admin_scope,
                telegram_id__isnull=False,
            )
            .exclude(telegram_id=0)
            .distinct()
        )

    async def delete_user_input(self, message):
        """Remove a consumed private form input without exposing its contents."""
        if message.chat.type != "private":
            return False
        try:
            await self.bot.delete_message(chat_id=message.chat.id, message_id=message.message_id)
            return True
        except Exception:
            logger.debug("Could not remove a consumed private form input")
            return False

    async def reset_chat_controls(self, chat_id, user, *, fresh_screen=False):
        """Remove a legacy reply keyboard using the actual welcome screen."""
        from aiogram import types
        from apps.bot.clinic_ui import WELCOME
        clean_key = f"clinic-clean-controls-v1:{self.brand.pk}:{user.pk}"
        if not fresh_screen and await cache.aget(clean_key):
            return
        key = f"clinic-quick-menu:{self.brand.pk}:{user.pk}"
        previous_id = await cache.aget(key)
        await self.clear_previous_keyboard(chat_id, user)
        if type(previous_id) is int:
            try:
                await self.bot.delete_message(chat_id=chat_id, message_id=previous_id)
            except Exception:
                logger.debug("Could not remove the legacy keyboard anchor")
        await cache.adelete(key)
        await self.invalidate_quick_keyboard(user)
        sent = await self.bot.send_message(chat_id=chat_id, text=WELCOME,
            parse_mode="HTML", reply_markup=types.ReplyKeyboardRemove())
        await self.remember_profile_prompt(user, sent.message_id)
        await cache.aset(clean_key, True, timeout=86400)

    async def invalidate_quick_keyboard(self, user: User):
        await cache.adelete(f"clinic-quick-active:{self.brand.pk}:{user.pk}")

    async def render_navigation(self, chat_id, user, text, keyboard, source_message_id=None):
        """Edit the active bot screen; create a replacement only after definite failure."""
        from apps.bot.navigation import screen_lock
        async with screen_lock(self.brand.pk,chat_id):
            state = await self.get_user_state(user)
            current = state.last_message_id or source_message_id
            if current:
                try:
                    await self.bot.edit_message_text(chat_id=chat_id,message_id=current,
                        text=text,reply_markup=keyboard,parse_mode="HTML")
                except TelegramBadRequest as exc:
                    error = str(exc).lower()
                    if "not modified" not in error:
                        if not any(reason in error for reason in (
                            "message to edit not found", "message can't be edited",
                            "message cannot be edited", "message_id_invalid",
                        )):
                            raise
                        previous = current
                        sent = await self.send_message_with_keyboard(chat_id,text,keyboard)
                        current = sent.message_id
                        # Retire the replaced card only after its replacement exists.
                        # A fresh welcome with ReplyKeyboardRemove may not be editable.
                        try:
                            await self.bot.delete_message(chat_id=chat_id, message_id=previous)
                        except TelegramBadRequest:
                            try:
                                await self.bot.edit_message_reply_markup(
                                    chat_id=chat_id, message_id=previous, reply_markup=None)
                            except TelegramBadRequest:
                                pass
                        except Exception:
                            logger.warning("Could not remove replaced bot card for user %s", user.pk)
            else:
                sent = await self.send_message_with_keyboard(chat_id,text,keyboard)
                current = sent.message_id
            await BotState.objects.filter(pk=state.pk).aupdate(last_message_id=current)
            if source_message_id and source_message_id != current:
                try:
                    await self.bot.edit_message_reply_markup(chat_id=chat_id,message_id=source_message_id,reply_markup=None)
                except TelegramBadRequest:
                    pass
            return current

    def create_keyboard(self, buttons_data: list) -> InlineKeyboardMarkup:
        """Create inline keyboard from button data"""
        keyboard = InlineKeyboardMarkup(inline_keyboard=[])
        for row in buttons_data:
            button_row = []
            if isinstance(row, dict):
                row = [row]
            for button in row:
                if isinstance(button, dict):
                    from apps.bot.clinic_ui import button_presentation
                    label, default_style = button_presentation(button)
                    btn = InlineKeyboardButton(
                        text=label,
                        callback_data=button.get("callback_data"),
                        url=button.get("url"),
                        copy_text=button.get("copy_text"),
                        switch_inline_query=button.get("switch_inline_query"),
                        web_app=button.get("web_app"),
                        style=default_style,
                    )
                    button_row.append(btn)
            keyboard.inline_keyboard.append(button_row)

        return keyboard

    async def get_main_menu_keyboard(self, user: User = None) -> InlineKeyboardMarkup:
        """Generate main menu keyboard with admin button for admins only"""
        buttons = [
            [
                {"text": "🛒 خرید اشتراک", "callback_data": "purchase_subscription"},
                {"text": "👤 پروفایل من", "callback_data": "my_profile"},
            ],
            [
                {"text": "🔬 مدرک پزشک و امتیازات", "callback_data": "rewards"},
                {"text": "👥 معرفی دوستان", "callback_data": "referral_system"},
            ],
            [
                {"text": "🛟 پشتیبانی", "callback_data": "support"},
                {"text": "📱 اشتراک‌های من", "callback_data": "my_subscriptions"},
            ],
            [
                {"text": "🏆 چالش‌های فعال", "callback_data": "active_challenges"},
            ],
        ]

        from apps.bot.inbox_models import InboxMessage
        unread = await InboxMessage.objects.filter(user=user,brand=self.brand,read_at__isnull=True).acount() if user else 0
        buttons.append([{'text':'📬 صندوق پیام‌ها'+(f' · {unread} جدید' if unread else ''),'callback_data':'inbox'}])
        from apps.brands.models import BrandConfiguration
        config, _ = await BrandConfiguration.objects.aget_or_create(brand=self.brand)
        hidden = set()
        if config.migration_mode or not config.referral_system_enabled:
            hidden.update({"referral_system", "rewards", "active_challenges"})
        if not config.support_system_enabled:
            hidden.add("support")
        buttons = [[b for b in row if b.get("callback_data") not in hidden] for row in buttons]
        buttons = [row for row in buttons if row]

        if user:
            if config.allow_manual_referrer:
                buttons.append([{"text":"👥 ثبت معرفی‌های از پیش صورت گرفته","callback_data":"legacy_referrals"}])
            if await self.has_admin_access(user):
                buttons.append([{"text": "🔑 ادمین", "callback_data": "admin"}])

        return self.create_keyboard(buttons)

    def get_back_keyboard(
        self, callback_data: str = "main_menu"
    ) -> InlineKeyboardMarkup:
        """Create back button keyboard"""
        return self.create_keyboard(
            [[{"text": "🔙 بازگشت", "callback_data": callback_data}]]
        )

    async def send_message_with_keyboard(
        self,
        chat_id: int,
        text: str,
        keyboard: InlineKeyboardMarkup = None,
        parse_mode: str = "HTML",
    ) -> types.Message:
        """Send message with optional keyboard"""
        return await self.bot.send_message(
            chat_id=chat_id, text=text, reply_markup=keyboard, parse_mode=parse_mode
        )

    async def edit_message_with_keyboard(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        keyboard: InlineKeyboardMarkup = None,
        parse_mode: str = "HTML",
    ):
        """Edit message with optional keyboard"""
        try:
            await self.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=keyboard,
                parse_mode=parse_mode,
            )
        except Exception as e:
            error_msg = str(e).lower()

            if "not modified" in error_msg or "message is not modified" in error_msg:
                logger.debug(f"Message content unchanged, skipping edit: {message_id}")
            else:
                logger.warning(f"Could not edit message: {e}")

                await self.send_message_with_keyboard(
                    chat_id, text, keyboard, parse_mode
                )

    async def purchase_credit(self, user, currency):
        return await sync_to_async(available_purchase_credit)(
            user_id=user.pk, brand_id=self.brand.pk, currency=currency
        )

    @staticmethod
    def payable_plan_price(plan, credit):
        return checkout_payable_price(plan.discounted_price, credit, plan.currency)

    def format_price(self, amount: float, currency: str = "USD") -> str:
        """Format price with currency"""
        if currency in {"T", "IRT", "IRR"}:
            try:
                formatted = f"{Decimal(str(amount)):,.2f}".rstrip("0").rstrip(".")
            except (TypeError, ValueError, InvalidOperation):
                formatted = str(amount)
            return f"{formatted} {'ریال' if currency == 'IRR' else 'تومان'}"
        if currency == "USD":
            return f"${amount}"
        else:
            return f"{amount} {currency}"

    def format_duration(self, days: int, unit: str | None = None) -> str:
        """Format duration in Persian"""
        if unit == "weeks":
            return f"{days} هفته"
        if unit == "months":
            return f"{days} ماه"
        if unit == "years":
            return f"{days} سال"
        if days == 1:
            return "یک روز"
        elif days == 7:
            return "یک هفته"
        elif days == 30:
            return "یک ماه"
        elif days == 90:
            return "سه ماه"
        elif days == 365:
            return "یک سال"
        else:
            return f"{days} روز"

    def format_traffic(self, gb) -> str:
        """Format traffic in Persian"""
        if gb < 1024:
            return f"{gb.normalize() if hasattr(gb, 'normalize') else gb} گیگابایت"
        else:
            tb = gb / 1024
            return f"{tb:.1f} ترابایت"
