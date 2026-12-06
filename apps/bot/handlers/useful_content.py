"""Academy, platform-specific app downloads and explicit installer delivery."""

import logging
import os
from html import escape
from urllib.parse import urlparse

from aiogram.types import FSInputFile
from aiogram.exceptions import TelegramAPIError
from apps.support.academy import send_message as send_academy_message
from asgiref.sync import sync_to_async
from django.conf import settings

from apps.support.models import UsefulContent
from .base import BaseHandler

logger = logging.getLogger(__name__)


class UsefulContentHandler(BaseHandler):
    CATEGORY_LABELS = {
        UsefulContent.Category.DOWNLOADS: "📥 فایل و لینک دانلود برنامه‌ها",
        UsefulContent.Category.INSTALL: "🧩 آموزش نصب و وارد کردن اشتراک",
        UsefulContent.Category.APP_USAGE: "📘 آموزش کار با برنامه",
        UsefulContent.Category.FAQ: "❓ سوالات متداول",
        UsefulContent.Category.INTERNET_TIPS: "نکاتی برای افزایش کیفیت و سرعت اینترنت شما",
    }
    PLATFORM_LABELS = {
        "iphone": "آیفون",
        "android": "اندروید",
        "windows": "ویندوز",
        "macos": "مکینتاش",
        "linux": "لینوکس",
    }
    APP_LABELS = {"connectix": "کانکتیکس", "v2rayng": "v2rayNG", "happ": "Happ"}

    async def _render(self, callback, text, rows):
        await self.edit_message_with_keyboard(
            callback.message.chat.id,
            callback.message.message_id,
            text,
            self.create_keyboard(rows),
        )
        await callback.answer()

    async def show_menu(self, callback):
        user, _ = await self.get_or_create_user(callback.from_user)
        intro = await self.section_intro_once(user, "academy", "آموزش‌ها و راهنماهای این بخش برای استفاده بهتر از سرویس هستند.")
        rows = [
            [{"text": label, "callback_data": f"useful_category_{key}",
              "style": "success" if key in {
                  UsefulContent.Category.DOWNLOADS,
                  UsefulContent.Category.INSTALL,
                  UsefulContent.Category.APP_USAGE,
              } else None}]
            for key, label in self.CATEGORY_LABELS.items()
        ]
        from apps.support.models import ContentSection
        async for section in ContentSection.objects.filter(brand=self.brand, is_active=True).order_by("display_order", "pk"):
            rows.append([{"text": section.title, "callback_data": f"academy_section_{section.pk}"}])
        rows.append([{"text": "🔙 بازگشت", "callback_data": "main_menu"}])
        await self._render(
            callback,
            intro + "📚 <b>آکادمی(محتواهای کاربردی)</b>\n\nبخش موردنظر را انتخاب کنید:",
            rows,
        )

    async def show_category(self, callback, category, page=1):
        if category not in self.CATEGORY_LABELS:
            await callback.answer("دسته‌بندی معتبر نیست.", show_alert=True)
            return
        page = max(1, page)
        size = 15
        qs = UsefulContent.objects.filter(brand=self.brand, category=category, is_active=True).order_by("display_order", "title", "pk")
        rows = []
        if category == UsefulContent.Category.DOWNLOADS:
            # Preserve installed-app navigation, but do not expose empty groups.
            if await qs.filter(app_family="connectix").aexists():
                rows.append([{"text": "دریافت اپلیکیشن اصلی (کانکتیکس)", "callback_data": "academy_app_connectix"}])
            if await qs.exclude(app_family__in=["", "connectix"]).aexists():
                rows.append([{"text": "سایر اپلیکیشن‌ها", "callback_data": "academy_other_apps"}])
            qs = qs.filter(app_family="")
        items = [item async for item in qs[(page-1)*size:page*size+1]]
        rows.extend([[{"text": item.title[:70], "callback_data": f"useful_item_{item.pk}"}] for item in items[:size]])
        if page > 1:
            rows.append([{"text": "◀️ قبلی", "callback_data": f"useful_category_{category}:{page-1}"}])
        if len(items) > size:
            rows.append([{"text": "بعدی ▶️", "callback_data": f"useful_category_{category}:{page+1}"}])
        text = self.CATEGORY_LABELS[category]
        if not rows:
            text += "\n\nهنوز محتوایی برای این بخش ثبت نشده است."
        rows.append([{"text": "🔙 بازگشت", "callback_data": "useful_content"}])
        await self._render(callback, text, rows)

    async def show_other_apps(self, callback):
        available = {key async for key in UsefulContent.objects.filter(
            brand=self.brand, category="downloads", is_active=True
        ).values_list("app_family", flat=True).distinct()}
        rows = [
            [{"text": self.APP_LABELS[key], "callback_data": f"academy_app_{key}"}]
            for key in self.APP_LABELS if key != "connectix" and key in available
        ]
        rows.append(
            [{"text": "🔙 بازگشت", "callback_data": "useful_category_downloads"}]
        )
        await self._render(
            callback,
            "📥 <b>دریافت سایر اپلیکیشن‌های کاربردی</b>\n\nاپلیکیشن را انتخاب کنید:",
            rows,
        )

    async def show_app(self, callback, family, platform=""):
        if family not in self.APP_LABELS or (
            platform and platform not in self.PLATFORM_LABELS
        ):
            await callback.answer("گزینه معتبر نیست.", show_alert=True)
            return
        queryset = UsefulContent.objects.filter(
            brand=self.brand, category="downloads", app_family=family, is_active=True
        ).order_by("display_order", "title")
        items = [item async for item in queryset]
        if platform:
            items = [item for item in items if item.platform == platform]
        if platform and len(items) == 1 and family != "v2rayng":
            await self.show_item(callback, items[0].pk)
            return
        rows = []
        if platform:
            rows = [
                [{"text": item.title[:100], "callback_data": f"useful_item_{item.pk}"}]
                for item in items
            ]
            back = f"academy_app_{family}"
        else:
            for key, label in self.PLATFORM_LABELS.items():
                matching = [item for item in items if item.platform == key]
                if not matching:
                    continue
                rows.append(
                    [
                        {
                            "text": f"{self.APP_LABELS[family]} {label}",
                            "callback_data": f"academy_platform_{family}_{key}"
                            if len(matching) > 1
                            else f"useful_item_{matching[0].pk}",
                        }
                    ]
                )
            back = (
                "useful_category_downloads"
                if family == "connectix"
                else "academy_other_apps"
            )
        rows.append([{"text": "🔙 بازگشت", "callback_data": back}])
        await self._render(
            callback,
            f"📥 <b>{self.APP_LABELS[family]}</b>\n\nنسخه مناسب دستگاه خود را انتخاب کنید:",
            rows,
        )

    async def _item(self, item_id):
        return await UsefulContent.objects.filter(
            pk=item_id, brand=self.brand, is_active=True
        ).afirst()

    def _item_back(self, item):
        if item.app_family in {"connectix", "v2rayng"} and item.platform == "android":
            return f"academy_platform_{item.app_family}_android"
        if item.app_family:
            return f"academy_app_{item.app_family}"
        if getattr(item, "section_id", None):
            return f"academy_section_{item.section_id}"
        return f"useful_category_{item.category}"

    def _environment_file_id(self, item):
        if self.brand.bot_token != settings.TELEGRAM_BOT_TOKEN:
            return ""
        return settings.ACADEMY_TELEGRAM_FILE_IDS.get(
            (item.app_family, item.platform, item.variant), ""
        )

    def _environment_link(self, item):
        if (
            not item.download_url
            and item.app_family == "connectix"
            and item.platform == "linux"
            and self.brand.bot_token == settings.TELEGRAM_BOT_TOKEN
            and settings.CONNECTIX_LINUX_DOWNLOAD_URL
        ):
            return settings.CONNECTIX_LINUX_DOWNLOAD_URL
        return item.download_url

    async def show_item(self, callback, item_id):
        item = await self._item(item_id)
        if not item:
            await callback.answer("محتوا یافت نشد.", show_alert=True)
            return
        item.download_url = self._environment_link(item)
        lines = [f"<b>{escape(item.title)}</b>"]
        if item.description:
            lines.extend(["", escape(item.description[:700])])
        if item.content:
            lines.extend(["", escape(item.content[:2300])])
        rows = []
        if self._safe_public_url(item.download_url):
            lines.extend(["", "🔗 لینک دریافت:", escape(item.download_url)])
            rows.append([{"text": "🔗 دریافت از لینک", "url": item.download_url}])
        if item.platform not in {"iphone", "macos"} and (
            item.app_family or item.file or item.installer_url or item.telegram_file_id
        ):
            rows.append(
                [
                    {
                        "text": "📥 دریافت مستقیم فایل نصب",
                        "callback_data": f"academy_file_{item.pk}",
                    }
                ]
            )
        rows.append([{"text": "🔙 بازگشت", "callback_data": self._item_back(item)}])
        await self._render(callback, "\n".join(lines), rows)
        # A lesson may contain any number of independently stored Telegram messages.
        # Navigation stays in the original menu rather than being attached to media.
        async for block in item.messages.all():
            try:
                await send_academy_message(self.bot, callback.message.chat.id, block.payload)
            except (TelegramAPIError, ValueError):
                logger.exception("Academy message delivery failed: lesson=%s message=%s", item.pk, block.pk)
                await self.bot.send_message(callback.message.chat.id, "این پیام در دسترس نیست.")

    async def send_installer(self, callback, item_id):
        item = await self._item(item_id)
        if not item or item.platform in {"iphone", "macos"}:
            await callback.answer(
                "برای این نسخه از لینک نصب استفاده کنید.", show_alert=True
            )
            return
        item.download_url = self._environment_link(item)
        environment_file_id = self._environment_file_id(item) if not item.telegram_file_id else ""
        await callback.answer("📥 در حال آماده‌سازی فایل…")
        try:
            if environment_file_id or item.telegram_file_id:
                document = environment_file_id or item.telegram_file_id
            else:
                from apps.support.downloads import prepare_installer

                await sync_to_async(prepare_installer)(item)
                if not item.file:
                    await self.send_message_with_keyboard(
                        callback.message.chat.id,
                        "فایل نصب این نسخه هنوز آماده نشده است. از لینک دریافت استفاده کنید.",
                        self.create_keyboard(
                            [[{"text": "🔗 لینک دریافت", "url": item.download_url}]]
                        ),
                    )
                    return
                document = FSInputFile(
                    item.file.path, filename=os.path.basename(item.file.name)
                )
            sent = await self.bot.send_document(
                callback.message.chat.id, document, caption=escape(item.title[:255])
            )
            if sent.document and not environment_file_id:
                await UsefulContent.objects.filter(
                    pk=item.pk,
                    installer_url=item.installer_url,
                    file=item.file.name if item.file else "",
                ).aupdate(telegram_file_id=sent.document.file_id)
        except Exception as exc:
            from apps.support.downloads import InstallerTooLarge

            logger.warning(
                "Installer delivery for content %s failed (%s)",
                item.pk,
                type(exc).__name__,
            )
            text = "این فایل برای ارسال مستقیم آماده نیست؛ لطفاً از لینک دانلود استفاده کنید."
            if isinstance(exc, InstallerTooLarge):
                text = "نسخه کامل این برنامه را از لینک زیر دریافت کنید. برای ارسال فایل آن در ربات، با پشتیبانی تماس بگیرید."
            rows = [
                [{"text": "🔗 دریافت از لینک", "url": item.download_url}],
                [{"text": "🛟 پشتیبانی", "callback_data": "support"}],
            ]
            await self.send_message_with_keyboard(
                callback.message.chat.id, text, self.create_keyboard(rows)
            )

    @staticmethod
    def _safe_public_url(value):
        try:
            parsed = urlparse(value or "")
        except ValueError:
            return False
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


    async def show_custom_section(self, callback, section_id, page=1):
        from apps.support.models import ContentSection
        section = await ContentSection.objects.filter(pk=section_id, brand=self.brand, is_active=True).afirst()
        if not section:
            await callback.answer("بخش موجود نیست.", show_alert=True)
            return
        page = max(1, page)
        size = 15
        qs = UsefulContent.objects.filter(brand=self.brand, section=section, is_active=True).order_by("display_order", "pk")
        items = [item async for item in qs[(page-1)*size:page*size+1]]
        rows = [[{"text": item.title[:70], "callback_data": f"useful_item_{item.pk}"}] for item in items[:size]]
        if page>1:
            rows.append([{"text":"قبلی","callback_data":f"academy_section_{section.pk}:{page-1}"}])
        if len(items)>size:
            rows.append([{"text":"بعدی","callback_data":f"academy_section_{section.pk}:{page+1}"}])
        rows.append([{"text": "بازگشت", "callback_data": "useful_content"}])
        await self._render(callback, escape(section.title), rows)
