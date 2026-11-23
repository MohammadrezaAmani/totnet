"""Manage Academy lessons directly inside the brand's Telegram bot."""

from html import escape

from aiogram.exceptions import TelegramAPIError
from asgiref.sync import sync_to_async
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.validators import URLValidator

from apps.bot.models import BotState
from apps.support.academy import (
    capture_message,
    change_message,
    save_message,
    send_message,
)
from apps.support.models import UsefulContent

from .base import BaseHandler
from .useful_content import UsefulContentHandler

PAGE_SIZE = 12
PREFIX = "admin_academy:"


def button(text, route):
    return [{"text": text, "callback_data": PREFIX + route}]


class AcademyAdminHandler(BaseHandler):
    async def screen(self, callback, text, rows):
        await self.edit_message_with_keyboard(
            callback.message.chat.id,
            callback.message.message_id,
            text,
            self.create_keyboard(rows),
        )
        await callback.answer()

    async def lesson(self, lesson_id):
        return await UsefulContent.objects.aget(pk=lesson_id, brand=self.brand)

    async def prompt(self, callback, user, action, text, back, **data):
        await self.update_user_state(user, BotState.StateType.MAIN_MENU)
        await self.update_user_state(
            user,
            BotState.StateType.ADMIN_ACTION,
            {"action": "academy", "academy_action": action, **data},
        )
        await self.screen(callback, text, [button("🔙 لغو", back)])

    async def handle_callback(self, callback, user):
        if not await self.has_admin_access(user):
            await callback.answer("دسترسی ندارید.", show_alert=True)
            return
        await self.update_user_state(user, BotState.StateType.MAIN_MENU)
        parts = callback.data.removeprefix(PREFIX).split(":")
        action = parts[0]
        try:
            if action == "menu":
                rows = [
                    button(label, f"cat:{key}:1")
                    for key, label in UsefulContentHandler.CATEGORY_LABELS.items()
                ]
                rows.append([{"text": "🔙 بازگشت", "callback_data": "admin"}])
                await self.screen(callback, "📚 مدیریت آکادمی", rows)
            elif action == "cat":
                category, page = parts[1], max(1, int(parts[2]))
                label = UsefulContentHandler.CATEGORY_LABELS[category]
                qs = UsefulContent.objects.filter(
                    brand=self.brand, category=category
                ).order_by("display_order", "pk")
                items = [
                    i async for i in qs[(page - 1) * PAGE_SIZE : page * PAGE_SIZE + 1]
                ]
                rows = [button("➕ آموزش جدید", f"new:{category}")]
                rows += [
                    button(
                        ("🟢 " if i.is_active else "⚪️ ") + i.title[:70],
                        f"item:{i.pk}:1",
                    )
                    for i in items[:PAGE_SIZE]
                ]
                if page > 1:
                    rows.append(button("◀️ قبلی", f"cat:{category}:{page - 1}"))
                if len(items) > PAGE_SIZE:
                    rows.append(button("بعدی ▶️", f"cat:{category}:{page + 1}"))
                rows.append(button("🔙 بازگشت", "menu"))
                await self.screen(callback, label, rows)
            elif action == "new":
                category = parts[1]
                if category not in UsefulContentHandler.CATEGORY_LABELS:
                    raise ValueError
                await self.prompt(
                    callback,
                    user,
                    "new",
                    "عنوان آموزش را ارسال کنید:",
                    f"cat:{category}:1",
                    category=category,
                )
            else:
                lesson = await self.lesson(int(parts[1]))
                route = f"item:{lesson.pk}:1"
                if action == "item":
                    page = max(1, int(parts[2])) if len(parts) > 2 else 1
                    await self.show_lesson(callback, lesson, page)
                elif action == "toggle":
                    lesson.is_active = not lesson.is_active
                    await lesson.asave(update_fields=["is_active", "updated_at"])
                    await self.show_lesson(callback, lesson, 1)
                elif action == "field":
                    field = parts[2]
                    labels = {
                        "title": "عنوان",
                        "description": "توضیحات",
                        "content": "متن",
                        "download_url": "لینک",
                        "display_order": "ترتیب",
                    }
                    label = labels[field]
                    await self.prompt(
                        callback,
                        user,
                        "field",
                        f"{label} جدید را ارسال کنید:"
                        + (
                            "\nبرای خالی کردن: -"
                            if field in {"description", "content", "download_url"}
                            else ""
                        ),
                        route,
                        lesson_id=lesson.pk,
                        field=field,
                    )
                elif action == "add":
                    await self.prompt(
                        callback,
                        user,
                        "add",
                        "متن، عکس، ویدیو یا فایل آموزش را ارسال کنید.",
                        route,
                        lesson_id=lesson.pk,
                    )
                elif action == "category":
                    rows = [
                        button(label, f"move:{lesson.pk}:{key}")
                        for key, label in UsefulContentHandler.CATEGORY_LABELS.items()
                    ]
                    await self.screen(
                        callback, "دسته‌بندی آموزش", rows + [button("🔙 بازگشت", route)]
                    )
                elif action == "move":
                    category = parts[2]
                    if category not in UsefulContentHandler.CATEGORY_LABELS:
                        raise ValueError
                    lesson.category = category
                    # Moving out of downloads must not leave stale installer navigation.
                    if category != UsefulContent.Category.DOWNLOADS:
                        lesson.app_family = ""
                        lesson.platform = ""
                    await lesson.asave(
                        update_fields=[
                            "category",
                            "app_family",
                            "platform",
                            "updated_at",
                        ]
                    )
                    await self.show_lesson(callback, lesson, 1)
                elif action == "block":
                    block = await lesson.messages.aget(pk=int(parts[2]))
                    await send_message(
                        self.bot, callback.message.chat.id, block.payload
                    )
                    rows = [
                        button("✏️ جایگزینی پیام", f"replace:{lesson.pk}:{block.pk}"),
                        button("⬆️ بالاتر", f"up:{lesson.pk}:{block.pk}"),
                        button("⬇️ پایین‌تر", f"down:{lesson.pk}:{block.pk}"),
                        button("🗑 حذف پیام", f"remove:{lesson.pk}:{block.pk}"),
                        button("🔙 بازگشت", route),
                    ]
                    await self.screen(callback, f"پیام {block.position}", rows)
                elif action == "replace":
                    block = await lesson.messages.aget(pk=int(parts[2]))
                    await self.prompt(
                        callback,
                        user,
                        "replace",
                        "پیام جایگزین را ارسال کنید:",
                        route,
                        lesson_id=lesson.pk,
                        block_id=block.pk,
                    )
                elif action == "remove":
                    block = await lesson.messages.aget(pk=int(parts[2]))
                    await self.screen(
                        callback,
                        "این پیام حذف شود؟",
                        [
                            button("حذف", f"delete:{lesson.pk}:{block.pk}"),
                            button("🔙 بازگشت", route),
                        ],
                    )
                elif action in {"up", "down", "delete"}:
                    await sync_to_async(change_message)(
                        brand_id=self.brand.pk,
                        lesson_id=lesson.pk,
                        message_id=int(parts[2]),
                        action=action,
                    )
                    await self.show_lesson(callback, lesson, 1)
                elif action == "removeitem":
                    await self.screen(
                        callback,
                        "این آموزش حذف شود؟",
                        [
                            button("حذف", f"deleteitem:{lesson.pk}"),
                            button("🔙 بازگشت", route),
                        ],
                    )
                elif action == "deleteitem":
                    category = lesson.category
                    await lesson.adelete()
                    await self.screen(
                        callback,
                        "آموزش حذف شد.",
                        [button("🔙 بازگشت", f"cat:{category}:1")],
                    )
                else:
                    raise ValueError
        except ObjectDoesNotExist, IndexError, KeyError, ValueError, TelegramAPIError:
            await callback.answer("محتوا یا عملیات در دسترس نیست.", show_alert=True)

    async def show_lesson(self, callback, lesson, page):
        qs = lesson.messages.all()
        blocks = [b async for b in qs[(page - 1) * PAGE_SIZE : page * PAGE_SIZE + 1]]
        rows = [
            button("➕ افزودن پیام", f"add:{lesson.pk}"),
            button("✏️ عنوان", f"field:{lesson.pk}:title"),
            button("توضیحات", f"field:{lesson.pk}:description"),
            button("متن قبلی", f"field:{lesson.pk}:content"),
            button("لینک دریافت", f"field:{lesson.pk}:download_url"),
            button("ترتیب نمایش", f"field:{lesson.pk}:display_order"),
            button("تغییر دسته‌بندی", f"category:{lesson.pk}"),
            button(
                "غیرفعال کردن" if lesson.is_active else "انتشار", f"toggle:{lesson.pk}"
            ),
        ]
        rows += [
            button(
                f"{b.position}. {b.payload.get('kind', '')} — "
                + (b.payload.get("text") or b.payload.get("caption") or "")[:40],
                f"block:{lesson.pk}:{b.pk}",
            )
            for b in blocks[:PAGE_SIZE]
        ]
        if page > 1:
            rows.append(button("◀️ قبلی", f"item:{lesson.pk}:{page - 1}"))
        if len(blocks) > PAGE_SIZE:
            rows.append(button("بعدی ▶️", f"item:{lesson.pk}:{page + 1}"))
        rows.extend(
            [
                button("🗑 حذف آموزش", f"removeitem:{lesson.pk}"),
                button("🔙 بازگشت", f"cat:{lesson.category}:1"),
            ]
        )
        await self.screen(
            callback,
            f"<b>{escape(lesson.title)}</b>\n"
            + ("منتشر شده" if lesson.is_active else "پیش‌نویس / غیرفعال"),
            rows,
        )

    async def handle_message(self, message, user, state):
        if not await self.has_admin_access(user):
            await self.update_user_state(user, BotState.StateType.MAIN_MENU)
            return
        state = await self.get_user_state(user)
        data = state.state_data or {}
        if (
            state.current_state != BotState.StateType.ADMIN_ACTION
            or data.get("action") != "academy"
        ):
            return
        action = data.get("academy_action")
        try:
            if action == "new":
                title = (message.text or "").strip()
                if not title or len(title) > 255:
                    raise ValueError("عنوان باید بین ۱ تا ۲۵۵ کاراکتر باشد.")
                category = data["category"]
                if category not in UsefulContentHandler.CATEGORY_LABELS:
                    raise ValueError("دسته‌بندی معتبر نیست.")
                lesson = await UsefulContent.objects.acreate(
                    brand=self.brand, category=category, title=title, is_active=False
                )
            else:
                lesson = await self.lesson(data["lesson_id"])
                if action in {"add", "replace"}:
                    payload = capture_message(message, self.bot.id)
                    await sync_to_async(save_message)(
                        brand_id=self.brand.pk,
                        lesson_id=lesson.pk,
                        payload=payload,
                        message_id=(
                            data.get("block_id") if action == "replace" else None
                        ),
                    )
                elif action == "field":
                    field = data["field"]
                    if (
                        field
                        not in {
                            "title",
                            "description",
                            "content",
                            "download_url",
                            "display_order",
                        }
                        or message.text is None
                    ):
                        raise ValueError("متن معتبر ارسال کنید.")
                    value = message.text.strip()
                    if field == "display_order":
                        if not value.isdecimal() or not 0 <= int(value) <= 2147483647:
                            raise ValueError("عدد معتبر ارسال کنید.")
                        value = int(value)
                    elif field == "title" and (not value or len(value) > 255):
                        raise ValueError("عنوان معتبر ارسال کنید.")
                    elif field in {"description", "content", "download_url"}:
                        value = "" if value == "-" else value
                        if field == "download_url" and value:
                            if len(value) > 1000:
                                raise ValueError("لینک معتبر ارسال کنید.")
                            URLValidator(schemes=["http", "https"])(value)
                    setattr(lesson, field, value)
                    await lesson.asave(update_fields=[field, "updated_at"])
                else:
                    raise ValueError("عملیات معتبر نیست.")
            # Keep append mode so a sequence of messages (including albums) can be sent.
            if action in {"new", "add"}:
                if action == "new":
                    await self.update_user_state(
                        user,
                        BotState.StateType.ADMIN_ACTION,
                        {
                            "action": "academy",
                            "academy_action": "add",
                            "lesson_id": lesson.pk,
                        },
                    )
                text = "پیام بعدی را ارسال کنید یا به آموزش برگردید."
            else:
                await self.update_user_state(user, BotState.StateType.MAIN_MENU)
                text = "ذخیره شد."
            await message.answer(
                text,
                reply_markup=self.create_keyboard(
                    [button("بازگشت به آموزش", f"item:{lesson.pk}:1")]
                ),
            )
        except (ObjectDoesNotExist, KeyError, ValidationError, ValueError) as exc:
            await message.answer(
                str(exc)
                if isinstance(exc, ValueError)
                else "مقدار یا محتوا معتبر نیست."
            )
