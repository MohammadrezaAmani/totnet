"""Telegram administration of referral activation and earned media."""

from html import escape

from aiogram.exceptions import TelegramAPIError
from asgiref.sync import sync_to_async
from django.core.exceptions import ValidationError

from apps.bot.models import BotState
from apps.referrals.models import MarketingMaterial, ReferralAccessPolicy
from apps.support.academy import capture_message, send_message

from .base import BaseHandler

PREFIX = "admin_marketing:"
PAGE = 10


def button(text, route):
    return [{"text": text, "callback_data": PREFIX + route}]


class MarketingAdminHandler(BaseHandler):
    async def screen(self, callback, text, rows):
        await self.edit_message_with_keyboard(
            callback.message.chat.id, callback.message.message_id, text,
            self.create_keyboard(rows),
        )
        await callback.answer()

    async def prompt(self, callback, user, action, message, back, **data):
        await self.update_user_state(
            user, BotState.StateType.ADMIN_ACTION,
            {"action": "marketing", "marketing_action": action, **data},
        )
        await self.screen(callback, message, [button("لغو", back)])

    async def item(self, item_id):
        return await MarketingMaterial.objects.aget(pk=item_id, brand=self.brand)

    async def handle_callback(self, callback, user, route_override=None):
        if not await self.has_admin_access(user):
            await callback.answer("دسترسی ندارید.", show_alert=True)
            return
        await self.update_user_state(user, BotState.StateType.MAIN_MENU)
        route = (route_override or (callback.data or "").removeprefix(PREFIX)).split(":")
        action = route[0]
        try:
            if action == "menu":
                await self.screen(callback, "👥 مدیریت معرفی و محتواهای تبلیغاتی", [
                    button("🔐 فعال‌سازی معرفی دوستان", "gate"),
                    button("🧰 محتواهای تبلیغاتی", "list:1"),
                    [{"text": "بازگشت", "callback_data": "admin"}],
                ])
            elif action == "gate":
                policy, _ = await ReferralAccessPolicy.objects.aget_or_create(brand=self.brand)
                media_type = (policy.activation_media or {}).get("kind") or "ثبت نشده"
                await self.screen(
                    callback,
                    f"🔐 فعال‌سازی معرفی دوستان\n"
                    f"وضعیت: {'فعال' if policy.is_active else 'غیرفعال'}\n"
                    f"تأخیر بعد از اولین خرید: {policy.delay_hours} ساعت\n"
                    f"پیام: {escape(policy.activation_text or '—')}\n"
                    f"رسانه: {escape(media_type)}"
                    + ("\nبرای ارسال اعلان، ویدیو را ثبت کنید." if media_type != "video" else ""),
                    [button("فعال / غیرفعال", "toggle"),
                     button("⏳ تغییر تأخیر", "edit:delay"),
                     button("✏️ متن اعلان", "edit:notice"),
                     button("🎬 ویدیو اعلان", "edit:activation_media"),
                     button("حذف رسانه اعلان", "clear:activation_media"),
                     button("بازگشت", "menu")],
                )
            elif action == "toggle":
                policy, _ = await ReferralAccessPolicy.objects.aget_or_create(brand=self.brand)
                policy.is_active = not policy.is_active
                await policy.asave(update_fields=["is_active", "updated_at"])
                await self.handle_callback_reentry(callback, user, "gate")
            elif action == "clear":
                policy, _ = await ReferralAccessPolicy.objects.aget_or_create(brand=self.brand)
                policy.activation_media = {}
                await policy.asave(update_fields=["activation_media", "updated_at"])
                await self.handle_callback_reentry(callback, user, "gate")
            elif action == "edit":
                field = route[1]
                if field not in {"delay", "notice", "activation_media"}:
                    raise ValueError
                labels = {
                    "delay": "تأخیر بر حسب ساعت را ارسال کنید.",
                    "notice": "متن اعلان فعال‌سازی را ارسال کنید.",
                    "activation_media": "ویدیو اعلان را با کپشن ارسال کنید.",
                }
                await self.prompt(callback, user, field, labels[field], "gate")
            elif action == "list":
                page = max(1, int(route[1]))
                qs = MarketingMaterial.objects.filter(brand=self.brand).order_by("pk")
                entries = [item async for item in qs[(page-1)*PAGE:(page*PAGE)+1]]
                rows = [button("➕ محتوای جدید", "new")]
                rows += [button(
                    f"{'🟢' if item.is_active else '⚪️'} {item.name[:50]} — {item.unlock_referrals} معرفی",
                    f"item:{item.pk}",
                ) for item in entries[:PAGE]]
                if page > 1:
                    rows.append(button("◀️ قبلی", f"list:{page-1}"))
                if len(entries) > PAGE:
                    rows.append(button("بعدی ▶️", f"list:{page+1}"))
                rows.append(button("بازگشت", "menu"))
                await self.screen(callback, "🧰 محتواهای تبلیغاتی", rows)
            elif action == "new":
                await self.prompt(callback, user, "new", "عنوان محتوای جدید را ارسال کنید.", "list:1")
            else:
                item = await self.item(int(route[1]))
                if action == "item":
                    await self.screen(
                        callback,
                        f"🧰 <b>{escape(item.name)}</b>\n"
                        f"تارگت: {item.unlock_referrals} معرفی موفق\n"
                        f"وضعیت: {'منتشر شده' if item.is_active else 'غیرفعال'}\n"
                        f"رسانه: {escape((item.telegram_payload or {}).get('kind') or 'ثبت نشده')}",
                        [button("✏️ عنوان", f"field:{item.pk}:name"),
                         button("🎯 تعداد معرفی", f"field:{item.pk}:unlock_referrals"),
                         button("📥 متن / عکس / ویدیو / فایل", f"field:{item.pk}:payload"),
                         button("👁 پیش‌نمایش", f"preview:{item.pk}"),
                         button("🔔 ارسال اعلان آنلاک: " + ("روشن" if item.notify_on_unlock else "خاموش"), f"notify:{item.pk}"),
                         button("فعال / غیرفعال", f"toggleitem:{item.pk}"),
                         button("بازگشت", "list:1")],
                    )
                elif action == "field":
                    field = route[2]
                    if field not in {"name", "unlock_referrals", "payload"}:
                        raise ValueError
                    label = {"name": "عنوان جدید را بفرستید.",
                             "unlock_referrals": "حداقل تعداد معرفی‌های موفق را ارسال کنید (صفر = آزاد).",
                             "payload": "متن، ویدیو، عکس، GIF یا فایل را با کپشن ارسال کنید."}[field]
                    await self.prompt(callback, user, field, label, f"item:{item.pk}", item_id=item.pk)
                elif action == "notify":
                    item.notify_on_unlock = not item.notify_on_unlock
                    await item.asave(update_fields=["notify_on_unlock", "updated_at"])
                    await self.handle_callback_reentry(callback, user, f"item:{item.pk}")
                elif action == "toggleitem":
                    if not item.telegram_payload and not item.image and not item.video and not item.content:
                        await callback.answer("ابتدا محتوا را ارسال کنید.", show_alert=True)
                        return
                    item.is_active = not item.is_active
                    await item.asave(update_fields=["is_active", "updated_at"])
                    await self.handle_callback_reentry(callback, user, f"item:{item.pk}")
                elif action == "preview":
                    if item.telegram_payload:
                        await send_message(self.bot, callback.message.chat.id, item.telegram_payload)
                    else:
                        await self.bot.send_message(callback.message.chat.id, "محتوای تلگرام ثبت نشده است.")
                    await callback.answer()
                else:
                    raise ValueError
        except (MarketingMaterial.DoesNotExist, ValueError, IndexError, KeyError, TelegramAPIError):
            await callback.answer("محتوا یا عملیات در دسترس نیست.", show_alert=True)

    async def handle_callback_reentry(self, callback, user, route):
        await self.handle_callback(callback, user, route_override=route)

    async def handle_message(self, message, user, state):
        if not await self.has_admin_access(user):
            await self.update_user_state(user, BotState.StateType.MAIN_MENU)
            return
        data = state.state_data or {}
        if state.current_state != BotState.StateType.ADMIN_ACTION or data.get("action") != "marketing":
            return
        operation = data.get("marketing_action")
        try:
            if operation == "new":
                name = (message.text or "").strip()
                if not 1 <= len(name) <= 100:
                    raise ValueError("عنوان باید بین ۱ تا ۱۰۰ کاراکتر باشد.")
                item = await MarketingMaterial.objects.acreate(
                    brand=self.brand, name=name, material_type=MarketingMaterial.MaterialType.VIDEO,
                    is_active=False,
                )
                destination = f"item:{item.pk}"
            elif operation in {"notice", "delay", "activation_media"}:
                policy, _ = await ReferralAccessPolicy.objects.aget_or_create(brand=self.brand)
                if operation == "notice":
                    value = (message.text or "").strip()
                    if not 1 <= len(value) <= 900:
                        raise ValueError("متن باید بین ۱ تا ۹۰۰ کاراکتر باشد.")
                    policy.activation_text = value
                    fields = ["activation_text", "updated_at"]
                elif operation == "delay":
                    raw = (message.text or "").strip()
                    if not raw.isdecimal() or int(raw) > 24 * 365:
                        raise ValueError("تأخیر معتبر ارسال کنید.")
                    policy.delay_hours = int(raw)
                    fields = ["delay_hours", "updated_at"]
                else:
                    payload = capture_message(message, self.bot.id)
                    if payload["kind"] != "video":
                        raise ValueError("ویدیو اعلان را با کپشن ارسال کنید.")
                    policy.activation_media = payload
                    fields = ["activation_media", "updated_at"]
                await sync_to_async(policy.full_clean)()
                await policy.asave(update_fields=fields)
                destination = "gate"
            else:
                item = await self.item(data["item_id"])
                if operation == "name":
                    name = (message.text or "").strip()
                    if not 1 <= len(name) <= 100:
                        raise ValueError("عنوان معتبر ارسال کنید.")
                    item.name = name
                    fields = ["name", "updated_at"]
                elif operation == "unlock_referrals":
                    raw = (message.text or "").strip()
                    if not raw.isdecimal() or int(raw) > 100000:
                        raise ValueError("عدد معتبر ارسال کنید.")
                    item.unlock_referrals = int(raw)
                    fields = ["unlock_referrals", "updated_at"]
                elif operation == "payload":
                    payload = capture_message(message, self.bot.id)
                    item.telegram_payload = payload
                    kinds = {"video": MarketingMaterial.MaterialType.VIDEO,
                             "photo": MarketingMaterial.MaterialType.BANNER,
                             "animation": MarketingMaterial.MaterialType.BANNER,
                             "text": MarketingMaterial.MaterialType.TEXT_TEMPLATE}
                    item.material_type = kinds.get(payload["kind"], MarketingMaterial.MaterialType.SOCIAL_POST)
                    fields = ["telegram_payload", "material_type", "updated_at"]
                else:
                    raise ValueError("عملیات نامعتبر است.")
                await item.asave(update_fields=fields)
                destination = f"item:{item.pk}"
            await self.update_user_state(user, BotState.StateType.MAIN_MENU)
            await message.answer("ذخیره شد.", reply_markup=self.create_keyboard([button("بازگشت", destination)]))
        except (KeyError, MarketingMaterial.DoesNotExist, ValidationError, ValueError) as exc:
            await message.answer(str(exc) if isinstance(exc, ValueError) else "مقدار معتبر ارسال کنید.")
