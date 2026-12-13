"""
Multi-Tenant Bot Dispatcher for VPN Platform
Manages multiple brand bots and routes messages appropriately
"""

import asyncio
import logging
from typing import Dict, Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message, Update
from aiohttp import web
from django.conf import settings

from apps.bot.handlers.admin import AdminHandler
from apps.bot.handlers.academy_admin import AcademyAdminHandler, PREFIX as ACADEMY_ADMIN_PREFIX
from apps.bot.handlers.marketing_admin import MarketingAdminHandler, PREFIX as MARKETING_ADMIN_PREFIX
from apps.bot.handlers.admin_hiddify import HiddifyAdminHandler
from apps.bot.handlers.base import BaseHandler
from apps.bot.handlers.challenges import ChallengesHandler
from apps.bot.handlers.help import HelpHandler
from apps.bot.handlers.profile import ProfileHandler
from apps.bot.handlers.purchase import PurchaseHandler, PurchaseStep
from apps.bot.handlers.referrals import ReferralsHandler
from apps.bot.handlers.rewards import RewardsHandler
from apps.bot.handlers.inbox import InboxHandler
from apps.bot.handlers.start import StartHandler
from apps.bot.handlers.stats import StatsHandler
from apps.bot.handlers.subscription_hiddify import SubscriptionHiddifyHandler
from apps.bot.handlers.subscriptions import SubscriptionHandler
from apps.bot.handlers.support import SupportHandler
from apps.bot.handlers.representatives import RepresentativeHandler
from apps.bot.handlers.survey import SurveyHandler
from apps.bot.handlers.useful_content import UsefulContentHandler
from apps.bot.handlers.wallet import WalletHandler
from apps.bot.models import BotState
from apps.bot.admission import BrandAdmissionMiddleware
from apps.bot.services.broadcaster import BroadcastSubscriber
from apps.bot.services.telegram_sender import TelegramSender
from apps.brands.models import Brand
from aiogram.types import (
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
)
logger = logging.getLogger(__name__)


class MultiBrandDispatcher:
    """Manages multiple bot instances for different brands"""

    def __init__(self):
        self.brand_bots: Dict[str, Bot] = {}
        self.brand_dispatchers: Dict[str, Dispatcher] = {}
        self.brand_handlers: Dict[str, Dict[str, BaseHandler]] = {}
        self.brand_signatures: Dict[str, tuple] = {}
        self.polling_tasks: Dict[str, asyncio.Task] = {}
        self.subscriber_tasks: Dict[str, asyncio.Task] = {}
        self.subscribers: Dict[str, BroadcastSubscriber] = {}

    async def initialize_brands(self):
        """Initialize currently active brands without starting pollers."""
        async for brand in Brand.objects.filter(
            status=Brand.BrandStatus.ACTIVE, bot_token__isnull=False
        ).exclude(bot_token=""):
            await self.add_brand(brand, start_polling=False)

    async def add_brand(self, brand: Brand, *, start_polling: bool = True) -> bool:
        """Add a new brand bot"""
        bot_session = (
            AiohttpSession(proxy=settings.SOCKS5_PROXY)
            if settings.SOCKS5_PROXY
            else None
        )
        bot = Bot(token=brand.bot_token, session=bot_session)
        subscriber = None
        try:
            bot_identity = await bot.get_me()
            if brand.bot_username != bot_identity.username:
                await Brand.objects.filter(pk=brand.pk).aupdate(
                    bot_username=bot_identity.username
                )
            from aiogram import types
            try:
                await bot.delete_my_commands()
                await bot.set_chat_menu_button(menu_button=types.MenuButtonDefault())
            except Exception as exc:
                logger.warning("Could not configure clinic menu (%s)",type(exc).__name__)
            dp = Dispatcher()
            subscriber = BroadcastSubscriber(bot, brand.id)
            handlers = {
                "start": StartHandler(bot, brand),
                "purchase": PurchaseHandler(bot, brand),
                "subscriptions": SubscriptionHandler(bot, brand),
                "subscription_hiddify": SubscriptionHiddifyHandler(bot, brand),
                "profile": ProfileHandler(bot, brand),
                "referrals": ReferralsHandler(bot, brand),
                "stats": StatsHandler(bot, brand),
                "support": SupportHandler(bot, brand),
                "representatives": RepresentativeHandler(bot, brand),
                "survey": SurveyHandler(bot, brand),
                "useful_content": UsefulContentHandler(bot, brand),
                "academy_admin": AcademyAdminHandler(bot, brand),
                "marketing_admin": MarketingAdminHandler(bot, brand),
                "challenges": ChallengesHandler(bot, brand),
                "wallet": WalletHandler(bot, brand),
                "rewards": RewardsHandler(bot, brand),
                "inbox": InboxHandler(bot, brand),
                "help": HelpHandler(bot, brand),
                "admin": AdminHandler(bot, brand),
                "admin_hiddify": HiddifyAdminHandler(bot, brand),
                "telegram_sender": TelegramSender(bot, brand),
                "subscriber": subscriber,
            }

            await self.setup_brand_routes(dp, brand, handlers)

            self.brand_bots[brand.slug] = bot
            self.brand_dispatchers[brand.slug] = dp
            self.brand_handlers[brand.slug] = handlers
            self.brand_signatures[brand.slug] = (brand.bot_token, brand.updated_at)
            self.subscribers[brand.slug] = subscriber
            self.subscriber_tasks[brand.slug] = asyncio.create_task(
                subscriber.start_listening(),
                name=f"broadcast-subscriber:{brand.slug}",
            )
            if start_polling:
                self.polling_tasks[brand.slug] = asyncio.create_task(
                    self._poll_brand(brand.slug, dp, bot),
                    name=f"telegram-poller:{brand.slug}",
                )

            logger.info(
                "Brand bot initialized: %s (@%s, %s)",
                brand.name,
                bot_identity.username or "unknown",
                brand.slug,
            )
            return True

        except Exception as e:
            if subscriber:
                await subscriber.redis.aclose()
            await bot.session.close()
            logger.exception("Failed to initialize brand %s: %s", brand.name, e)
            return False

    async def _poll_brand(self, brand_slug: str, dp: Dispatcher, bot: Bot):
        try:
            await dp.start_polling(bot, handle_signals=False)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Polling stopped unexpectedly for brand %s", brand_slug)

    async def remove_brand(self, brand_slug: str):
        """Stop a brand's poller and release all bot resources."""
        dp = self.brand_dispatchers.get(brand_slug)
        bot = self.brand_bots.get(brand_slug)
        polling_task = self.polling_tasks.pop(brand_slug, None)

        if polling_task and not polling_task.done():
            try:
                if dp:
                    await dp.stop_polling()
                else:
                    polling_task.cancel()
            except RuntimeError:
                polling_task.cancel()
            try:
                await polling_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Error while stopping brand poller %s", brand_slug)

        subscriber_task = self.subscriber_tasks.pop(brand_slug, None)
        subscriber = self.subscribers.pop(brand_slug, None)
        if subscriber_task and not subscriber_task.done():
            subscriber_task.cancel()
            await asyncio.gather(subscriber_task, return_exceptions=True)
        if subscriber:
            await subscriber.redis.aclose()

        if bot:
            await bot.session.close()

        self.brand_bots.pop(brand_slug, None)
        self.brand_dispatchers.pop(brand_slug, None)
        self.brand_handlers.pop(brand_slug, None)
        self.brand_signatures.pop(brand_slug, None)
        logger.info("Brand bot stopped: %s", brand_slug)

    async def reconcile_brands(self):
        """Apply active brand/token changes without restarting this process."""
        desired = {}
        async for brand in Brand.objects.filter(
            status=Brand.BrandStatus.ACTIVE, bot_token__isnull=False
        ).exclude(bot_token=""):
            desired[brand.slug] = brand

        for brand_slug, current_signature in list(self.brand_signatures.items()):
            brand = desired.get(brand_slug)
            new_signature = (brand.bot_token, brand.updated_at) if brand else None
            polling_task = self.polling_tasks.get(brand_slug)
            if new_signature != current_signature or (
                polling_task is not None and polling_task.done()
            ):
                await self.remove_brand(brand_slug)

        for brand_slug, brand in desired.items():
            if brand_slug not in self.brand_signatures:
                if await self.add_brand(brand):
                    logger.info("Brand bot activated: %s", brand.slug)

    async def setup_brand_routes(self, dp: Dispatcher, brand: Brand, handlers: dict):
        """Setup routes for a brand's bot"""
        handlers.setdefault("representatives", RepresentativeHandler(handlers["start"].bot, brand))
        router = Router()
        admission = BrandAdmissionMiddleware(brand.pk)
        for observer in (
            router.message, router.callback_query, router.inline_query,
            router.pre_checkout_query,
        ):
            observer.outer_middleware(admission)

        @router.chat_join_request()
        async def handle_channel_join_request(join_request):
            from apps.bot.channel_join import approve_required_channel_join

            await approve_required_channel_join(join_request, brand_id=brand.pk)

        @router.message(CommandStart())
        async def start_command(message: Message, command: Command):
            representative = handlers['representatives']
            if message.chat.type == 'private' and await representative.allowed(message.from_user.id):
                await representative.show_menu(message)
                return
            await handlers["start"].handle_start_command(message, command)

        @router.message(Command("support_panel"))
        async def service_support_command(message: Message):
            await handlers['representatives'].show_menu(message)

        @router.message(Command("help"))
        async def help_command(message: Message):
            await handlers["start"].show_main_menu(
                message.chat.id,
                (await handlers["start"].get_or_create_user(message.from_user))[0],
            )

        from apps.bot.clinic_ui import QUICK_LABELS

        @router.message(F.text.in_(QUICK_LABELS))
        async def clinic_quick_menu(message: Message):
            from types import SimpleNamespace
            from apps.accounts.models import UserProfile
            user, _ = await handlers["start"].get_or_create_user(message.from_user)
            await handlers["start"].delete_user_input(message)
            profile = await UserProfile.objects.filter(user=user).afirst()
            if not user.full_name:
                await handlers["start"].show_profile_setup(message.chat.id,user)
                return
            current = await handlers["start"].get_user_state(user)
            if current.current_state == BotState.StateType.PROFILE_SETUP:
                await handlers["start"].start_profile_setup(message.chat.id, user)
                return
            if await handlers["start"].show_channel_gate_if_required(message.chat.id,user):
                return
            destination = QUICK_LABELS[message.text]
            await handlers["start"].update_user_state(user,BotState.StateType.MAIN_MENU)
            if destination == "main_menu":
                await handlers["start"].show_main_menu(message.chat.id,user)
                return
            if destination == "support":
                from apps.brands.models import BrandConfiguration
                enabled = await BrandConfiguration.objects.filter(brand_id=brand.pk,support_system_enabled=True).aexists()
                if not enabled:
                    await message.answer("پشتیبانی فعلاً فعال نیست.")
                    return
            current = await handlers["start"].get_user_state(user)
            screen = SimpleNamespace(chat=message.chat,message_id=current.last_message_id)
            async def acknowledge(*args,**kwargs):
                pass
            callback = SimpleNamespace(message=screen,from_user=message.from_user,
                data=destination,answer=acknowledge)
            target = {"my_profile":("profile","show_my_profile"),
                      "my_subscriptions":("subscriptions","show_my_subscriptions"),
                      "support":("support","show_support_menu")}[destination]
            await getattr(handlers[target[0]],target[1])(callback)

        @router.pre_checkout_query()
        async def handle_pre_checkout_query(pre_checkout_query):
            await handlers["wallet"].handle_pre_checkout_query(pre_checkout_query)

        @router.message(F.successful_payment)
        async def handle_successful_payment(message: Message):
            user, _ = await handlers["start"].get_or_create_user(message.from_user)
            await handlers["wallet"].handle_successful_payment(message, user)

        async def academy_input(message: Message):
            if "academy_admin" not in handlers or not message.from_user or message.chat.type != "private":
                return False
            from apps.support.academy import MEDIA
            if not message.text and not any(getattr(message, kind, None) for kind in MEDIA):
                return False
            # Do not intercept unrelated bot commands.
            if message.text and message.text.startswith("/"):
                return False
            state = await BotState.objects.filter(
                brand=brand, user__telegram_id=message.from_user.id,
                current_state=BotState.StateType.ADMIN_ACTION,
                state_data__action="academy",
            ).afirst()
            return {"academy_state": state} if state else False

        @router.message(academy_input)
        async def handle_academy_message(message: Message, academy_state):
            user, _ = await handlers["start"].get_or_create_user(message.from_user)
            if academy_state.user_id == user.pk:
                await handlers["academy_admin"].handle_message(message, user, academy_state)

        async def marketing_input(message: Message):
            if not message.from_user or message.chat.type != "private":
                return False
            from apps.support.academy import MEDIA
            if not message.text and not any(getattr(message, kind, None) for kind in MEDIA):
                return False
            if message.text and message.text.startswith("/"):
                return False
            state = await BotState.objects.filter(
                brand=brand, user__telegram_id=message.from_user.id,
                current_state=BotState.StateType.ADMIN_ACTION,
                state_data__action="marketing",
            ).afirst()
            return {"marketing_state": state} if state else False

        @router.message(marketing_input)
        async def handle_marketing_message(message: Message, marketing_state):
            user, _ = await handlers["start"].get_or_create_user(message.from_user)
            if marketing_state.user_id == user.pk:
                await handlers["marketing_admin"].handle_message(message, user, marketing_state)

        @router.message(F.text)
        async def handle_text_messages(message: Message):
            user, _ = await handlers["start"].get_or_create_user(message.from_user)
            state = await handlers["start"].get_user_state(user)
            if (state.current_state == BotState.StateType.SUPPORT_TICKET and
                    (state.state_data or {}).get('step') == 'representative_reply'):
                await handlers['representatives'].handle_reply(message, user, state)
                return
            if await handlers["start"].show_channel_gate_if_required(message.chat.id, user):
                return

            if "support" in handlers and await handlers["support"].handle_native_ticket_reply(message, user):
                return

            if state.current_state == "profile_setup":
                await handlers["start"].handle_profile_setup_message(
                    message, user, state
                )

            elif (state.current_state == BotState.StateType.REFERRAL_SETUP and
                  (state.state_data or {}).get("step") == "manual_referrer"):
                await handlers["start"].update_user_state(user,BotState.StateType.MAIN_MENU)
                await message.answer("ثبت معرف شخصی جایگزین شده است؛ از گزینه «ثبت معرفی‌های از پیش صورت گرفته» استفاده کنید.")

            elif state.current_state == BotState.StateType.PROFILE_EDIT:
                await handlers["profile"].handle_profile_field_message(
                    message, user, state
                )
            elif (
                state.current_state == BotState.StateType.SUBSCRIPTION_MANAGEMENT
                and (state.state_data or {}).get("step") in {
                    "claim_existing_subscription", "verify_existing_subscription_password"
                }
            ):
                await handlers["start"].handle_existing_subscription_message(message, user, state)
            elif (
                state.current_state == BotState.StateType.SUBSCRIPTION_MANAGEMENT
                and (state.state_data or {}).get("step") == "rename_subscription"
            ):
                await handlers["subscriptions"].handle_rename_message(message, user, state)

            # elif state.current_state == BotState.StateType.SUPPORT_TICKET:
            #     step = (state.state_data or {}).get("step")
            #     if step == "subject":
            #         await handlers["support"].handle_ticket_subject(
            #             message, user, state
            #         )
            #     elif step == "description":
            #         await handlers["support"].handle_ticket_description(
            #             message, user, state
            #         )
            # Inside handle_text_messages
            elif state.current_state == BotState.StateType.SUPPORT_TICKET:
                await handlers["support"].handle_text_message(message, user, state)
            elif state.current_state == BotState.StateType.ADMIN_ACTION:
                # Handle all admin-related text inputs
                await handlers["admin_hiddify"].handle_admin_message(
                    message, user, state
                )
            # در متد handle_text_messages اضافه کنید:

            elif state.current_state == BotState.StateType.PAYMENT_PROCESS:
                step = (state.state_data or {}).get("step")
                action = (state.state_data or {}).get("action")

                if action == "challenge_entry" and step == "waiting_receipt":
                    await message.reply("لطفاً عکس رسید واریز را ارسال کنید.")
                    return
                if action == "wallet_charge" and step == "waiting_receipt":
                    await message.reply("❌ لطفاً عکس رسید پرداخت را ارسال کنید.")
                    return
                elif action == "wallet_charge" and step == "waiting_custom_amount":
                    await handlers["wallet"].handle_custom_amount_message(
                        message, user, state
                    )
                elif action == "wallet_crypto_txid" and step == "waiting_txid":
                    await handlers["wallet"].handle_txid_message(message, user, state)
                elif action == "wallet_coupon" and step == "waiting_coupon":
                    await handlers["wallet"].handle_coupon_message(message, user, state)
                elif action == "purchase_coupon" and step == "waiting_purchase_coupon":
                    await handlers["purchase"].handle_purchase_coupon_message(message, user, state)
                elif not action and step == PurchaseStep.WAITING_RECEIPT:
                    await handlers["purchase"].handle_payment_receipt(message, state)

            # در متد handle_photo_messages اضافه کنید:


            elif (
                state.state_data
                and state.state_data.get("admin_action") == "search_user"
            ):
                await handlers["admin_hiddify"].handle_admin_message(
                    message, user, state
                )

            else:
                await message.reply(
                    "لطفاً از منوی زیر استفاده کنید:",
                    reply_markup=await handlers["start"].get_main_menu_keyboard(user),
                )

        @router.message(F.contact)
        async def handle_contact_message(message: Message):
            user, _ = await handlers["start"].get_or_create_user(message.from_user)
            state = await handlers["start"].get_user_state(user)
            if state.current_state == BotState.StateType.PROFILE_EDIT:
                await handlers["profile"].handle_profile_contact(message, user, state)
            else:
                await handlers["start"].handle_contact_message(message, user)



        @router.inline_query()
        async def inline_handler(query: InlineQuery):
            if query.query.startswith("material:"):
                from .marketing_share import inline_materials
                await inline_materials(query, handlers["referrals"])
                return
            purchase_handler: PurchaseHandler = handlers["purchase"]
            user, _ = await purchase_handler.get_or_create_user(query.from_user)
            text, keyboard = await purchase_handler.get_plans(user)

            result = InlineQueryResultArticle(
                id="1",
                title="انتخاب پلن‌ها",
                description=text,
                input_message_content=InputTextMessageContent(
                    message_text=text,
                ),
                reply_markup=keyboard,
            )

            await query.answer(
                results=[result],
                cache_time=1,
                is_personal=True,
            )

        @router.callback_query()
        async def handle_callbacks(callback: CallbackQuery):
            await self.route_callback(callback, handlers)

        @router.message(F.photo)
        async def handle_photo_messages(message: Message):
            """Handle photo messages (e.g., payment receipts)"""
            user, _ = await handlers["start"].get_or_create_user(message.from_user)
            state = await handlers["start"].get_user_state(user)
            step = (state.state_data or {}).get("step")
            action = (state.state_data or {}).get("action")
            if state.current_state == BotState.StateType.PAYMENT_PROCESS:

                if action == "challenge_entry" and step == PurchaseStep.WAITING_RECEIPT:
                    await handlers["challenges"].handle_receipt_photo(message, user, state)
                    return
                if action == "wallet_charge" and step == PurchaseStep.WAITING_RECEIPT:
                    await handlers["wallet"].handle_receipt_photo(message, user, state)
                    return
            if step == PurchaseStep.WAITING_RECEIPT:
                await handlers["purchase"].handle_photo_message(message, state)
                return

            await message.reply(
                "❌ در حال حاضر منتظر عکس نیستم.\nلطفاً از منوی زیر استفاده کنید:",
                reply_markup=await handlers["start"].get_main_menu_keyboard(user),
            )

        @router.message(F.document)
        async def installer_file_id(message: Message):
            user, _ = await handlers["start"].get_or_create_user(message.from_user)
            if await handlers["start"].has_admin_access(user):
                await message.reply(
                    "شناسه فایل برای تنظیم در .env یا بخش محتواهای کاربردی:\n"
                    f"<code>{message.document.file_id}</code>", parse_mode="HTML"
                )
            else:
                await message.reply("برای پیگیری فایل، از بخش پشتیبانی استفاده کنید.")

        dp.include_router(router)

    async def route_callback(self, callback: CallbackQuery, handlers: dict):
        """Route callback queries to appropriate handlers"""
        behavior = None
        data = callback.data or ""
        user, _ = await handlers["start"].get_or_create_user(callback.from_user)
        if data.startswith('rep:'):
            representative = handlers.get('representatives') or RepresentativeHandler(handlers['start'].bot, handlers['start'].brand)
            await representative.callback(callback, user)
            return
        administrative = data == "admin" or data.startswith(("admin_", "ao", "apu", "apuf", "apum", "avu_", "aeu_", "aup_", "gw_type_", "crypto_network_", "ac:"))
        if administrative and not await handlers["start"].has_admin_access(user):
            await callback.answer("❌ دسترسی ندارید", show_alert=True)
            return
        from apps.bot.analytics import callback_event, record_event
        from asgiref.sync import sync_to_async
        if not administrative:
            from apps.referrals.models import GamificationNotification
            notification = await GamificationNotification.objects.filter(user=user, brand_id=handlers["start"].brand.pk, metadata__telegram_message_id=callback.message.message_id).only("pk", "rule_id").afirst() if callback.message else None
            event, value = callback_event(data)
            state = await handlers["start"].get_user_state(user)
            behavior = await sync_to_async(record_event)(
                user_id=user.pk, brand_id=handlers["start"].brand.pk,
                event=event, value=value, dedupe_key=f"callback:{handlers['start'].brand.pk}:{callback.id}",
                outcome="received", metadata={"state": state.current_state, "step": state.state_data.get("step"), "category": state.state_data.get("service_category"), "notification_id": notification.pk if notification else None, "notification_rule_id": notification.rule_id if notification else None},
            )
        try:
            # Admin routes are optional in focused purchase/registration dispatchers.
            # Real production dispatchers provide this handler; never let a missing
            # unrelated handler break every customer callback.
            marketing_handler = handlers.get("marketing_admin")
            if marketing_handler is not None and data.startswith(MARKETING_ADMIN_PREFIX):
                await marketing_handler.handle_callback(callback, user)
                return
            if marketing_handler is not None:
                await BotState.objects.filter(
                    user=user, brand_id=marketing_handler.brand.pk,
                    current_state=BotState.StateType.ADMIN_ACTION,
                    state_data__action="marketing",
                ).aupdate(current_state=BotState.StateType.MAIN_MENU, state_data={})
            academy_handler = handlers.get("academy_admin")
            if academy_handler is not None and data.startswith(ACADEMY_ADMIN_PREFIX):
                await academy_handler.handle_callback(callback, user)
                return
            if academy_handler is not None:
                # Leaving Academy administration cancels any outstanding upload prompt.
                await BotState.objects.filter(user=user, brand_id=academy_handler.brand.pk,
                    current_state=BotState.StateType.ADMIN_ACTION,
                    state_data__action="academy").aupdate(current_state=BotState.StateType.MAIN_MENU, state_data={})
            admin_handler = handlers.get("admin_hiddify")
            if admin_handler is not None and await admin_handler.handle_control_callback(callback, user):
                return
            data = callback.data
            if user.crypto_only and data.startswith(("select_card_", "payment_card_transfer_", "payment_wallet_",
                    "wallet_pay_card_", "wallet_pay_gateway_", "wallet_gateway_", "wallet_pay_stars_", "wallet_stars_",
                    "challenge_card_", "challenge_pay_")):
                await callback.answer("پرداخت این حساب فقط با کریپتو مجاز است.", show_alert=True)
                return
            from django.conf import settings
            if settings.PAYMENT_MODE == 'manual_card' and data.startswith(('hosted_pay_', 'wallet_pay_gateway_', 'wallet_gw_',
                    'wallet_pay_crypto_', 'wallet_crypto_', 'wallet_txid_', 'wallet_pay_stars_', 'wallet_stars_')):
                await callback.answer('فعلاً فقط کارت‌به‌کارت و تأیید دستی رسید فعال است.',show_alert=True)
                return
            # Initial profile steps must not be bypassed via a stale menu
            # callback, while onboarding buttons remain usable.
            from apps.accounts.models import UserProfile
            if not administrative:
                profile = await UserProfile.objects.filter(user=user).afirst()
                state = await handlers["start"].get_user_state(user)
                onboarding = (
                    data in {"setup_profile", "skip_profile", "skip_phone", "request_phone", "finish_devices"}
                    or data.startswith(("onboarding_", "setup_device_"))
                )
                if (state.current_state == BotState.StateType.PROFILE_SETUP and
                    not onboarding and data != "verify_channel_join"):
                    await handlers["start"].start_profile_setup(callback.message.chat.id, user)
                    await callback.answer()
                    return
            if data == "verify_channel_join":
                await handlers["start"].verify_channel_join(callback)
                return
            if await handlers["start"].show_channel_gate_if_required(callback.message.chat.id, user):
                await callback.answer("ابتدا عضویت کانال را کامل کنید.", show_alert=True)
                return

            if data.startswith("hosted_pay_"):
                _, _, method_id, order_id = data.split("_", 3)
                await handlers["purchase"].show_hosted_payment(callback, int(method_id), order_id)
                return
            if data.startswith("academy_section_"):
                section_id, _, page = data.removeprefix("academy_section_").partition(":")
                await handlers["useful_content"].show_custom_section(callback, int(section_id), int(page or "1"))
                return
            if data == "main_menu":
                await handlers["start"].update_user_state(user, BotState.StateType.MAIN_MENU)
                user, _ = await handlers["start"].get_or_create_user(callback.from_user)
                await handlers["start"].show_main_menu(
                    callback.message.chat.id, user, callback
                )

            elif data == "my_profile":
                await handlers["profile"].show_my_profile(callback)
            elif data in {"purchase_complete_profile", "complete_profile"}:
                await handlers["profile"].begin_completion(callback)
            elif data == "edit_profile":
                await handlers["profile"].edit_profile(callback)
            elif data == "edit_gender" or data.startswith("set_gender_"):
                await handlers["profile"].edit_profile(callback)
            elif data == "edit_device":
                await handlers["profile"].show_device_options(callback)
            elif data.startswith("set_device_"):
                await handlers["profile"].set_device_type(
                    callback, data.removeprefix("set_device_")
                )
            elif data in ["edit_full_name", "edit_birth_date", "edit_phone", "edit_locations"]:
                field = data.replace("edit_", "")
                await handlers["profile"].request_field_update(callback, field)
            elif data.startswith("setup_device_") or data == "finish_devices":
                await handlers["start"].handle_profile_setup_callback(callback)
            elif data == "register_existing_subscription":
                await handlers["start"].start_existing_subscription_registration(callback)
            elif data in [
                "setup_profile",
                "skip_profile",
                "request_phone",
                "skip_phone",
                "onboarding_existing_subscription",
                "onboarding_no_subscription",
                "onboarding_add_subscription",
                "onboarding_finish_claims",
            ]:
                await handlers["start"].handle_profile_setup_callback(callback)

            elif data == "inbox" or data.startswith("inbox_list_"):
                inbox_handler = handlers.get('inbox') or InboxHandler(handlers['start'].bot,handlers['start'].brand)
                if data == 'inbox':
                    await inbox_handler.show_inbox(callback)
                else:
                    parts=data.split('_')
                    if len(parts)==4 and parts[3].isdecimal():
                        await inbox_handler.show_inbox(callback,parts[2],int(parts[3]))
                    else:await callback.answer('درخواست نامعتبر است.',show_alert=True)
            elif data.startswith("inbox_item_"):
                value=data.removeprefix('inbox_item_')
                if value.isdecimal():
                    await (handlers.get('inbox') or InboxHandler(handlers['start'].bot,handlers['start'].brand)).show_item(callback,int(value))
                else:await callback.answer('درخواست نامعتبر است.',show_alert=True)
            elif data == "referral_system":
                await handlers["referrals"].show_referral_menu(callback)
            elif data in {"manual_referrer","legacy_referrals"}:
                await handlers["support"].show_legacy_referrals(callback)
            elif data == "legacy_referral_ticket":
                await handlers["support"].start_legacy_referral_ticket(callback)
            elif data == "referral_stats":
                await handlers["referrals"].show_referral_stats(callback)
            elif data.startswith("referral_materials_page_"):
                await handlers["referrals"].show_referral_materials(callback, int(data.removeprefix("referral_materials_page_")))
            elif data == "referral_materials":
                await handlers["referrals"].show_referral_materials(callback)
            elif data.startswith("referral_locked_"):
                await callback.answer("این محتوا هنوز باز نشده است.", show_alert=True)
            elif data.startswith("referral_material_"):
                material_id = int(data.removeprefix("referral_material_"))
                await handlers["referrals"].show_referral_material(callback, material_id)
            elif data == "share_referral":
                await handlers["referrals"].share_referral_link(callback)
            elif data == "copy_referral_link":
                await handlers["referrals"].copy_referral_link(callback)
            elif data in [
                "referral_link",
                "share_referral_old",
            ]:
                await handlers["referrals"].show_referral_menu(callback)

            elif data.startswith("browse_renewal_plans_"):
                await handlers["purchase"].show_subscription_plans(
                    callback, source_subscription_id=int(data.removeprefix("browse_renewal_plans_"))
                )
            elif data == "purchase_subscription":
                await handlers["purchase"].show_subscription_plans(callback)
            elif data.startswith("cancel_purchase_"):
                await handlers["purchase"].cancel_purchase(callback, data.removeprefix("cancel_purchase_"))
            elif data == "purchase_question":
                await callback.answer()
            elif data.startswith("pf:"):
                await handlers["purchase"].handle_plan_filter(callback)
            elif data.startswith("purchase_category_"):
                category = data.removeprefix("purchase_category_")
                await handlers["purchase"].show_plans_by_category(callback, category)
            elif data == "purchase_special":
                await handlers["purchase"].show_special_offers(callback)
            elif data.startswith("plans_page_"):
                category, special, page = data.removeprefix("plans_page_").rsplit("_", 2)
                await handlers["purchase"].show_plans_page(callback, category, bool(int(special)), int(page))
            elif data == "service_guide":
                await handlers["purchase"].show_service_guide(callback)
            elif data.startswith("select_plan_"):
                plan_id = int(data.split("_")[2])
                await handlers["purchase"].select_catalog_plan(callback, plan_id)
            elif data.startswith("purchase_coupon_"):
                await handlers["purchase"].request_purchase_coupon(
                    callback, data.removeprefix("purchase_coupon_")
                )
            elif data.startswith("purchase_nocredit_"):
                plan_id = int(data.removeprefix("purchase_nocredit_"))
                await handlers["purchase"].initiate_purchase(
                    callback, plan_id, use_wallet_credit=False
                )
            elif data.startswith("purchase_plan_"):
                plan_id = int(data.split("_")[2])
                await handlers["purchase"].initiate_purchase(callback, plan_id)
            elif data.startswith("gift_plan_"):
                plan_id = int(data.split("_")[2])
                await handlers["purchase"].show_plan_details(callback, plan_id)
            elif data.startswith("buy_for_other_nocredit_"):
                plan_id = int(data.removeprefix("buy_for_other_nocredit_"))
                await handlers["purchase"].initiate_purchase(
                    callback, plan_id, "other", use_wallet_credit=False
                )
            elif data.startswith("buy_for_other_"):
                plan_id = int(data.split("_")[3])
                await handlers["purchase"].initiate_purchase(callback, plan_id, "other", use_wallet_credit=False)


            elif data.startswith("admin_confirm_wallet_"):
                payment_id = int(data.split("_")[3])
                await handlers["wallet"].admin_confirm_payment(callback, payment_id)
            elif data.startswith("admin_reject_wallet_"):
                payment_id = int(data.split("_")[3])
                await handlers["wallet"].admin_reject_payment(callback, payment_id)


            elif data.startswith("admin_confirm_payment_"):
                payment_id = int(data.split("_")[3])
                await handlers["purchase"].admin_confirm_payment(callback, payment_id)
            elif data.startswith("admin_reject_payment_"):
                payment_id = int(data.split("_")[3])
                await handlers["purchase"].admin_reject_payment(callback, payment_id)


            elif data.startswith("payment_manual_receipt_"):
                await handlers["purchase"].payment_done(callback, data[len("payment_manual_receipt_"):], manual_receipt=True)
            elif data.startswith("payment_done_"):
                parts = data.split("_")
                if len(parts) >= 3:
                    order_id = parts[2]
                    await handlers["purchase"].payment_done(callback, order_id)
                else:
                    await callback.answer("❌ شناسه سفارش نامعتبر است.", show_alert=True)
            elif data.startswith("payment_not_done_"):
                parts = data.split("_")
                if len(parts) >= 4:
                    order_id = parts[3]
                    await handlers["purchase"].payment_not_done(callback, order_id)
                else:
                    await callback.answer("❌ شناسه سفارش نامعتبر است.", show_alert=True)
            elif data.startswith("payment_methods_"):
                order_id = data.removeprefix("payment_methods_")
                await handlers["purchase"].show_payment_methods_for_order(
                    callback, order_id
                )
            elif data.startswith("payment_wallet_"):
                order_id = data.removeprefix("payment_wallet_")
                await handlers["purchase"].process_wallet_payment(
                    callback, order_id
                )
            elif data.startswith("payment_card_transfer_"):
                order_id = data.removeprefix("payment_card_transfer_")
                await handlers["purchase"].show_card_transfer_payment(
                    callback, order_id
                )
            elif data.startswith("payment_"):
                await callback.answer(
                    "❌ این روش پرداخت برای خرید مستقیم اشتراک پشتیبانی نمی‌شود.",
                    show_alert=True,
                )
            elif data.startswith("select_card_"):
                parts = data.split("_", 3)
                if len(parts) == 4:
                    try:
                        card_id = int(parts[2])
                    except ValueError:
                        await callback.answer("❌ شناسه کارت نامعتبر است.", show_alert=True)
                    else:
                        await handlers["purchase"].show_selected_card(
                            callback, parts[3], card_id
                        )
                else:
                    await callback.answer("❌ شناسه سفارش نامعتبر است.", show_alert=True)
            # در متد route_callback اضافه کنید:

            # Wallet callbacks
            elif data == "wallet":
                await handlers["wallet"].show_wallet(callback)
            elif data == "charge_wallet":
                await handlers["wallet"].show_charge_options(callback)
            elif data == "charge_custom":
                await handlers["wallet"].request_custom_amount(callback)
            elif data.startswith("charge_amount_"):
                parts = data.split("_")
                if len(parts) >= 3:
                    amount = float(parts[2])
                    await handlers["wallet"].initiate_charge(callback, amount)
            elif data.startswith("wallet_pay_card_"):
                parts = data.split("_")
                if len(parts) >= 4:
                    amount = float(parts[3])
                    await handlers["wallet"].show_card_payment(callback, amount)
            elif data == "wallet_send_receipt":
                await handlers["wallet"].prompt_send_receipt(callback)
            elif data.startswith("wallet_pay_gateway_"):
                parts = data.split("_")
                if len(parts) >= 4:
                    amount = float(parts[3])
                    await handlers["wallet"].show_gateway_payment(callback, amount)
            elif data.startswith("wallet_gw_"):
                # Format: wallet_gw_{gateway_id}_{amount_cents}
                parts = data.split("_")
                if len(parts) >= 4:
                    gateway_id = int(parts[2])
                    amount_cents = int(parts[3])
                    await handlers["wallet"].process_gateway_payment(
                        callback, gateway_id, amount_cents
                    )
            elif data.startswith("wallet_pay_crypto_"):
                parts = data.split("_")
                if len(parts) >= 4:
                    amount = float(parts[3])
                    await handlers["wallet"].show_crypto_payment(callback, amount)
            elif data.startswith("wallet_crypto_"):
                # Format: wallet_crypto_{crypto_id}_{amount_cents}
                parts = data.split("_")
                if len(parts) >= 4:
                    crypto_id = int(parts[2])
                    amount_cents = int(parts[3])
                    await handlers["wallet"].show_crypto_address(
                        callback, crypto_id, amount_cents
                    )
            elif data.startswith("copy_crypto_addr_"):
                payment_id = data.replace("copy_crypto_addr_", "")
                await handlers["wallet"].copy_crypto_address(callback, payment_id)
            elif data.startswith("send_txid_"):
                payment_id = data.replace("send_txid_", "")
                await handlers["wallet"].request_txid(callback, payment_id)
            elif data.startswith("wallet_pay_stars_"):
                parts = data.split("_")
                if len(parts) >= 4:
                    amount = float(parts[3])
                    await handlers["wallet"].show_stars_payment(callback, amount)
            elif data.startswith("wallet_stars_pay_"):
                # Format: wallet_stars_pay_{stars}_{amount_cents}
                parts = data.split("_")
                if len(parts) >= 5:
                    stars = int(parts[3])
                    amount_cents = int(parts[4])
                    await handlers["wallet"].process_stars_payment(
                        callback, stars, amount_cents
                    )
            elif data.startswith("wallet_history_"):
                try:
                    page = int(data.split("_")[2])
                    await handlers["wallet"].show_wallet_history(callback, page)
                except (ValueError, IndexError):
                    await handlers["wallet"].show_wallet_history(callback, 1)
            elif data == "wallet_noop":
                await handlers["wallet"].noop(callback)
            elif data == "wallet_coupon":
                await handlers["wallet"].show_coupon_input(callback)
            elif data == "wallet":
                await handlers["wallet"].show_wallet(callback)
            elif data == "charge_wallet":
                await handlers["wallet"].show_charge_options(callback)
            elif data.startswith("charge_amount_"):
                parts = data.split("_")
                if len(parts) >= 3:
                    amount = int(parts[2])
                    await handlers["wallet"].initiate_charge(callback, amount)
            elif data == "wallet_history":
                await handlers["wallet"].show_wallet_history(callback)

            elif data == "my_subscriptions":
                await handlers["subscriptions"].show_my_subscriptions(callback)
            elif data == "my_own_subscriptions":
                await handlers["subscriptions"].show_own_subscriptions(callback)
            elif data == "family_subscriptions":
                await handlers["subscriptions"].show_family_subscriptions(callback)
            elif data == "renewal_page":
                await handlers["subscriptions"].show_renewal_page(callback)
            elif data.startswith("rename_subscription_"):
                try:
                    sub_id = int(data.removeprefix("rename_subscription_"))
                except ValueError:
                    await callback.answer("❌ درخواست نامعتبر است.", show_alert=True)
                else:
                    await handlers["subscriptions"].start_rename_subscription(callback, sub_id)
            elif data.startswith("renewal_plans_page_"):
                try:
                    sub_id_text, page_text = data.removeprefix("renewal_plans_page_").split("_", 1)
                    sub_id, page = int(sub_id_text), int(page_text)
                except ValueError:
                    await callback.answer("❌ درخواست نامعتبر است.", show_alert=True)
                else:
                    await handlers["subscriptions"].show_renewal_details(callback, sub_id, page=page)
            elif data.startswith("renewal_details_"):
                sub_id = int(data.removeprefix("renewal_details_"))
                await handlers["subscriptions"].show_renewal_details(callback, sub_id)
            elif data.startswith("subscription_claim_"):
                try:
                    claim_id = int(data.removeprefix("subscription_claim_"))
                except ValueError:
                    await callback.answer("❌ درخواست نامعتبر است.", show_alert=True)
                else:
                    await handlers["subscriptions"].show_subscription_claim(callback, claim_id)
            elif data.startswith("renewal_checkout_"):
                payload = data.removeprefix("renewal_checkout_").rsplit("_", 1)
                if len(payload) != 2 or not payload[0].isdecimal() or payload[1] not in {"credit", "nocredit"}:
                    await callback.answer("درخواست نامعتبر است.", show_alert=True)
                else:
                    await handlers["purchase"].purchase_plan_for_subscription(
                        callback, subscription_id=int(payload[0]), plan_id=None,
                        use_wallet_credit=(payload[1] == "credit"),
                    )
            elif data.startswith("repurchase_subscription_"):
                sub_id = int(data.removeprefix("repurchase_subscription_"))
                await handlers["purchase"].repurchase_subscription(callback, sub_id)
            elif data.startswith("renew_nocredit_"):
                payload = data.removeprefix("renew_nocredit_")
                sub_id_text, plan_id_text = payload.split("_", 1)
                await handlers["purchase"].purchase_plan_for_subscription(
                    callback, int(sub_id_text), int(plan_id_text), use_wallet_credit=False
                )
            elif data.startswith("renew_with_plan_"):
                payload = data.removeprefix("renew_with_plan_")
                sub_id_text, plan_id_text = payload.split("_", 1)
                await handlers["purchase"].purchase_plan_for_subscription(
                    callback, int(sub_id_text), int(plan_id_text)
                )
            elif data.startswith("hide_subscription_"):
                try:
                    sub_id = int(data.removeprefix("hide_subscription_"))
                except ValueError:
                    await callback.answer("❌ درخواست نامعتبر است.", show_alert=True)
                else:
                    await handlers["subscriptions"].hide_expired_subscription(callback, sub_id)
            elif data.startswith("subscription_details_"):
                sub_id = int(data.split("_")[2])
                await handlers["subscriptions"].show_subscription_details(
                    callback, sub_id
                )
            elif data.startswith("get_config_"):
                sub_id = int(data.split("_")[2])
                await handlers["subscriptions"].get_subscription_config(
                    callback, sub_id
                )
            elif data.startswith(("usage_stats_", "refresh_stats_")):
                sub_id = int(data.rsplit("_", 1)[1])
                await handlers["subscriptions"].show_usage_statistics(
                    callback, sub_id
                )
            elif data.startswith("renew_"):
                sub_id = int(data.split("_")[1])
                await handlers["subscription_hiddify"].show_subscription_details(
                    callback, sub_id
                )
            elif data.startswith("upgrade_"):
                sub_id = int(data.split("_")[1])
                await handlers["subscription_hiddify"].show_subscription_details(
                    callback, sub_id
                )
            elif data.startswith("transfer_"):
                sub_id = int(data.split("_")[1])
                await handlers["subscription_hiddify"].show_subscription_details(
                    callback, sub_id
                )
            elif data.startswith("copy_config_"):
                parts = data.split("_", 2)
                if len(parts) >= 3:
                    try:
                        config_type = parts[2].rsplit("_", 1)[0]
                        sub_id = int(parts[2].rsplit("_", 1)[1])
                        await handlers["subscription_hiddify"].copy_config(
                            callback, sub_id, config_type
                        )
                    except (ValueError, IndexError):
                        logger.error(f"Error parsing copy_config callback: {data}")
                        await callback.answer("❌ خطا در پردازش درخواست")
            elif data.startswith("download_"):
                parts = data.split("_", 2)
                if len(parts) >= 3:
                    try:
                        config_type = parts[1]
                        sub_id = int(parts[2])
                        await handlers["subscription_hiddify"].download_config(
                            callback, sub_id, config_type
                        )
                    except (ValueError, IndexError):
                        logger.error(f"Error parsing download callback: {data}")
                        await callback.answer("❌ خطا در پردازش درخواست")
            elif data.startswith("qr_codes_"):
                parts = data.split("_")
                if len(parts) >= 3:
                    try:
                        sub_id = int(parts[2])
                        await handlers["subscription_hiddify"].show_qr_codes(
                            callback, sub_id
                        )
                    except (ValueError, IndexError):
                        logger.error(f"Error parsing qr_codes callback: {data}")
                        await callback.answer("❌ خطا در پردازش درخواست")
            elif data.startswith("config_file_"):
                parts = data.split("_")
                if len(parts) >= 3:
                    try:
                        sub_id = int(parts[2])
                        await handlers["subscription_hiddify"].send_config_file(
                            callback, sub_id
                        )
                    except (ValueError, IndexError):
                        logger.error(f"Error parsing config_file callback: {data}")
                        await callback.answer("❌ خطا در پردازش درخواست")

            elif data.startswith("get_apps_"):
                sub_id = int(data.split("_")[2])
                await handlers["subscription_hiddify"].show_apps_menu(callback, sub_id)
            elif data.startswith("apps_android_"):
                sub_id = int(data.split("_")[2])
                await handlers["subscription_hiddify"].show_apps_by_platform(
                    callback, sub_id, "android"
                )
            elif data.startswith("apps_ios_"):
                sub_id = int(data.split("_")[2])
                await handlers["subscription_hiddify"].show_apps_by_platform(
                    callback, sub_id, "ios"
                )
            elif data.startswith("apps_windows_"):
                sub_id = int(data.split("_")[2])
                await handlers["subscription_hiddify"].show_apps_by_platform(
                    callback, sub_id, "windows"
                )
            elif data.startswith("apps_linux_"):
                sub_id = int(data.split("_")[2])
                await handlers["subscription_hiddify"].show_apps_by_platform(
                    callback, sub_id, "linux"
                )
            elif data.startswith("apps_mac_"):
                sub_id = int(data.split("_")[2])
                await handlers["subscription_hiddify"].show_apps_by_platform(
                    callback, sub_id, "mac"
                )
            elif data.startswith("apps_all_"):
                sub_id = int(data.split("_")[2])
                await handlers["subscription_hiddify"].show_apps_by_platform(
                    callback, sub_id, "all"
                )

            elif data.startswith("show_config_"):
                sub_id = int(data.split("_")[2])
                idx = int(data.split("_")[3])
                await handlers["subscription_hiddify"].show_config_by_protocol(
                    callback, sub_id, idx
                )
            elif data.startswith("copy_vless_"):
                sub_id = int(data.split("_")[2])
                await handlers["subscription_hiddify"].copy_config(
                    callback, sub_id, "vless"
                )
            elif data.startswith("copy_vmess_"):
                sub_id = int(data.split("_")[2])
                await handlers["subscription_hiddify"].copy_config(
                    callback, sub_id, "vmess"
                )
            elif data.startswith("copy_trojan_"):
                sub_id = int(data.split("_")[2])
                await handlers["subscription_hiddify"].copy_config(
                    callback, sub_id, "trojan"
                )
            elif data.startswith("copy_sub_link_"):
                sub_id = int(data.split("_")[3])
                await callback.answer("📋 لینک اشتراک کپی شد!")
            elif data.startswith("qr_"):
                sub_id = int(data.split("_")[1])
                idx = int(data.split("_")[2])
                await handlers["subscription_hiddify"].show_qr_code(
                    callback, sub_id, idx
                )

            elif data.startswith("mtproxies_"):
                sub_id = int(data.split("_")[1])
                await handlers["subscription_hiddify"].show_mtproxies(callback, sub_id)

            elif data.startswith("short_url_"):
                sub_id = int(data.split("_")[2])
                await handlers["subscription_hiddify"].get_short_url(callback, sub_id)

            elif data == "active_challenges":
                await handlers["challenges"].show_active_challenges(callback)
            elif data.startswith("challenge_accept_"):
                try:
                    challenge_id = int(data.removeprefix("challenge_accept_"))
                except ValueError:
                    await callback.answer("چالش نامعتبر است.", show_alert=True)
                else:
                    await handlers["challenges"].accept_challenge(callback, challenge_id)
            elif data.startswith("challenge_decline_"):
                try:
                    challenge_id = int(data.removeprefix("challenge_decline_"))
                except ValueError:
                    await callback.answer("چالش نامعتبر است.", show_alert=True)
                else:
                    await handlers["challenges"].decline_challenge(callback, challenge_id)
            elif data.startswith("challenge_tier_"):
                try:
                    tier_id = int(data.removeprefix("challenge_tier_"))
                except ValueError:
                    await callback.answer("سطح چالش نامعتبر است.", show_alert=True)
                else:
                    await handlers["challenges"].select_tier(callback, tier_id)
            elif data.startswith("challenge_page_"):
                payload = data.removeprefix("challenge_page_").split("_")
                if len(payload) == 2 and all(piece.isdecimal() for piece in payload):
                    await handlers["challenges"].show_challenge_page(callback, int(payload[0]), int(payload[1]))
                else:
                    await callback.answer("درخواست نامعتبر است.", show_alert=True)
            elif data.startswith("challenge_terms_"):
                await handlers["challenges"].show_challenge_terms(callback, int(data.removeprefix("challenge_terms_")))
            elif data.startswith("challenge_card_"):
                payload = data.removeprefix("challenge_card_").split("_")
                if len(payload) == 2 and all(piece.isdecimal() for piece in payload):
                    await handlers["challenges"].show_challenge_card(callback, int(payload[0]), int(payload[1]))
                else:
                    await callback.answer("درخواست نامعتبر است.", show_alert=True)
            elif data.startswith("challenge_pay_"):
                try:
                    challenge_id = int(data.removeprefix("challenge_pay_"))
                except ValueError:
                    await callback.answer("چالش نامعتبر است.", show_alert=True)
                else:
                    await handlers["challenges"].show_challenge_payment(callback, challenge_id)
            elif data == "service_survey_start":
                await handlers["survey"].start(callback)
            elif data.startswith("survey_rate_"):
                parts = data.removeprefix("survey_rate_").rsplit("_", 1)
                if len(parts) != 2:
                    await callback.answer("امتیاز نامعتبر است.", show_alert=True)
                else:
                    key, raw_score = parts
                    try:
                        score = int(raw_score)
                    except ValueError:
                        await callback.answer("امتیاز نامعتبر است.", show_alert=True)
                    else:
                        await handlers["survey"].rate(callback, key, score)
            elif data == "academy_other_apps":
                await handlers["useful_content"].show_other_apps(callback)
            elif data.startswith("academy_app_"):
                await handlers["useful_content"].show_app(callback, data.removeprefix("academy_app_"))
            elif data.startswith("academy_platform_"):
                family, platform = data.removeprefix("academy_platform_").rsplit("_", 1)
                await handlers["useful_content"].show_app(callback, family, platform)
            elif data.startswith("academy_file_"):
                await handlers["useful_content"].send_installer(callback, int(data.removeprefix("academy_file_")))
            elif data == "useful_content":
                await handlers["useful_content"].show_menu(callback)
            elif data.startswith("useful_category_"):
                category, _, page = data.removeprefix("useful_category_").partition(":")
                if page:
                    await handlers["useful_content"].show_category(callback, category, page=int(page))
                else:
                    await handlers["useful_content"].show_category(callback, category)
            elif data.startswith("useful_item_"):
                item_id = int(data.removeprefix("useful_item_"))
                await handlers["useful_content"].show_item(callback, item_id)

            # ── Support System Callbacks ─────────────────────────────────────
            elif data == "support":
                await handlers["support"].show_support_menu(callback)
            elif data == "create_ticket":
                await handlers["support"].show_create_ticket(callback)
            elif data in {"ticket_custom_subject", "ticket_topics", "ticket_options"}:
                destination = {"ticket_custom_subject": "subject", "ticket_topics": "category", "ticket_options": "options"}[data]
                await handlers["support"].ticket_navigation(callback, destination)
            elif data == "ticket_noop":
                await callback.answer()
            elif data == "ticket_continue":
                await handlers["support"].continue_ticket(callback)
            elif data.startswith("ticket_app_"):
                await handlers["support"].select_ticket_option(callback,"client_app",data.removeprefix("ticket_app_"))
            elif data.startswith("ticket_net_"):
                await handlers["support"].select_ticket_option(callback,"internet_types",data.removeprefix("ticket_net_"))
            elif data.startswith("ticket_provider_"):
                await handlers['support'].select_ticket_provider(callback, data.removeprefix('ticket_provider_'))
            elif data.startswith("ticket_service_"):
                await handlers["support"].select_ticket_option(callback,"service_type",data.removeprefix("ticket_service_"))
            elif data.startswith("ticket_device_"):
                await handlers["support"].select_ticket_device(callback, data.removeprefix("ticket_device_"))
            elif data.startswith("ticket_cat_"):
                cat_id = int(data.replace("ticket_cat_", ""))
                await handlers["support"].handle_ticket_category(callback, cat_id)

            elif data.startswith("subscriptions_page_"):
                await handlers["subscriptions"].show_my_subscriptions(callback, page=int(data.removeprefix("subscriptions_page_")))
            elif data == "my_tickets":
                await handlers["support"].show_my_tickets(callback, page=1)
            elif data.startswith("tickets_page_"):
                page = int(data.replace("tickets_page_", ""))
                await handlers["support"].show_my_tickets(callback, page=page)
            elif data.startswith("ticket_history_"):
                ticket_part, _, page_part = data.removeprefix('ticket_history_').partition(':')
                await handlers['support'].show_ticket_history(callback, int(ticket_part), int(page_part or 0))
            elif data.startswith("ticket_details_"):
                ticket_id = int(data.replace("ticket_details_", ""))
                await handlers["support"].show_ticket_details(callback, ticket_id)

            elif data.startswith("ticket_reply_"):
                ticket_id = int(data.replace("ticket_reply_", ""))
                await handlers["support"].start_ticket_reply(callback, ticket_id)
            elif data.startswith("ticket_close_"):
                ticket_id = int(data.replace("ticket_close_", ""))
                await handlers["support"].close_ticket(callback, ticket_id)

            elif data.startswith("ticket_rate_") and not data.startswith("ticket_rate_submit_"):
                ticket_id = int(data.replace("ticket_rate_", ""))
                await handlers["support"].show_rating_options(callback, ticket_id)
            elif data.startswith("ticket_rate_submit_"):
                parts = data.replace("ticket_rate_submit_", "").split("_")
                ticket_id = int(parts[0])
                rating = int(parts[1])
                await handlers["support"].submit_rating(callback, ticket_id, rating)

            elif data == "faq":
                await handlers["support"].show_faq(callback, page=1)
            elif data.startswith("faq_page_"):
                page = int(data.replace("faq_page_", ""))
                await handlers["support"].show_faq(callback, page=page)
            elif data.startswith("faq_article_"):
                article_id = int(data.replace("faq_article_", ""))
                await handlers["support"].show_faq_article(callback, article_id)
            elif data.startswith("faq_helpful_"):
                article_id = int(data.replace("faq_helpful_", ""))
                await handlers["support"].vote_faq(callback, article_id, is_helpful=True)
            elif data.startswith("faq_not_helpful_"):
                article_id = int(data.replace("faq_not_helpful_", ""))
                await handlers["support"].vote_faq(callback, article_id, is_helpful=False)
            elif data == "faq_search":
                await handlers["support"].start_faq_search(callback)

            elif data == "contact_info":
                await handlers["support"].show_contact_info(callback)
            elif data == "ticket_noop":
                await callback.answer()
            elif data == "rewards":
                await handlers["rewards"].show_rewards(callback)
            elif data.startswith("claim_reward:"):
                await handlers["rewards"].redeem_reward(callback, data.partition(":")[2])
            elif data == "important_prescription":
                await handlers["rewards"].show_important_prescription(callback)
            elif data == "how_to_earn":
                await handlers["rewards"].show_how_to_earn(callback)
            elif data == "leaderboard":
                await handlers["rewards"].show_leaderboard(callback)
            elif data == "achievements":
                await handlers["rewards"].show_achievements(callback)
            elif data.startswith("achievements_page_"):
                try:
                    page = int(data.rsplit("_", 1)[1])
                except ValueError:
                    page = 1
                await handlers["rewards"].show_achievements(callback, page=page)
            elif data.startswith("claim_achievement_"):
                try:
                    achievement_id = int(data.rsplit("_", 1)[1])
                except ValueError:
                    await callback.answer("دستاورد نامعتبر است.", show_alert=True)
                else:
                    await handlers["rewards"].claim_achievement(
                        callback, achievement_id
                    )
            elif data == "upgrade_level":
                await handlers["rewards"].show_rewards(callback)

            elif data == "statistics":
                await handlers["stats"].show_statistics(callback)
            elif data == "detailed_stats":
                await handlers["stats"].show_detailed_stats(callback)
            elif data == "subscription_stats":
                await handlers["stats"].show_subscription_stats(callback)

            elif data == "help":
                await handlers["help"].show_help_menu(callback)
            elif data == "help_usage":
                await handlers["help"].show_usage_guide(callback)
            elif data == "about":
                await handlers["help"].show_about(callback)
            elif data == "terms":
                await handlers["help"].show_terms(callback)
            elif data == "privacy":
                await handlers["help"].show_privacy(callback)

            elif data == "admin_list_panel_users":
                await handlers["admin_hiddify"].list_panel_users(callback)

            elif data == "admin_list_connectix_users":
                await handlers["admin_hiddify"].list_connectix_users(callback)

            elif data.startswith("admin_connectix_users_page_"):
                try:
                    page = int(data.rsplit("_", 1)[1])
                    await handlers["admin_hiddify"].list_connectix_users(callback, page)
                except ValueError:
                    await callback.answer("❌ صفحه نامعتبر")

            elif data.startswith("admin_users_page_"):
                try:
                    page = int(data.rsplit("_", 1)[1])
                    await handlers["admin_hiddify"].show_user_list_page(callback, page)
                except (ValueError, IndexError):
                    await callback.answer("❌ صفحه نامعتبر")

            elif data.startswith("admin_view_panel_user_"):
                user_uuid = data[len("admin_view_panel_user_") :]
                await handlers["admin_hiddify"].view_panel_user_details(
                    callback, user_uuid
                )

            elif data.startswith("admin_edit_panel_user_"):
                user_uuid = data[len("admin_edit_panel_user_") :]
                await handlers["admin_hiddify"].start_edit_panel_user(
                    callback, user_uuid
                )

            elif data.startswith("admin_euf_"):
                rest = data[len("admin_euf_") :]
                user_uuid = rest.rsplit("_", 1)[0]
                field = rest.rsplit("_", 1)[1]
                await handlers["admin_hiddify"].start_edit_user_field(
                    callback, user_uuid, field
                )

            elif data.startswith("admin_eum_"):
                rest = data[len("admin_eum_") :]
                user_uuid = rest.rsplit("_", 1)[0]
                mode = rest.rsplit("_", 1)[1]
                await handlers["admin_hiddify"].apply_user_mode_change(
                    callback, user_uuid, mode
                )

            elif data.startswith("admin_toggle_user_"):
                user_uuid = data[len("admin_toggle_user_") :]
                await handlers["admin_hiddify"].toggle_panel_user_status(
                    callback, user_uuid
                )

            elif data.startswith("admin_delete_panel_user_"):
                user_uuid = data[len("admin_delete_panel_user_") :]
                await handlers["admin_hiddify"].delete_panel_user(callback, user_uuid)

            elif data.startswith("admin_cdu_"):
                user_uuid = data[len("admin_cdu_") :]
                await handlers["admin_hiddify"].confirm_delete_user(callback, user_uuid)

            elif data.startswith("admin_reset_user_"):
                user_uuid = data[len("admin_reset_user_") :]
                await handlers["admin_hiddify"].reset_user_usage(callback, user_uuid)

            elif data.startswith("admin_cru_"):
                user_uuid = data[len("admin_cru_") :]
                await handlers["admin_hiddify"].confirm_reset_usage(callback, user_uuid)

            elif data == "admin_search_panel_user":
                await handlers["admin_hiddify"].start_search_panel_user(callback)

            elif data == "admin_add_panel_user":
                await handlers["admin_hiddify"].start_add_panel_user(callback)

            elif data == "admin_update_usage":
                await handlers["admin_hiddify"].update_user_usage(callback)

            elif data.startswith("avu_"):
                user_uuid = data[4:]
                await handlers["admin_hiddify"].view_panel_user_details(
                    callback, user_uuid
                )

            elif data.startswith("aeu_"):
                user_uuid = data[4:]
                await handlers["admin_hiddify"].start_edit_panel_user(
                    callback, user_uuid
                )

            elif data.startswith("aup_"):
                try:
                    page = int(data[4:])
                    await handlers["admin_hiddify"].show_user_list_page(callback, page)
                except ValueError:
                    await callback.answer("❌ صفحه نامعتبر")

            elif data == "admin_noop":
                await callback.answer()

            elif data.startswith("admin_toggle_user_"):
                user_uuid = data[len("admin_toggle_user_") :]
                await handlers["admin_hiddify"].toggle_panel_user_status(
                    callback, user_uuid
                )

            elif data.startswith("admin_reset_user_"):
                user_uuid = data[len("admin_reset_user_") :]
                await handlers["admin_hiddify"].reset_user_usage(callback, user_uuid)

            elif data.startswith("admin_cru_"):
                user_uuid = data[len("admin_cru_") :]
                await handlers["admin_hiddify"].confirm_reset_usage(callback, user_uuid)

            elif data.startswith("admin_delete_panel_user_"):
                user_uuid = data[len("admin_delete_panel_user_") :]
                await handlers["admin_hiddify"].delete_panel_user(callback, user_uuid)

            elif data.startswith("admin_cdu_"):
                user_uuid = data[len("admin_cdu_") :]
                await handlers["admin_hiddify"].confirm_delete_user(callback, user_uuid)

            elif data.startswith("admin_euf_"):
                rest = data[len("admin_euf_") :]

                last_us = rest.rfind("_")
                user_uuid = rest[:last_us]
                field = rest[last_us + 1 :]
                await handlers["admin_hiddify"].start_edit_user_field(
                    callback, user_uuid, field
                )

            elif data.startswith("admin_eum_"):
                rest = data[len("admin_eum_") :]
                last_us = rest.rfind("_")
                user_uuid = rest[:last_us]
                mode = rest[last_us + 1 :]
                await handlers["admin_hiddify"].apply_user_mode_change(
                    callback, user_uuid, mode
                )

            elif data == "admin_list_panel_users":
                await handlers["admin_hiddify"].list_panel_users(callback)

            elif data == "admin_add_panel_user":
                await handlers["admin_hiddify"].start_add_panel_user(callback)

            elif data == "admin_search_panel_user":
                await handlers["admin_hiddify"].start_search_panel_user(callback)

            elif data == "admin_update_usage":
                await handlers["admin_hiddify"].update_user_usage(callback)

            elif data == "admin_panel_users":
                await handlers["admin_hiddify"].show_panel_users_menu(callback)

            elif data == "admin_panel_users":
                await handlers["admin_hiddify"].show_panel_users_menu(callback)
            elif data in {"admin_edit_welcome_message", "admin_edit_contact_info"}:
                field = "welcome_message" if data == "admin_edit_welcome_message" else "contact_email"
                await handlers["admin_hiddify"].control_prompt(callback, user, "brandtext", "متن جدید را وارد کنید:", field=field, back="admin_bot_settings")
            elif data == "admin_edit_main_menu":
                await handlers["admin_hiddify"].control_main_menu(callback)
            elif data.startswith("admin_menu_toggle_"):
                await handlers["admin_hiddify"].toggle_main_menu(callback, data.removeprefix("admin_menu_toggle_"))
            elif data == "admin_sync_users":
                await handlers["admin_hiddify"].update_user_usage(callback)
            elif data == "admin_panel_stats":
                await handlers["admin_hiddify"].show_server_status(callback)
            elif data.startswith("admin_revenue_chart_"):
                await handlers["admin_hiddify"].show_revenue_chart(callback, int(data.removeprefix("admin_revenue_chart_")))
            elif data.startswith("crypto_network_"):
                await handlers["admin_hiddify"].handle_crypto_network_selection(callback, data.removeprefix("crypto_network_"))
            elif data == "admin":
                await handlers["admin_hiddify"].show_admin_menu(callback)
            elif data == "admin_dashboard":
                await handlers["admin_hiddify"].show_dashboard(callback)
            elif data == "admin_users":
                await handlers["admin_hiddify"].show_users_management(callback)
            elif data == "admin_orders":
                await handlers["admin_hiddify"].show_orders_management(callback)
            elif data == "admin_today_sales":
                await handlers["admin_hiddify"].show_today_sales(callback)
            elif data.startswith("admin_today_sales_"):
                try:
                    page = int(data.removeprefix("admin_today_sales_"))
                except ValueError:
                    await callback.answer("❌ درخواست نامعتبر است", show_alert=True)
                else:
                    await handlers["admin_hiddify"].show_today_sales(callback, page)
            elif data.startswith("admin_today_sale_"):
                try:
                    payment_id = int(data.removeprefix("admin_today_sale_"))
                except ValueError:
                    await callback.answer("❌ درخواست نامعتبر است", show_alert=True)
                else:
                    await handlers["admin_hiddify"].show_today_sale_details(callback, payment_id)
            elif data == "admin_tickets":
                await handlers["admin_hiddify"].show_tickets_management(callback)
            elif data == "admin_broadcast":
                await handlers["admin_hiddify"].show_broadcast_menu(callback)
            elif data == "admin_settings":
                await handlers["admin_hiddify"].show_settings(callback)
            elif data == "admin_search_user":
                await handlers["admin_hiddify"].request_search_username(callback)
            elif data == "admin_stats":
                await handlers["admin_hiddify"].show_dashboard(callback)
            elif data == "admin_ticket_stats":
                await handlers["admin_hiddify"].show_tickets_management(callback)

            elif data == "admin_panel_admins":
                await handlers["admin_hiddify"].show_panel_admins_menu(callback)
            elif data == "admin_list_panel_admins":
                await handlers["admin_hiddify"].list_panel_admins(callback)
            elif data == "admin_add_panel_admin":
                await handlers["admin_hiddify"].start_add_panel_admin(callback)
            elif data == "admin_search_panel_admin":
                await handlers["admin_hiddify"].start_search_panel_admin(callback)
            elif data == "admin_sync_panel_admins":
                await handlers["admin_hiddify"].sync_panel_admins(callback)
            elif data.startswith("admin_view_panel_admin_"):
                admin_uuid = data.replace("admin_view_panel_admin_", "")
                await handlers["admin_hiddify"].view_panel_admin_details(
                    callback, admin_uuid
                )
            elif data.startswith("admin_edit_panel_admin_"):
                admin_uuid = data.replace("admin_edit_panel_admin_", "")
                await handlers["admin_hiddify"].start_edit_panel_admin(
                    callback, admin_uuid
                )
            elif data.startswith("admin_delete_panel_admin_"):
                admin_uuid = data.replace("admin_delete_panel_admin_", "")
                await handlers["admin_hiddify"].delete_panel_admin(callback, admin_uuid)
            elif data.startswith("admin_mode_"):
                mode = data.replace("admin_mode_", "")
                await handlers["admin_hiddify"].handle_panel_admin_mode_selection(
                    callback, mode
                )
            elif data.startswith("admin_can_add_"):
                can_add = data == "admin_can_add_yes"
                await handlers["admin_hiddify"].handle_panel_admin_can_add(
                    callback, can_add
                )

            elif data == "admin_panel_users":
                await handlers["admin_hiddify"].show_panel_users_menu(callback)
            elif data == "admin_list_panel_users":
                await handlers["admin_hiddify"].list_panel_users(callback)
            elif data == "admin_add_panel_user":
                await handlers["admin_hiddify"].start_add_panel_user(callback)
            elif data == "admin_search_panel_user":
                await callback.answer("🔍 جستجوی کاربر پنل")
            elif data == "admin_update_usage":
                await handlers["admin_hiddify"].update_user_usage(callback)

            elif data == "admin_server_status":
                await handlers["admin_hiddify"].show_server_status(callback)
            elif data == "admin_panel_settings":
                await handlers["admin_hiddify"].show_panel_settings(callback)
            elif data.startswith("admin_view_panel_user_"):
                user_uuid = data.replace("admin_view_panel_user_", "")
                await handlers["admin_hiddify"].view_panel_user_details(
                    callback, user_uuid
                )
            elif data.startswith("admin_edit_panel_user_"):
                user_uuid = data.replace("admin_edit_panel_user_", "")
                await handlers["admin_hiddify"].start_edit_panel_user(
                    callback, user_uuid
                )
            elif data.startswith("admin_toggle_user_"):
                user_uuid = data.replace("admin_toggle_user_", "")
                await handlers["admin_hiddify"].toggle_panel_user_status(
                    callback, user_uuid
                )
            elif data.startswith("admin_delete_panel_user_"):
                user_uuid = data.replace("admin_delete_panel_user_", "")
                await handlers["admin_hiddify"].delete_panel_user(callback, user_uuid)

            elif data == "admin_pending_orders":
                await handlers["admin_hiddify"].list_orders(callback,"pending" )
            
            elif data == "admin_completed_orders":
                await handlers["admin_hiddify"].list_orders(callback, "completed")
            elif data == "admin_failed_orders":
                await handlers["admin_hiddify"].list_orders(callback, "failed")
            elif data == "admin_paid_orders":
                await handlers["admin_hiddify"].list_orders(callback, "paid")
            elif data == "admin_all_orders":
                await handlers["admin_hiddify"].list_orders(callback, "all")
            elif data == "admin_refresh_orders":
                await handlers["admin_hiddify"].refresh_orders(callback)
            # pagination
            elif data.startswith("aop_"):
                await handlers["admin_hiddify"].show_order_list_page(callback, int(data.split("_")[-1]))
            elif data.startswith("aod_"):
                await handlers["admin_hiddify"].view_order_details(callback, data.split("_")[-1])
            elif data.startswith("aoc_"):
                await handlers["admin_hiddify"].change_order_status(callback, *data.removeprefix("aoc_").split("_", 1))
            elif data.startswith("aost_"):
                await handlers["admin_hiddify"].start_order_status_picker(callback, data.split("_")[-1])
            elif data.startswith("aoan_"):
                await handlers["admin_hiddify"].start_order_admin_note(callback, data.split("_")[-1])
            elif data.startswith("admin_view_order_"):
                order_id = int(data.replace("admin_view_order_", ""))
                await handlers["admin_hiddify"].view_order_details(callback, order_id)
            elif data.startswith("admin_cancel_order_"):
                order_id = int(data.replace("admin_cancel_order_", ""))
                await handlers["admin_hiddify"].cancel_order(callback, order_id)
            elif data.startswith("admin_confirm_order_"):
                order_id = int(data.replace("admin_confirm_order_", ""))
                await handlers["admin_hiddify"].confirm_order(callback, order_id)

            elif data == "admin_open_tickets":
                await handlers["admin_hiddify"].show_open_tickets(callback)
            elif data == "admin_in_progress_tickets":
                await handlers["admin_hiddify"].show_in_progress_tickets(callback)
            elif data == "admin_resolved_tickets":
                await handlers["admin_hiddify"].show_resolved_tickets(callback)
            elif data.startswith("admin_view_ticket_"):
                ticket_id = int(data.replace("admin_view_ticket_", ""))
                await handlers["admin_hiddify"].view_ticket_details(callback, ticket_id)
            elif data.startswith("admin_assign_ticket_"):
                ticket_id = int(data.replace("admin_assign_ticket_", ""))
                await handlers["admin_hiddify"].assign_ticket(callback, ticket_id)
            elif data.startswith("admin_close_ticket_"):
                ticket_id = int(data.replace("admin_close_ticket_", ""))
                await handlers["admin_hiddify"].close_ticket(callback, ticket_id)
            elif data.startswith("admin_reopen_ticket_"):
                ticket_id = int(data.replace("admin_reopen_ticket_", ""))
                await handlers["admin_hiddify"].reopen_ticket(callback, ticket_id)

            elif data == "admin_broadcast_all":
                await handlers["admin_hiddify"].start_broadcast(callback, "all")
            elif data == "admin_broadcast_active":
                await handlers["admin_hiddify"].start_broadcast(callback, "active")
            elif data == "admin_broadcast_inactive":
                await handlers["admin_hiddify"].start_broadcast(callback, "inactive")
            elif data == "admin_broadcast_premium":
                await handlers["admin_hiddify"].start_broadcast(callback, "premium")
            elif data == "admin_broadcast_send":
                await handlers["admin_hiddify"].confirm_broadcast_send(callback)
            elif data == "admin_cancel_broadcast":
                await handlers["admin_hiddify"].cancel_broadcast(callback)

            elif data == "admin_edit_brand_info":
                await handlers["admin_hiddify"].show_brand_settings(callback)
            elif data == "admin_payment_settings":
                await handlers["admin_hiddify"].show_payment_settings(callback)
            elif data == "admin_bot_settings":
                await handlers["admin_hiddify"].show_bot_settings(callback)

            # Payment management callbacks
            elif data == "admin_payment_gateways":
                await handlers["admin_hiddify"].show_payment_gateways(callback)
            elif data == "admin_payment_history":
                await handlers["admin_hiddify"].show_payment_history_page(callback, 1)
            elif data.startswith("admin_payment_history_"):
                page = int(data.replace("admin_payment_history_", ""))
                await handlers["admin_hiddify"].show_payment_history_page(
                    callback, page
                )
            elif data == "admin_revenue_report":
                await handlers["admin_hiddify"].show_revenue_report(callback)
            elif data == "admin_revenue_chart":
                await handlers["admin_hiddify"].show_revenue_chart(callback)
            elif data == "admin_export_revenue":
                await handlers["admin_hiddify"].export_revenue_excel(callback)

            # Payment gateway management
            elif data == "admin_add_gateway":
                await handlers["admin_hiddify"].add_payment_gateway(callback)
            elif data.startswith("gw_type_"):
                gw_type = data.replace("gw_type_", "")
                await handlers["admin_hiddify"].handle_gateway_type_selection(
                    callback, gw_type
                )
            elif data == "admin_manage_cards":
                await handlers["admin_hiddify"].manage_cards(callback)
            elif data == "admin_manage_crypto":
                await handlers["admin_hiddify"].manage_crypto(callback)

            # Card management callbacks
            elif data == "admin_add_card":
                await handlers["admin_hiddify"].add_payment_card(callback)
            elif data == "admin_edit_cards":
                await handlers["admin_hiddify"].edit_cards_list(callback)
            elif data == "admin_delete_card":
                await handlers["admin_hiddify"].delete_card_list(callback)
            elif data.startswith("admin_edit_card_"):
                card_id = int(data.replace("admin_edit_card_", ""))
                await handlers["admin_hiddify"].edit_card_details(callback, card_id)
            elif data.startswith("admin_card_field_"):
                parts = data.replace("admin_card_field_", "").split("_")
                card_id = int(parts[0])
                field = "_".join(parts[1:])
                await handlers["admin_hiddify"].start_edit_card_field(
                    callback, card_id, field
                )
            elif data.startswith("admin_card_toggle_"):
                card_id = int(data.replace("admin_card_toggle_", ""))
                await handlers["admin_hiddify"].toggle_card_status(callback, card_id)
            elif data.startswith("admin_confirm_delete_card_"):
                card_id = int(data.replace("admin_confirm_delete_card_", ""))
                await handlers["admin_hiddify"].confirm_delete_card(callback, card_id)
            elif data.startswith("admin_do_delete_card_"):
                card_id = int(data.replace("admin_do_delete_card_", ""))
                await handlers["admin_hiddify"].do_delete_card(callback, card_id)

            # Crypto management callbacks
            elif data == "admin_add_crypto":
                await handlers["admin_hiddify"].add_crypto_currency(callback)
            elif data == "admin_edit_cryptos":
                await handlers["admin_hiddify"].edit_cryptos_list(callback)
            elif data == "admin_delete_crypto":
                await handlers["admin_hiddify"].delete_crypto_list(callback)
            elif data == "admin_update_crypto_rates":
                await handlers["admin_hiddify"].update_crypto_rates(callback)
            elif data.startswith("admin_edit_crypto_"):
                crypto_id = int(data.replace("admin_edit_crypto_", ""))
                await handlers["admin_hiddify"].edit_crypto_details(callback, crypto_id)
            elif data.startswith("admin_crypto_field_"):
                parts = data.replace("admin_crypto_field_", "").split("_")
                crypto_id = int(parts[0])
                field = "_".join(parts[1:])
                await handlers["admin_hiddify"].start_edit_crypto_field(
                    callback, crypto_id, field
                )
            elif data.startswith("admin_crypto_toggle_"):
                crypto_id = int(data.replace("admin_crypto_toggle_", ""))
                await handlers["admin_hiddify"].toggle_crypto_status(
                    callback, crypto_id
                )
            elif data.startswith("admin_confirm_delete_crypto_"):
                crypto_id = int(data.replace("admin_confirm_delete_crypto_", ""))
                await handlers["admin_hiddify"].confirm_delete_crypto(
                    callback, crypto_id
                )
            elif data.startswith("admin_do_delete_crypto_"):
                crypto_id = int(data.replace("admin_do_delete_crypto_", ""))
                await handlers["admin_hiddify"].do_delete_crypto(callback, crypto_id)

            # Payment search and filter
            elif data == "admin_search_payment":
                await handlers["admin_hiddify"].search_payment(callback)
            elif data == "admin_filter_payments":
                await handlers["admin_hiddify"].filter_payments_by_status(callback)
            elif data.startswith("admin_payments_status_"):
                raw = data.removeprefix("admin_payments_status_")
                status, page_text = raw.rsplit("_", 1) if raw.rsplit("_", 1)[-1].isdigit() else (raw, "1")
                page = max(1, int(page_text))
                await handlers["admin_hiddify"].show_payments_by_status(
                    callback, status, page
                )

            # Brand settings callbacks
            elif data == "admin_edit_brand_name":
                await handlers["admin_hiddify"].edit_brand_name(callback)
            elif data == "admin_edit_brand_description":
                await handlers["admin_hiddify"].edit_brand_description(callback)

            # Ticket messages callbacks
            elif data.startswith("admin_ticket_messages_"):
                ticket_id = int(data.replace("admin_ticket_messages_", ""))
                await handlers["admin_hiddify"].show_ticket_messages(
                    callback, ticket_id
                )
            elif data.startswith("admin_reply_ticket_"):
                ticket_id = int(data.replace("admin_reply_ticket_", ""))
                await handlers["admin_hiddify"].start_ticket_reply(callback, ticket_id)

            elif data in ["payment_methods_back", "back_to_plans"]:
                await handlers["purchase"].show_subscription_plans(callback)
            elif data in ["payment_methods_"]:
                await handlers["purchase"].show_subscription_plans(callback)

            else:
                if behavior:
                    behavior.outcome = "unhandled"
                logger.info(f"Unhandled callback: {data}")
                await callback.answer(f"⚙️ {data}")

        except ValueError as e:
            if behavior:
                behavior.outcome = "failed"
            logger.error(f"ValueError handling callback {callback.data}: {e}")
            await callback.answer("❌ خطا در پردازش درخواست.")
        except Exception as e:
            if behavior:
                behavior.outcome = "failed"
            logger.error(f"Error handling callback {callback.data}: {e}")
            await callback.answer("❌ خطا در پردازش درخواست.")

        finally:
            if behavior:
                if behavior.outcome == "received":
                    behavior.outcome = "handled"
                await behavior.asave(update_fields=["outcome"])

    async def show_wallet(self, callback: CallbackQuery, handler: BaseHandler):
        """Show wallet information"""
        user, _ = await handler.get_or_create_user(callback.from_user)

        from apps.orders.models import Wallet

        try:
            wallet = await Wallet.objects.aget(user=user, brand=handler.brand)
        except Wallet.DoesNotExist:
            wallet = await Wallet.objects.acreate(
                user=user,
                brand=handler.brand,
                balance=0,
                currency=handler.brand.currency,
                is_active=True,
            )

        text = f"""
💰 کیف پول

موجودی فعلی: {handler.format_price(wallet.balance, wallet.currency)}
وضعیت: {"🟢 فعال" if wallet.is_active else "🔴 غیرفعال"}

برای شارژ کیف پول، از گزینه‌ی خرید اشتراک استفاده کنید.
        """

        keyboard = handler.create_keyboard(
            [
                [
                    {"text": "💳 شارژ کیف پول", "callback_data": "charge_wallet"},
                    {"text": "📊 تاریخچه", "callback_data": "wallet_history"},
                ],
                [{"text": "🔙 بازگشت", "callback_data": "main_menu"}],
            ]
        )

        try:
            await handler.edit_message_with_keyboard(
                callback.message.chat.id, callback.message.message_id, text, keyboard
            )
        except Exception as e:
            logger.warning(f"Could not edit wallet message: {e}")
            await handler.send_message_with_keyboard(
                callback.message.chat.id, text, keyboard
            )

        await callback.answer()

    async def show_wallet_history(self, callback: CallbackQuery, handler: BaseHandler):
        """Show wallet transaction history"""
        user, _ = await handler.get_or_create_user(callback.from_user)

        from apps.orders.models import Wallet

        try:
            wallet = await Wallet.objects.aget(user=user, brand=handler.brand)
        except Wallet.DoesNotExist:
            await callback.answer("❌ کیف پول یافت نشد.")
            return

        text = f"""
📊 تاریخچه کیف پول

موجودی فعلی: {handler.format_price(wallet.balance, wallet.currency)}

-traکنش‌های اخیر:
"""

        transactions = []
        async for txn in wallet.transactions.all()[:5]:
            transactions.append(txn)

        if transactions:
            for txn in transactions:
                icon = "➕" if txn.amount > 0 else "➖"
                text += f"{icon} {handler.format_price(abs(txn.amount), wallet.currency)} - {txn.description}\n"
        else:
            text += "❌ تراکنشی موجود نیست.\n"

        keyboard = handler.create_keyboard(
            [[{"text": "🔙 بازگشت", "callback_data": "wallet"}]]
        )

        try:
            await handler.edit_message_with_keyboard(
                callback.message.chat.id, callback.message.message_id, text, keyboard
            )
        except Exception as e:
            logger.warning(f"Could not edit wallet history message: {e}")
            await handler.send_message_with_keyboard(
                callback.message.chat.id, text, keyboard
            )

        await callback.answer()

    async def show_support_menu(self, callback: CallbackQuery, handler: BaseHandler):
        """Show support menu"""
        text = f"""
🔧 پشتیبانی {handler.brand.name}

چگونه می‌توانیم به شما کمک کنیم؟
        """

        keyboard = handler.create_keyboard(
            [
                [
                    {"text": "🎫 ثبت تیکت", "callback_data": "create_ticket"},
                    {"text": "📋 تیکت‌های من", "callback_data": "my_tickets"},
                ],
                [{"text": "📚 آکادمی(محتواهای کاربردی)", "callback_data": "useful_content"}],
                [
                    {"text": "📞 اطلاعات تماس", "callback_data": "contact_info"},
                    {"text": "🔙 بازگشت", "callback_data": "main_menu"},
                ],
            ]
        )

        try:
            await handler.edit_message_with_keyboard(
                callback.message.chat.id, callback.message.message_id, text, keyboard
            )
        except Exception as e:
            logger.warning(f"Could not edit support menu message: {e}")
            await handler.send_message_with_keyboard(
                callback.message.chat.id, text, keyboard
            )

        await callback.answer()

    async def show_create_ticket(self, callback: CallbackQuery, handler: BaseHandler):
        """Show ticket creation menu"""
        text = """
🎫 ثبت تیکت جدید

لطفاً موضوع تیکت خود را انتخاب کنید:
        """

        keyboard = handler.create_keyboard(
            [
                [
                    {"text": "🌐 مشکل در اتصال", "callback_data": "ticket_connection"},
                    {"text": "💳 مشکل در پرداخت", "callback_data": "ticket_payment"},
                ],
                [
                    {
                        "text": "📱 مشکل در اشتراک",
                        "callback_data": "ticket_subscription",
                    },
                    {"text": "📝 سایر مسائل", "callback_data": "ticket_other"},
                ],
                [{"text": "🔙 بازگشت", "callback_data": "support"}],
            ]
        )

        try:
            await handler.edit_message_with_keyboard(
                callback.message.chat.id, callback.message.message_id, text, keyboard
            )
        except Exception as e:
            logger.warning(f"Could not edit create ticket message: {e}")
            await handler.send_message_with_keyboard(
                callback.message.chat.id, text, keyboard
            )

        await callback.answer()

    async def handle_ticket_creation(
        self, callback: CallbackQuery, handler: BaseHandler, ticket_type: str
    ):
        """Handle ticket creation based on type"""
        text = f"""
🎫 ثبت تیکت: {self.get_ticket_type_name(ticket_type)}

لطفاً توضیحات مشکل خود را وارد کنید:
        """

        await self.send_message_with_keyboard(
            callback.message.chat.id,
            text,
            handler.create_keyboard(
                [[{"text": "🔙 بازگشت", "callback_data": "create_ticket"}]]
            ),
        )
        await callback.answer()

    def get_ticket_type_name(self, ticket_type: str) -> str:
        """Get Persian name for ticket type"""
        types = {
            "connection": "مشکل در اتصال",
            "payment": "مشکل در پرداخت",
            "subscription": "مشکل در اشتراک",
            "other": "سایر مسائل",
        }
        return types.get(ticket_type, ticket_type)

    async def show_my_tickets(self, callback: CallbackQuery, handler: BaseHandler):
        """Show user's tickets"""
        text = """
📋 تیکت‌های من

شما هنوز هیچ تیکتی ندارید.

برای ثبت تیکت جدید از منوی بالا استفاده کنید.
        """

        keyboard = handler.create_keyboard(
            [
                [{"text": "🎫 ثبت تیکت جدید", "callback_data": "create_ticket"}],
                [{"text": "🔙 بازگشت", "callback_data": "support"}],
            ]
        )

        try:
            await handler.edit_message_with_keyboard(
                callback.message.chat.id, callback.message.message_id, text, keyboard
            )
        except Exception as e:
            logger.warning(f"Could not edit my tickets message: {e}")
            await handler.send_message_with_keyboard(
                callback.message.chat.id, text, keyboard
            )

        await callback.answer()

    async def show_faq(self, callback: CallbackQuery, handler: BaseHandler):
        """Show frequently asked questions"""
        text = """
❓ سوالات متداول

در حال حاضر سوالات متداول در دسترس نیست.
        """

        keyboard = handler.create_keyboard(
            [[{"text": "🔙 بازگشت", "callback_data": "support"}]]
        )

        try:
            await handler.edit_message_with_keyboard(
                callback.message.chat.id, callback.message.message_id, text, keyboard
            )
        except Exception as e:
            logger.warning(f"Could not edit FAQ message: {e}")
            await handler.send_message_with_keyboard(
                callback.message.chat.id, text, keyboard
            )

        await callback.answer()

    async def show_contact_info(self, callback: CallbackQuery, handler: BaseHandler):
        """Show contact information"""
        text = f"""
📞 اطلاعات تماس

برای ارتباط با پشتیبانی:
📧 ایمیل: {handler.brand.support_email or handler.brand.contact_email}
        """

        keyboard = handler.create_keyboard(
            [[{"text": "🔙 بازگشت", "callback_data": "support"}]]
        )

        try:
            await handler.edit_message_with_keyboard(
                callback.message.chat.id, callback.message.message_id, text, keyboard
            )
        except Exception as e:
            logger.warning(f"Could not edit contact info message: {e}")
            await handler.send_message_with_keyboard(
                callback.message.chat.id, text, keyboard
            )

        await callback.answer()


    async def show_statistics(self, callback: CallbackQuery, handler: BaseHandler):
        """Show user statistics"""
        user, _ = await handler.get_or_create_user(callback.from_user)

        from apps.subscriptions.models import Subscription

        subscription_count = await Subscription.objects.filter(
            user=user, brand=handler.brand, status="active"
        ).acount()

        text = f"""
📊 آمار شما

👤 نام کاربری: {user.username}
📱 تلفن: {user.phone_number or "ثبت نشده"}
📅 تاریخ عضویت: {user.created_at.strftime("%Y/%m/%d")}

اشتراک‌های فعال: {subscription_count}
معرفی شده توسط: {user.referred_by.username if user.referred_by else "خودتان"}
امتیازات: {user.reward_points}
مدرک پزشک: {user.level}
        """

        keyboard = handler.create_keyboard(
            [
                [{"text": "📈 آمار جامع‌تر", "callback_data": "detailed_stats"}],
                [{"text": "🔙 بازگشت", "callback_data": "main_menu"}],
            ]
        )

        try:
            await handler.edit_message_with_keyboard(
                callback.message.chat.id, callback.message.message_id, text, keyboard
            )
        except Exception as e:
            logger.warning(f"Could not edit statistics message: {e}")
            await handler.send_message_with_keyboard(
                callback.message.chat.id, text, keyboard
            )

        await callback.answer()

    async def show_detailed_stats(self, callback: CallbackQuery, handler: BaseHandler):
        """Show detailed user statistics"""
        user, _ = await handler.get_or_create_user(callback.from_user)

        text = f"""
📈 آمار جامع شما

� نام کاربری: {user.username}
📧 ایمیل: {user.email or "ثبت نشده"}
📱 تلفن: {user.phone_number or "ثبت نشده"}
📅 تاریخ عضویت: {user.created_at.strftime("%Y/%m/%d")}
📍 شهر: {user.userprofile.city if hasattr(user, "userprofile") else "ثبت نشده"}

💰 کیف پول: {handler.format_price(user.wallet_balance, handler.brand.currency)}
🎁 امتیازات: {user.reward_points}
🔬 مدرک پزشک: {user.level}

🛒 خریدهای اخیر: {user.total_purchases}
💸 مبلغ کل خرید: {handler.format_price(user.total_spent, handler.brand.currency)}

👥 معرفی‌ها: {user.referral_count}
        """

        keyboard = handler.create_keyboard(
            [[{"text": "🔙 بازگشت", "callback_data": "statistics"}]]
        )

        try:
            await handler.edit_message_with_keyboard(
                callback.message.chat.id, callback.message.message_id, text, keyboard
            )
        except Exception as e:
            logger.warning(f"Could not edit detailed stats message: {e}")
            await handler.send_message_with_keyboard(
                callback.message.chat.id, text, keyboard
            )

        await callback.answer()

    async def show_marketing_tools(self, callback: CallbackQuery, handler: BaseHandler):
        """Show marketing tools for referrals"""
        user, _ = await handler.get_or_create_user(callback.from_user)

        bot_username = (
            handler.brand.bot_username or handler.bot._me.username
            if handler.bot._me
            else handler.brand.slug
        )
        referral_url = f"https://t.me/{bot_username}?start={user.referral_code}"

        text = f"""
📣 ابزارهای بازاریابی

لینک معرفی شما:
{referral_url}

از این لینک برای معرفی دوستان خود استفاده کنید.
        """

        keyboard = handler.create_keyboard(
            [
                [{"text": "📤 اشتراک‌گذاری", "callback_data": "share_marketing"}],
                [{"text": "🔙 بازگشت", "callback_data": "referral_system"}],
            ]
        )

        try:
            await handler.edit_message_with_keyboard(
                callback.message.chat.id, callback.message.message_id, text, keyboard
            )
        except Exception as e:
            logger.warning(f"Could not edit marketing tools message: {e}")
            await handler.send_message_with_keyboard(
                callback.message.chat.id, text, keyboard
            )

        await callback.answer()

    async def get_brand_from_token(self, token: str) -> Optional[Brand]:
        """Get brand by bot token"""
        try:
            return await Brand.objects.aget(bot_token=token)
        except Brand.DoesNotExist:
            return None

    async def process_webhook(self, token: str, update_data: dict):
        """Process webhook update for specific brand"""
        brand = await self.get_brand_from_token(token)
        if not brand or brand.slug not in self.brand_dispatchers:
            logger.warning(f"Unknown token in webhook: {token}")
            return

        try:
            update = Update(**update_data)
            bot = self.brand_bots[brand.slug]
            dp = self.brand_dispatchers[brand.slug]

            await dp.feed_webhook_update(bot, update)

        except Exception as e:
            logger.error(f"Error processing webhook for {brand.name}: {e}")

    async def start_polling(self):
        """Keep active brand bots synchronized with admin changes."""
        while True:
            try:
                await self.reconcile_brands()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Brand bot reconciliation failed")
            await asyncio.sleep(settings.BOT_RELOAD_INTERVAL_SECONDS)

    async def setup_webhooks(self):
        """Setup webhooks for all brands"""
        for brand_slug, bot in self.brand_bots.items():
            try:
                brand = await Brand.objects.aget(slug=brand_slug)
                if brand.webhook_url:
                    webhook_url = f"{brand.webhook_url}/bot/{brand.bot_token}"
                    dp = self.brand_dispatchers[brand_slug]
                    await bot.set_webhook(
                        webhook_url, allowed_updates=dp.resolve_used_update_types()
                    )
                    logger.info(f"Webhook set for {brand.name}: {webhook_url}")
            except Exception as e:
                logger.error(f"Failed to set webhook for {brand_slug}: {e}")


multi_dispatcher = MultiBrandDispatcher()


async def webhook_handler(request):
    """Handle incoming webhooks"""
    token = request.match_info["token"]
    update_data = await request.json()

    await multi_dispatcher.process_webhook(token, update_data)
    return web.Response(status=200)


def create_webhook_app():
    """Create aiohttp app for webhooks"""
    app = web.Application()
    app.router.add_post("/bot/{token}", webhook_handler)
    return app


async def start_bots():
    """Run the bot supervisor and apply brand changes as they are saved."""
    if settings.USE_WEBHOOK:
        await multi_dispatcher.initialize_brands()
        await multi_dispatcher.setup_webhooks()
        logger.info("Bots configured for webhook mode")
    else:
        await multi_dispatcher.start_polling()
