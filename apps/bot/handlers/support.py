"""
Support Handler for Multi-Tenant VPN Bot
Handles support tickets, FAQ, ratings, and customer service operations.
"""

import logging
import math
import re
import uuid
from html import escape

from aiogram import types
from aiogram.types import InlineKeyboardMarkup
from asgiref.sync import sync_to_async
from django.db import transaction as db_transaction
from django.db.models import F
from django.utils import timezone

from apps.accounts.models import User
from apps.bot.models import BotState
from apps.support.models import (
    SupportCategory,
    SupportKnowledgeBase,
    SupportMessage,
    SupportTicket,
)

from utils.jalali import jalali_date
from .base import BaseHandler

logger = logging.getLogger(__name__)


class SupportHandler(BaseHandler):
    """Handle support tickets, knowledge base, and customer service"""

    TICKETS_PER_PAGE = 5
    FAQ_PER_PAGE = 5

    # ──────────────────────────────────────────────────────────────
    # 1. Main Menu & Categories
    # ──────────────────────────────────────────────────────────────

    async def show_support_menu(self, callback: types.CallbackQuery):
        """Show main support menu with statistics"""
        user, _ = await self.get_or_create_user(callback.from_user)

        await self.update_user_state(user,BotState.StateType.MAIN_MENU)

        open_tickets_count = await SupportTicket.objects.filter(
            customer=user,
            brand=self.brand,
            status__in=["open", "in_progress", "pending_customer"]
        ).acount()
        
        resolved_tickets_count = await SupportTicket.objects.filter(
            customer=user,
            brand=self.brand,
            status__in=["resolved", "closed"]
        ).acount()

        text = f"""
🛟 <b>مرکز پشتیبانی {self.brand.name}</b>

محتواهای کاربردی(احتمال زیاد راه حل مشکل شما قبلاً در این بخش گفته شده)
در غیر این صورت تیکت ثبت کنید تا در اولین فرصت رسیدگی شود.

📊 <b>وضعیت تیکت‌های شما:</b>
• تیکت‌های باز: <b>{open_tickets_count}</b>
• تیکت‌های بسته/حل شده: <b>{resolved_tickets_count}</b>
        """

        keyboard = self.create_keyboard([
            [
                {"text": "🎫 ایجاد تیکت جدید", "callback_data": "create_ticket"},
                {"text": "📋 تیکت‌های من", "callback_data": "my_tickets"},
            ],
            [{"text": "📚 محتواهای کاربردی(احتمال زیاد راه حل مشکل شما قبلاً در این بخش گفته شده)", "callback_data": "useful_content"}],
            [
                {"text": "📞 اطلاعات تماس", "callback_data": "contact_info"},
                {"text": "🔙 بازگشت", "callback_data": "main_menu"},
            ]
        ])

        await self.render_navigation(callback.message.chat.id,user,text,keyboard,source_message_id=callback.message.message_id)
        await callback.answer()

    DEVICE_LABELS = {
        "android_samsung":"اندروید سامسونگ","android_other":"اندروید سایر",
        "iphone":"آیفون","windows":"ویندوز","macos":"مکینتاش","linux":"لینوکس",
    }

    async def show_create_ticket(self,callback):
        from apps.support.ticket_policy import ensure_defaults
        await sync_to_async(ensure_defaults)(self.brand)
        user,_=await self.get_or_create_user(callback.from_user)
        await self.update_user_state(user,BotState.StateType.SUPPORT_TICKET)
        await self.update_user_state(user,BotState.StateType.SUPPORT_TICKET,{
            "step":"category","ticket_id":str(uuid.uuid4()),"device_type":"","device_types":[],"internet_types":[],"service_type":""})
        await self.render_ticket_form(callback,user)
        await callback.answer()

    def _ticket_device_buttons(self, selected):
        selected = [selected] if isinstance(selected, str) else selected
        rows = [[{"text": "از چه دستگاه‌هایی استفاده می‌کنید؟", "callback_data": "ticket_noop", "style": "primary"}]]
        choices = [{"text": ("✓ " if key in selected else "") + label,
                    "callback_data": f"ticket_device_{key}"} for key, label in self.DEVICE_LABELS.items()]
        rows.extend(choices[i:i + 2] for i in range(0, len(choices), 2))
        return rows

    def _ticket_option_buttons(self, data):
        from apps.support.ticket_policy import TICKET_INTERNET_CHOICES, SERVICES, CLIENT_APPS
        rows = self._ticket_device_buttons(data.get('device_types') or [data.get('device_type', '')])
        rows.append([{"text": "از چه اینترنت‌هایی استفاده می‌کنید؟", "callback_data": "ticket_noop", "style": "primary"}])
        choices = [{"text": ("✓ " if key in data.get('internet_types', []) else "") + label,
                    "callback_data": f"ticket_net_{key}"} for key, label in TICKET_INTERNET_CHOICES.items()]
        rows.extend(choices[i:i + 2] for i in range(0, len(choices), 2))
        rows.append([{"text": "نوع سرویس شما چیست؟", "callback_data": "ticket_noop", "style": "primary"}])
        rows.extend([[{"text": ("✓ " if key == data.get('service_type') else "") + label,
                      "callback_data": f"ticket_service_{key}"} for key, label in SERVICES.items()]])
        rows.append([{"text": "بدون انتخاب سرویس", "callback_data": "ticket_service_none"}])
        rows.append([{"text": "از کدوم برنامه استفاده می‌کنی؟", "callback_data": "ticket_noop", "style": "primary"}])
        apps = [{"text": ("✓ " if key == data.get('client_app') else "") + label,
                 "callback_data": f"ticket_app_{key}"} for key, label in CLIENT_APPS.items()]
        rows.extend(apps[i:i+2] for i in range(0,len(apps),2))
        return rows

    async def render_ticket_form(self, source, user):
        from apps.support.ticket_policy import INTERNETS, SERVICES, CLIENT_APPS
        state = await self.get_user_state(user)
        data = state.state_data
        step = data.get('step')
        text = "🎫 <b>ثبت تیکت</b>"
        rows = []
        if step == 'category':
            from apps.support.ticket_policy import DEFAULT_CATEGORIES
            text += "\n\nموضوع تیکت را انتخاب کنید."
            rows.append([{"text": "موضوع تیکت شما چیست؟", "callback_data": "ticket_noop", "style": "primary"}])
            async for cat in SupportCategory.objects.filter(brand=self.brand, is_active=True,
                    name__in=DEFAULT_CATEGORIES, kind='general').order_by('display_order', 'pk'):
                rows.append([{"text": cat.name, "callback_data": f"ticket_cat_{cat.pk}"}])
        elif step == 'subject':
            text += "\n\nعنوان تیکت خود را بنویسید (۲ تا ۱۰۰ کاراکتر)."
            rows.append([{"text": "بازگشت به موضوع‌ها", "callback_data": "ticket_topics"}])
        elif step == 'options':
            text += "\n\nموضوع: <b>" + escape(data.get('subject', '')) + "</b>"
            text += "\n\nاگر تیکت شما به این سوالات مرتبط هست، ابتدا گزینه‌های مربوط را انتخاب کنید."
            text += "\nانتخاب دستگاه، اینترنت و سرویس اختیاری است؛ می‌توانید چند دستگاه و چند اینترنت انتخاب کنید."
            rows += self._ticket_option_buttons(data)
            rows.append([{"text": "ادامه ← نوشتن متن تیکت", "callback_data": "ticket_continue", "style": "success"}])
            rows.append([{"text": "تغییر موضوع", "callback_data": "ticket_topics"}])
        elif step == 'description':
            text += "\n\nموضوع: <b>" + escape(data.get('subject', '')) + "</b>"
            devices = data.get('device_types') or ([data['device_type']] if data.get('device_type') else [])
            if devices:
                text += "\nدستگاه‌ها: " + "، ".join(self.DEVICE_LABELS[k] for k in devices if k in self.DEVICE_LABELS)
            if data.get('internet_types'):
                text += "\nاینترنت‌ها: " + "، ".join(INTERNETS[k] for k in data['internet_types'] if k in INTERNETS)
            if data.get('client_app') in CLIENT_APPS:
                text += '\nبرنامه: ' + CLIENT_APPS[data['client_app']]
            if data.get('service_type') in SERVICES:
                text += "\nسرویس: " + SERVICES[data['service_type']]
            text += "\n\n📝 اکنون متن اصلی مشکل یا درخواست خود را بنویسید (حداقل ۲۰ کاراکتر)."
            if "wifi" in data.get("internet_types", []):
                text += "\nنام اپراتور وای فای را نیز در متن تیکت بنویسید."
            if not data.get('legacy_referral'):
                rows.append([{"text": "بازگشت به سوال‌ها", "callback_data": "ticket_options"}])
        rows.append([{"text": "انصراف و بازگشت", "callback_data": "support"}])
        message = getattr(source, 'message', source)
        await self.render_navigation(message.chat.id, user, text, self.create_keyboard(rows),
                                     source_message_id=message.message_id)

    async def ticket_navigation(self, callback, destination):
        user, _ = await self.get_or_create_user(callback.from_user)
        state = await self.get_user_state(user)
        if (state.current_state != BotState.StateType.SUPPORT_TICKET or state.state_data.get('legacy_referral')
                or state.state_data.get('step') not in {'category', 'subject', 'options', 'description'}):
            await callback.answer('این فرم قدیمی است.', show_alert=True)
            return
        if destination == 'subject':
            await callback.answer('موضوع تیکت را از چهار گزینه انتخاب کنید.', show_alert=True)
            return
        if destination == 'category':
            state.state_data.update(step='category', subject='')
        elif destination == 'options' and state.state_data.get('step') == 'description':
            state.state_data['step'] = 'options'
        else:
            await callback.answer('انتخاب نامعتبر است.', show_alert=True)
            return
        await state.asave(update_fields=['state_data', 'updated_at'])
        await self.render_ticket_form(callback, user)
        await callback.answer()

    async def select_ticket_option(self,callback,field,value):
        from apps.support.ticket_policy import INTERNETS,SERVICES,CLIENT_APPS
        user,_=await self.get_or_create_user(callback.from_user)
        state=await self.get_user_state(user)
        if state.current_state!=BotState.StateType.SUPPORT_TICKET or state.state_data.get('step') != 'options':
            await callback.answer('این فرم قدیمی است؛ تیکت جدید باز کنید.',show_alert=True);return
        allowed={'device_type':self.DEVICE_LABELS,'internet_types':INTERNETS,'service_type':SERVICES,'client_app':CLIENT_APPS}
        if field not in allowed or (value!='none' and value not in allowed[field]):
            await callback.answer('انتخاب نامعتبر است.');return
        data=state.state_data
        if field == 'device_type':
            selected = list(data.get('device_types') or ([data['device_type']] if data.get('device_type') else []))
            data['device_types'] = [] if value == 'none' else [k for k in selected if k != value] if value in selected else selected + [value]
            data['device_type'] = data['device_types'][0] if data['device_types'] else ''
        elif field=='internet_types':
            selected=list(data.get(field,[]));data[field]=[] if value=='none' else [k for k in selected if k!=value] if value in selected else selected+[value]
        else:data[field]='' if value=='none' or data.get(field)==value else value
        await state.asave(update_fields=['state_data','updated_at'])
        await self.render_ticket_form(callback,user);await callback.answer()

    async def select_ticket_provider(self, callback, value):
        from apps.vpn_providers.models import VPNProvider
        user, _ = await self.get_or_create_user(callback.from_user)
        state = await self.get_user_state(user)
        if (state.current_state != BotState.StateType.SUPPORT_TICKET or
                state.state_data.get('step') != 'options' or
                state.state_data.get('legacy_referral')):
            await callback.answer('این فرم قدیمی است.', show_alert=True)
            return
        if value == 'none':
            provider_id = 0
        elif value.isdecimal() and await VPNProvider.objects.filter(
                pk=int(value), brand=self.brand).exclude(status='inactive').aexists():
            provider_id = int(value)
        else:
            await callback.answer('پنل نامعتبر است.', show_alert=True)
            return
        state.state_data['provider_id'] = provider_id
        await state.asave(update_fields=['state_data', 'updated_at'])
        await self.render_ticket_form(callback, user)
        await callback.answer()

    async def select_ticket_device(self,callback,device):
        await self.select_ticket_option(callback,'device_type',device)

    async def handle_ticket_category(self,callback,category_id):
        user,_=await self.get_or_create_user(callback.from_user)
        state=await self.get_user_state(user)
        from apps.support.ticket_policy import DEFAULT_CATEGORIES
        category=await SupportCategory.objects.filter(pk=category_id,brand=self.brand,is_active=True,name__in=DEFAULT_CATEGORIES,kind='general').afirst()
        if not category or state.current_state!=BotState.StateType.SUPPORT_TICKET or state.state_data.get('step')!='category':
            await callback.answer('دسته نامعتبر یا فرم قدیمی است.',show_alert=True);return
        if category.kind=='legacy_referrals':
            await self.start_legacy_referral_ticket(callback);return
        await self.update_user_state(user,BotState.StateType.SUPPORT_TICKET,{'step':'options','category_id':category.pk,'subject':category.name})
        await self.render_ticket_form(callback,user);await callback.answer()

    async def continue_ticket(self,callback):
        user,_=await self.get_or_create_user(callback.from_user)
        state=await self.get_user_state(user)
        if state.current_state!=BotState.StateType.SUPPORT_TICKET or state.state_data.get('step')!='options':
            await callback.answer('این فرم قدیمی است.',show_alert=True);return
        await self.update_user_state(user,BotState.StateType.SUPPORT_TICKET,{'step':'description'})
        await self.render_ticket_form(callback,user);await callback.answer()

    async def show_legacy_referrals(self,callback):
        user,_=await self.get_or_create_user(callback.from_user)
        from apps.brands.models import BrandConfiguration
        if not await BrandConfiguration.objects.filter(brand=self.brand,allow_manual_referrer=True).aexists():
            await callback.answer('ثبت معرفی‌های گذشته فعلاً فعال نیست.',show_alert=True);return
        await self.update_user_state(user,BotState.StateType.MAIN_MENU)
        text=("👥 <b>ثبت معرفی‌های گذشته</b>\n\n"
            "قبلاً کسی را معرفی کرده‌اید؟ برای بررسی، این دو مورد را بفرستید:\n\n"
            "۱. نام و نام خانوادگی\n۲. آیدی تلگرام\n\n"
            "معرفی افراد دارای اشتراک فعال بررسی می‌شود.\n"
            "هر فرد یا اشتراک را در یک تیکت جداگانه ثبت کنید.\n\n"
            "آیدی را ندارید؟ از پشتیبانی کمک بگیرید.")
        await self.render_navigation(callback.message.chat.id,user,text,self.create_keyboard([
            [{'text':'ثبت کاربر','callback_data':'legacy_referral_ticket'}],
            [{'text':'بازگشت','callback_data':'main_menu'}]]),source_message_id=callback.message.message_id)
        await callback.answer()

    async def start_legacy_referral_ticket(self,callback):
        from apps.brands.models import BrandConfiguration
        if not await BrandConfiguration.objects.filter(brand=self.brand,allow_manual_referrer=True).aexists():
            await callback.answer('ثبت معرفی‌های گذشته فعلاً فعال نیست.',show_alert=True);return
        from apps.support.ticket_policy import ensure_defaults
        await sync_to_async(ensure_defaults)(self.brand)
        user,_=await self.get_or_create_user(callback.from_user)
        category=await SupportCategory.objects.filter(brand=self.brand,kind='legacy_referrals',is_active=True).afirst()
        if not category:
            await callback.answer('این دسته تیکت فعلاً فعال نیست.',show_alert=True);return
        await self.update_user_state(user,BotState.StateType.SUPPORT_TICKET)
        await self.update_user_state(user,BotState.StateType.SUPPORT_TICKET,{'step':'description','ticket_id':str(uuid.uuid4()),
            'category_id':category.pk,'subject':category.name,'legacy_referral':True,'device_type':'','internet_types':[],'service_type':''})
        await self.render_navigation(callback.message.chat.id,user,'👥 <b>ثبت معرفی گذشته</b>\nنام فرد و آیدی تلگرامش را در دو خط بفرستید.\nبرای هر فرد یک تیکت جدا ثبت کنید.\nهر اشتراک خودتان را در یک تیکت جداگانه ثبت کنید.',
            self.get_back_keyboard('legacy_referrals'),source_message_id=callback.message.message_id)
        await callback.answer()

    async def handle_ticket_subject(self, message: types.Message, user: User, state: BotState):
        await self.update_user_state(user, BotState.StateType.SUPPORT_TICKET, {'step':'category','subject':''})
        await self.render_ticket_form(message, user)

    async def handle_ticket_description(self, message: types.Message, user: User, state: BotState):
        """Handle ticket description entry and create ticket"""
        description = message.text.strip()

        legacy=bool((state.state_data or {}).get('legacy_referral'))
        if legacy and (len([line for line in description.splitlines() if line.strip()])!=2 or len(description)>1500):
            await message.reply('لطفاً فقط نام و آیدی را در دو خط جدا بفرستید.');return
        if not legacy and len(description) < 20:
            await message.reply("❌ توضیحات باید حداقل ۲۰ کاراکتر باشد. لطفاً کامل‌تر بنویسید:")
            return

        state_data = state.state_data or {}
        category_id = state_data.get("category_id")
        subject = state_data.get("subject")

        try:
            category = await SupportCategory.objects.aget(id=category_id, brand=self.brand)
            
            # Create ticket atomically
            ticket = await self._create_ticket(user, category, subject, description,
                device_type=state_data.get("device_type", ""), device_types=state_data.get("device_types", []), ticket_id=state_data.get("ticket_id"),
                internet_types=state_data.get('internet_types',[]),service_type=state_data.get('service_type',''),
                provider_id=state_data.get('provider_id'), client_app=state_data.get('client_app', ''))
            
        except Exception as exc:
            logger.error("Ticket creation failed (%s)", type(exc).__name__)
            await message.reply("❌ خطایی در ایجاد تیکت رخ داد. لطفاً دوباره تلاش کنید.")
            return
        await self.update_user_state(user, BotState.StateType.MAIN_MENU)
        text = (
            "✅ <b>تیکت شما با موفقیت ثبت شد!</b>\n\n"
            f"🎫 شماره تیکت: <code>{ticket.ticket_number}</code>\n"
            f"📌 موضوع: {escape(ticket.subject)}\n\n"
            "تیکت در «تیکت‌های من» قابل مشاهده و پیگیری است."
        )
        keyboard = self.create_keyboard([
            [{"text": "👁 مشاهده تیکت", "callback_data": f"ticket_details_{ticket.pk}"}],
            [{"text": "📋 تیکت‌های من", "callback_data": "my_tickets"}],
            [{"text": "🏠 منوی اصلی", "callback_data": "main_menu"}],
        ])
        try:
            await self.render_navigation(message.chat.id,user,text,keyboard)
        except Exception as exc:
            logger.warning("Ticket %s saved but confirmation delivery failed (%s)", ticket.pk, type(exc).__name__)
        try:
            await self._notify_admins_new_ticket(user, ticket)
        except Exception as exc:
            logger.warning("Ticket %s saved but admin delivery failed (%s)", ticket.pk, type(exc).__name__)

    @sync_to_async
    def _create_ticket(self, user, category, subject, description, *, device_type="", device_types=None, ticket_id=None,internet_types=None,service_type="",provider_id=None,client_app=""):
        from apps.support.ticket_policy import INTERNETS,SERVICES,CLIENT_APPS
        with db_transaction.atomic():
            if category.brand_id!=self.brand.pk or user.brand_id!=self.brand.pk:raise ValueError('Invalid ticket brand')
            from apps.vpn_providers.models import VPNProvider
            from apps.subscriptions.models import Subscription
            provider = None
            related_subscription = None
            if category.kind != 'legacy_referrals':
                available = VPNProvider.objects.filter(brand=self.brand).exclude(status='inactive')
                if provider_id:
                    provider = available.get(pk=provider_id)
                elif provider_id is None:
                    owned_query = Subscription.objects.filter(owner=user, brand=self.brand, vpn_provider__brand=self.brand)
                    if service_type:
                        owned_query = owned_query.filter(plan__service_category=service_type)
                    owned = list(owned_query.exclude(vpn_provider__status='inactive')
                        .order_by().values_list('vpn_provider_id', flat=True).distinct()[:2])
                    if len(owned) == 1:
                        provider = available.filter(pk=owned[0]).first()
                    elif not owned:
                        panels = list(available[:2])
                        if len(panels) == 1:
                            provider = panels[0]
                if provider:
                    subscriptions = list(Subscription.objects.filter(owner=user, brand=self.brand,
                        vpn_provider=provider)[:2])
                    if len(subscriptions) == 1:
                        related_subscription = subscriptions[0]
            ticket, _ = SupportTicket.objects.get_or_create(
                ticket_id=uuid.UUID(ticket_id) if ticket_id else uuid.uuid4(),
                defaults={
                    "brand": self.brand, "customer": user, "category": category,
                    "subject": subject, "description": description,
                    "vpn_provider": provider, "related_subscription": related_subscription,
                    "device_type": device_type if device_type in self.DEVICE_LABELS else "",
                    "device_types": list(dict.fromkeys(k for k in (device_types or ([device_type] if device_type else [])) if k in self.DEVICE_LABELS)),
                    "internet_types":list(dict.fromkeys(k for k in (internet_types or []) if k in INTERNETS)),
                    "service_type":service_type if service_type in SERVICES else "",
                    "client_app":client_app if client_app in CLIENT_APPS else "",
                    "status": SupportTicket.TicketStatus.OPEN,
                    "priority": category.default_priority, "source": SupportTicket.TicketSource.TELEGRAM,
                },
            )
            if ticket.customer_id!=user.pk or ticket.brand_id!=self.brand.pk:raise ValueError('Invalid ticket identity')
            return ticket

    # ──────────────────────────────────────────────────────────────
    # 3. Ticket Listing & Details
    # ──────────────────────────────────────────────────────────────

    async def show_my_tickets(self, callback: types.CallbackQuery, page: int = 1):
        """Show user's support tickets with pagination"""
        user, _ = await self.get_or_create_user(callback.from_user)

        await self.update_user_state(user, BotState.StateType.MAIN_MENU)
        total_count = await SupportTicket.objects.filter(
            customer=user, brand=self.brand
        ).acount()
        total_pages = max(1, math.ceil(total_count / self.TICKETS_PER_PAGE))
        page = max(1, min(page, total_pages))

        offset = (page - 1) * self.TICKETS_PER_PAGE
        tickets = []
        async for t in SupportTicket.objects.filter(
            customer=user, brand=self.brand
        ).order_by("-created_at")[offset:offset + self.TICKETS_PER_PAGE]:
            tickets.append(t)

        text = f"""
📋 <b>تیکت‌های من</b>

📊 تعداد کل: {total_count}
        """

        if not tickets:
            text += "\n\nشما هیچ تیکتی ندارید. برای ایجاد تیکت جدید از دکمه زیر استفاده کنید."
            keyboard = self.create_keyboard([
                [{"text": "🎫 ایجاد تیکت جدید", "callback_data": "create_ticket"}],
                [{"text": "🔙 بازگشت", "callback_data": "support"}]
            ])
        else:
            text += "\n\n<i>برای مشاهده جزئیات روی تیکت مورد نظر کلیک کنید:</i>\n"
            buttons = []
            for t in tickets:
                status_emoji = self._get_status_emoji(t.status)
                buttons.append([{
                    "text": f"{status_emoji} {t.ticket_number} | {t.subject[:30]}",
                    "callback_data": f"ticket_details_{t.id}"
                }])

            # Pagination buttons
            nav_row = []
            if page > 1:
                nav_row.append({"text": "⬅️ قبلی", "callback_data": f"tickets_page_{page-1}"})
            nav_row.append({"text": f"📄 {page}/{total_pages}", "callback_data": "ticket_noop"})
            if page < total_pages:
                nav_row.append({"text": "بعدی ➡️", "callback_data": f"tickets_page_{page+1}"})
            if len(nav_row) > 1:
                buttons.append(nav_row)

            buttons.append([{"text": "🎫 ایجاد تیکت جدید", "callback_data": "create_ticket"}])
            buttons.append([{"text": "🔙 بازگشت", "callback_data": "support"}])
            keyboard = self.create_keyboard(buttons)

        await self._safe_edit_or_send(callback, text, keyboard)
        await callback.answer()

    async def show_ticket_details(self, callback: types.CallbackQuery, ticket_id: int):
        """Show detailed view of a specific ticket"""
        user, _ = await self.get_or_create_user(callback.from_user)

        try:
            ticket = await SupportTicket.objects.select_related("category").aget(
                id=ticket_id, customer=user, brand=self.brand
            )
        except SupportTicket.DoesNotExist:
            await callback.answer("❌ تیکت یافت نشد.", show_alert=True)
            return

        # Fetch recent messages
        messages = []
        async for msg in SupportMessage.objects.filter(
            ticket=ticket, is_public=True
        ).order_by("-created_at")[:5]:
            messages.append(msg)

        status_emoji = self._get_status_emoji(ticket.status)
        priority_emoji = self._get_priority_emoji(ticket.priority)

        sla_text = ""
        if ticket.status in ["open", "in_progress", "pending_customer"]:
            sla_text = "\n🔴 <b>SLA اوردرو شده!</b>" if ticket.is_overdue else "\n🟢 <b>SLA در زمان مجاز</b>"

        text = f"""
🎫 <b>جزئیات تیکت</b>

🆔 <b>شماره تیکت:</b> <code>{ticket.ticket_number}</code>
📌 <b>موضوع:</b> {escape(ticket.subject)}
{status_emoji} <b>وضعیت:</b> {ticket.get_status_display()}
{priority_emoji} <b>اولویت:</b> {ticket.get_priority_display()}
🏷 <b>دسته‌بندی:</b> {escape(ticket.category.name)}
📅 <b>ایجاد شده:</b> {jalali_date(ticket.created_at, time=True)}
{sla_text}

━━━━━━━━━━━━━━━━━━━━

📝 <b>توضیحات اولیه:</b>
{self._preview(ticket.description)}
        """

        from apps.support.ticket_policy import INTERNETS,SERVICES,CLIENT_APPS
        if ticket.internet_types:text += "\n🌐 اینترنت: " + "، ".join(INTERNETS.get(k,k) for k in ticket.internet_types)
        if ticket.client_app in CLIENT_APPS:text += '\n📲 برنامه: ' + CLIENT_APPS[ticket.client_app]
        if ticket.service_type:text += "\n🩺 سرویس: " + SERVICES.get(ticket.service_type,ticket.service_type)
        if ticket.device_description:
            text += f"\n📱 دستگاه‌ها: {ticket.device_description}"

        if messages:
            text += "\n\n━━━━━━━━━━━━━━━━━━━━\n"
            text += "💬 <b>آخرین پیام‌ها:</b>\n"
            for msg in reversed(messages):  # Show in chronological order
                sender_role = "👤 شما" if msg.message_type == SupportMessage.MessageType.CUSTOMER else "🛠 پشتیبانی"
                date_str = jalali_date(msg.created_at, time=True)
                text += f"\n<b>{sender_role}</b> ({date_str}):\n{self._preview(msg.content, 300)}\n"

        buttons = []
        if ticket.status in ["open", "in_progress", "pending_customer"]:
            buttons.append([{"text": "💬 پاسخ به تیکت", "callback_data": f"ticket_reply_{ticket.id}"}])
            buttons.append([{"text": "❌ بستن تیکت", "callback_data": f"ticket_close_{ticket.id}"}])
        elif ticket.status in ["resolved", "closed"] and not ticket.customer_rating:
            buttons.append([{"text": "⭐ امتیازدهی به پشتیبانی", "callback_data": f"ticket_rate_{ticket.id}"}])

        buttons.append([{"text": "متن کامل گفتگو", "callback_data": f"ticket_history_{ticket.pk}:0"}])
        buttons.append([{"text": "🔙 بازگشت به لیست", "callback_data": "my_tickets"}])

        await self._safe_edit_or_send(callback, text, self.create_keyboard(buttons))
        await callback.answer()

    # ──────────────────────────────────────────────────────────────
    # 4. Replying & Closing Tickets
    # ──────────────────────────────────────────────────────────────

    async def show_ticket_history(self, callback, ticket_id, page=0):
        user, _ = await self.get_or_create_user(callback.from_user)
        ticket = await SupportTicket.objects.filter(pk=ticket_id, customer=user, brand=self.brand).afirst()
        if not ticket:
            await callback.answer('تیکت یافت نشد.', show_alert=True)
            return
        page = max(0, min(page, 100000))
        messages = [m async for m in SupportMessage.objects.filter(ticket=ticket, is_public=True)
            .order_by('-created_at', '-pk')[page*4:page*4+5]]
        contents = [f'تیکت {ticket.ticket_number}\nتوضیحات اولیه:\n'+ticket.description]
        for item in reversed(messages[:4]):
            contents.append(('شما' if item.message_type == 'customer' else 'پشتیبانی')+':\n'+item.content)
        for content in contents:
            for start in range(0, len(content), 3000):
                await self.bot.send_message(callback.message.chat.id, content[start:start+3000], parse_mode=None)
        navigation = []
        if page:
            navigation.append({'text':'پیام‌های جدیدتر', 'callback_data':f'ticket_history_{ticket.pk}:{page-1}'})
        if len(messages) > 4:
            navigation.append({'text':'پیام‌های قبلی', 'callback_data':f'ticket_history_{ticket.pk}:{page+1}'})
        rows = [navigation] if navigation else []
        rows.append([{'text':'بازگشت به تیکت', 'callback_data':f'ticket_details_{ticket.pk}'}])
        await self.bot.send_message(callback.message.chat.id, 'گزینه‌های گفتگو:', reply_markup=self.create_keyboard(rows))
        await callback.answer()

    async def start_ticket_reply(self, callback: types.CallbackQuery, ticket_id: int):
        """Prompt user to enter a reply for the ticket"""
        user, _ = await self.get_or_create_user(callback.from_user)

        try:
            ticket = await SupportTicket.objects.aget(
                id=ticket_id, customer=user, brand=self.brand
            )
            if ticket.status in ["closed", "cancelled", "resolved"]:
                await callback.answer("❌ این تیکت بسته شده است.", show_alert=True)
                return
        except SupportTicket.DoesNotExist:
            await callback.answer("❌ تیکت یافت نشد.", show_alert=True)
            return

        await self.update_user_state(user, BotState.StateType.SUPPORT_TICKET, {
            "step": "reply",
            "ticket_id": ticket_id
        })

        text = f"""
💬 <b>پاسخ به تیکت {ticket.ticket_number}</b>

لطفاً پیام خود را بنویسید:
        """
        keyboard = self.create_keyboard([
            [{"text": "❌ انصراف", "callback_data": f"ticket_details_{ticket_id}"}]
        ])
        await self._safe_edit_or_send(callback, text, keyboard)
        await callback.answer()

    async def handle_native_ticket_reply(self, message, user):
        """Accept only replies to this bot's ticket answer in the owner's chat."""
        replied = message.reply_to_message
        if (message.chat.type != 'private' or not replied or not replied.from_user
                or replied.from_user.id != self.bot.id or not replied.reply_markup):
            return False
        ticket_id = None
        for row in replied.reply_markup.inline_keyboard:
            for button in row:
                match = re.fullmatch(r'ticket_reply_(\d+)', button.callback_data or '')
                if match:
                    ticket_id = int(match.group(1))
                    break
        if ticket_id is None:
            return False
        ticket = await SupportTicket.objects.filter(pk=ticket_id, customer=user, brand=self.brand).afirst()
        if not ticket:
            await message.reply('این تیکت متعلق به حساب شما نیست.')
            return True
        if ticket.status in {'closed', 'cancelled', 'resolved'}:
            await message.reply('این تیکت بسته شده است؛ برای مشکل جدید تیکت ثبت کنید.')
            return True
        await self.update_user_state(user, BotState.StateType.SUPPORT_TICKET)
        await self.update_user_state(user, BotState.StateType.SUPPORT_TICKET,
                                    {'step': 'reply', 'ticket_id': ticket.pk})
        await self.handle_ticket_reply(message, user, await self.get_user_state(user))
        return True

    async def handle_ticket_reply(self, message: types.Message, user: User, state: BotState):
        """Save the reply message and notify admins"""
        state_data = state.state_data or {}
        ticket_id = state_data.get("ticket_id")

        if not ticket_id:
            await message.reply("❌ خطا در شناسایی تیکت.")
            return

        content = message.text.strip()
        if len(content) < 2:
            await message.reply("❌ پیام نمی‌تواند خالی باشد.")
            return

        try:
            ticket = await SupportTicket.objects.aget(id=ticket_id, customer=user, brand=self.brand)

            # Save message
            await self._save_ticket_message(ticket, user, content)


            await self.update_user_state(user, BotState.StateType.MAIN_MENU, {})

            text = f"""
✅ <b>پیام شما ارسال شد!</b>

🎫 تیکت <code>{ticket.ticket_number}</code>
تیم پشتیبانی در اسرع وقت پاسخ خواهد داد.
            """
            keyboard = self.create_keyboard([
                [{"text": "👁 مشاهده تیکت", "callback_data": f"ticket_details_{ticket.id}"}],
                [{"text": "🏠 منوی اصلی", "callback_data": "main_menu"}]
            ])
            await self.send_message_with_keyboard(message.chat.id, text, keyboard)

            # Notify admins
            await self._notify_admins_new_reply(user, ticket, content)

        except Exception as e:
            logger.error(f"Error replying to ticket: {e}")
            await message.reply("❌ خطا در ارسال پیام. لطفاً دوباره تلاش کنید.")

    @sync_to_async
    def _save_ticket_message(self, ticket: SupportTicket, user: User, content: str) -> SupportMessage:
        with db_transaction.atomic():
            current = SupportTicket.objects.select_for_update().get(pk=ticket.pk,
                customer_id=user.pk, brand_id=self.brand.pk)
            if current.status in {'closed', 'cancelled', 'resolved'}:
                raise ValueError('این تیکت بسته شده است.')
            if current.status == 'pending_customer':
                current.status = 'in_progress'
                current.save(update_fields=['status', 'updated_at'])
            return SupportMessage.objects.create(
                ticket=ticket,
                message_type=SupportMessage.MessageType.CUSTOMER,
                sender=user,
                content=content,
                is_public=True,
                is_read_by_customer=True
            )

    async def close_ticket(self, callback: types.CallbackQuery, ticket_id: int):
        """Allow user to manually close their ticket"""
        user, _ = await self.get_or_create_user(callback.from_user)

        try:
            ticket = await SupportTicket.objects.aget(id=ticket_id, customer=user, brand=self.brand)
            if ticket.status in ["closed", "cancelled"]:
                await callback.answer("این تیکت از قبل بسته شده است.", show_alert=True)
                return

            ticket.status = SupportTicket.TicketStatus.CLOSED
            ticket.closed_at = timezone.now()
            await ticket.asave()

            # Add system message
            await self._save_system_message(ticket, "تیکت توسط کاربر بسته شد.")

            text = """
✅ <b>تیکت با موفقیت بسته شد.</b>

از بازخورد شما متشکریم!
            """
            keyboard = self.create_keyboard([
                [{"text": "⭐ امتیازدهی به پشتیبانی", "callback_data": f"ticket_rate_{ticket.id}"}],
                [{"text": "🔙 بازگشت", "callback_data": "my_tickets"}]
            ])
            await self._safe_edit_or_send(callback, text, keyboard)
            await callback.answer()

        except Exception as e:
            logger.error(f"Error closing ticket: {e}")
            await callback.answer("❌ خطا در بستن تیکت.", show_alert=True)

    @sync_to_async
    def _save_system_message(self, ticket: SupportTicket, content: str):
        with db_transaction.atomic():
            return SupportMessage.objects.create(
                ticket=ticket,
                message_type=SupportMessage.MessageType.SYSTEM,
                sender=ticket.customer,  # System acts on behalf of customer
                content=content,
                is_public=True
            )

    # ──────────────────────────────────────────────────────────────
    # 5. Ticket Rating System
    # ──────────────────────────────────────────────────────────────

    async def show_rating_options(self, callback: types.CallbackQuery, ticket_id: int):
        """Show 1-5 star rating buttons"""
        try:
            ticket = await SupportTicket.objects.aget(id=ticket_id, brand=self.brand)
            if ticket.customer_rating:
                await callback.answer("شما قبلاً به این تیکت امتیاز داده‌اید.", show_alert=True)
                return
        except SupportTicket.DoesNotExist:
            await callback.answer("❌ تیکت یافت نشد.", show_alert=True)
            return

        text = f"""
⭐ <b>امتیازدهی به پشتیبانی</b>

تیکت: <code>{ticket.ticket_number}</code>

لطفاً کیفیت پاسخگویی پشتیبانی را امتیاز دهید:
(۱ = ضعیف، ۵ = عالی)
        """
        buttons = [
            [
                {"text": "1️⃣", "callback_data": f"ticket_rate_submit_{ticket_id}_1"},
                {"text": "2️⃣", "callback_data": f"ticket_rate_submit_{ticket_id}_2"},
                {"text": "3️⃣", "callback_data": f"ticket_rate_submit_{ticket_id}_3"},
                {"text": "4️⃣", "callback_data": f"ticket_rate_submit_{ticket_id}_4"},
                {"text": "5️⃣", "callback_data": f"ticket_rate_submit_{ticket_id}_5"},
            ],
            [{"text": "🔙 بازگشت", "callback_data": f"ticket_details_{ticket_id}"}]
        ]
        await self._safe_edit_or_send(callback, text, self.create_keyboard(buttons))
        await callback.answer()

    async def submit_rating(self, callback: types.CallbackQuery, ticket_id: int, rating: int):
        """Save the rating to the ticket"""
        try:
            ticket = await SupportTicket.objects.aget(id=ticket_id, brand=self.brand)
            if ticket.customer_rating:
                await callback.answer("شما قبلاً امتیاز داده‌اید.", show_alert=True)
                return

            ticket.customer_rating = rating
            ticket.feedback_submitted_at = timezone.now()
            await ticket.asave()

            text = f"""
✅ <b>از امتیاز شما متشکریم!</b>

امتیاز ثبت شده: {'⭐' * rating}
            """
            keyboard = self.create_keyboard([
                [{"text": "🔙 بازگشت", "callback_data": f"ticket_details_{ticket_id}"}]
            ])
            await self._safe_edit_or_send(callback, text, keyboard)
            await callback.answer()

        except Exception as e:
            logger.error(f"Error submitting rating: {e}")
            await callback.answer("❌ خطا در ثبت امتیاز.", show_alert=True)

    # ──────────────────────────────────────────────────────────────
    # 6. Knowledge Base & FAQ
    # ──────────────────────────────────────────────────────────────

    async def show_faq(self, callback: types.CallbackQuery, page: int = 1):
        """List published KB articles with pagination"""
        total_count = await SupportKnowledgeBase.objects.filter(
            brand=self.brand, status="published"
        ).acount()
        total_pages = max(1, math.ceil(total_count / self.FAQ_PER_PAGE))
        page = max(1, min(page, total_pages))

        offset = (page - 1) * self.FAQ_PER_PAGE
        articles = []
        async for a in SupportKnowledgeBase.objects.filter(
            brand=self.brand, status="published"
        ).order_by("-is_featured", "-view_count")[offset:offset + self.FAQ_PER_PAGE]:
            articles.append(a)

        text = f"""
❓ <b>سوالات متداول (FAQ)</b>

📚 مقالات آموزشی و پاسخ سوالات رایج.

<i>صفحه {page} از {total_pages}</i>
        """

        buttons = []
        for a in articles:
            icon = "⭐" if a.is_featured else "📖"
            buttons.append([{"text": f"{icon} {a.title}", "callback_data": f"faq_article_{a.id}"}])

        nav_row = []
        if page > 1:
            nav_row.append({"text": "⬅️ قبلی", "callback_data": f"faq_page_{page-1}"})
        if page < total_pages:
            nav_row.append({"text": "بعدی ➡️", "callback_data": f"faq_page_{page+1}"})
        if len(nav_row) > 0:
            buttons.append(nav_row)

        buttons.append([{"text": "🔍 جستجوی مقاله", "callback_data": "faq_search"}])
        buttons.append([{"text": "🔙 بازگشت", "callback_data": "support"}])

        await self._safe_edit_or_send(callback, text, self.create_keyboard(buttons))
        await callback.answer()

    async def show_faq_article(self, callback: types.CallbackQuery, article_id: int):
        """Show a specific KB article"""
        try:
            article = await SupportKnowledgeBase.objects.aget(
                id=article_id, brand=self.brand, status="published"
            )
        except SupportKnowledgeBase.DoesNotExist:
            await callback.answer("❌ مقاله یافت نشد.", show_alert=True)
            return

        # Increment view count safely
        await self._increment_article_views(article)

        text = f"""
📖 <b>{article.title}</b>

━━━━━━━━━━━━━━━━━━━━

{article.content}

━━━━━━━━━━━━━━━━━━━━
👁 بازدید: {article.view_count + 1}
👍 مفید: {article.helpful_votes} | 👎 نامفید: {article.not_helpful_votes}
        """

        buttons = [
            [
                {"text": "👍 مفید بود", "callback_data": f"faq_helpful_{article.id}"},
                {"text": "👎 مفید نبود", "callback_data": f"faq_not_helpful_{article.id}"}
            ],
            [{"text": "🔙 بازگشت به لیست", "callback_data": "faq"}]
        ]

        await self._safe_edit_or_send(callback, text, self.create_keyboard(buttons))
        await callback.answer()

    @sync_to_async
    def _increment_article_views(self, article: SupportKnowledgeBase):
        SupportKnowledgeBase.objects.filter(pk=article.pk).update(view_count=F("view_count") + 1)

    async def vote_faq(self, callback: types.CallbackQuery, article_id: int, is_helpful: bool):
        """Record user vote on FAQ article helpfulness"""
        try:
            article = await SupportKnowledgeBase.objects.aget(id=article_id, brand=self.brand)
            if is_helpful:
                await self._increment_article_votes(article, 'helpful')
                await callback.answer("✅ از بازخورد شما متشکریم!", show_alert=False)
            else:
                await self._increment_article_votes(article, 'not_helpful')
                await callback.answer("✅ بازخورد شما ثبت شد. برای بهبود تلاش می‌کنیم.", show_alert=False)
        except Exception as e:
            logger.error(f"Error voting FAQ: {e}")
            await callback.answer("❌ خطا در ثبت نظر.", show_alert=True)

    @sync_to_async
    def _increment_article_votes(self, article: SupportKnowledgeBase, vote_type: str):
        if vote_type == 'helpful':
            SupportKnowledgeBase.objects.filter(pk=article.pk).update(helpful_votes=F("helpful_votes") + 1)
        else:
            SupportKnowledgeBase.objects.filter(pk=article.pk).update(not_helpful_votes=F("not_helpful_votes") + 1)

    async def start_faq_search(self, callback: types.CallbackQuery):
        """Prompt user to enter search query"""
        user, _ = await self.get_or_create_user(callback.from_user)
        await self.update_user_state(user, BotState.StateType.SUPPORT_TICKET, {"step": "search_faq"})

        text = """
🔍 <b>جستجو در مقالات</b>

لطفاً کلمه یا عبارت مورد نظر خود را برای جستجو وارد کنید:
        """
        keyboard = self.get_back_keyboard("faq")
        await self._safe_edit_or_send(callback, text, keyboard)
        await callback.answer()

    async def handle_faq_search(self, message: types.Message, user: User, state: BotState):
        """Process FAQ search query"""
        query = message.text.strip()
        if len(query) < 3:
            await message.reply("❌ عبارت جستجو باید حداقل ۳ کاراکتر باشد.")
            return

        await self.update_user_state(user, BotState.StateType.MAIN_MENU, {})

        articles = []
        async for a in SupportKnowledgeBase.objects.filter(
            brand=self.brand,
            status="published",
            title__icontains=query
        ).order_by("-view_count")[:10]:
            articles.append(a)

        if not articles:
            text = f"""
🔍 <b>نتیجه جستجو برای: {query}</b>

❌ هیچ مقاله‌ای یافت نشد.
            """
            keyboard = self.create_keyboard([
                [{"text": "🔍 جستجوی مجدد", "callback_data": "faq_search"}],
                [{"text": "🔙 بازگشت", "callback_data": "faq"}]
            ])
        else:
            text = f"""
🔍 <b>نتیجه جستجو برای: {query}</b>

{len(articles)} مقاله یافت شد:
            """
            buttons = []
            for a in articles:
                buttons.append([{"text": f"📖 {a.title}", "callback_data": f"faq_article_{a.id}"}])
            buttons.append([{"text": "🔍 جستجوی مجدد", "callback_data": "faq_search"}])
            buttons.append([{"text": "🔙 بازگشت", "callback_data": "faq"}])
            keyboard = self.create_keyboard(buttons)

        await self.send_message_with_keyboard(message.chat.id, text, keyboard)

    # ──────────────────────────────────────────────────────────────
    # 7. Contact Info & Unified Handlers
    # ──────────────────────────────────────────────────────────────

    async def show_contact_info(self, callback: types.CallbackQuery):
        """Show contact information"""
        support_email = self.brand.support_email or "support@example.com"
        bot_username = self.brand.bot_username or self.brand.slug

        text = f"""
📞 <b>اطلاعات تماس</b>

📧 <b>ایمیل پشتیبانی:</b>
<code>{support_email}</code>

💬 <b>شناسه تلگرام:</b>
@{bot_username}

ℹ️ <i>برای پیگیری درخواست، لطفاً از طریق سیستم تیکت‌سازی اقدام کنید.</i>
        """
        keyboard = self.create_keyboard([
            [{"text": "🎫 ایجاد تیکت", "callback_data": "create_ticket"}],
            [{"text": "🔙 بازگشت", "callback_data": "support"}]
        ])
        await self._safe_edit_or_send(callback, text, keyboard)
        await callback.answer()

    async def handle_text_message(self, message: types.Message, user: User, state: BotState):
        """Unified text router for support states"""
        step = state.state_data.get("step") if state.state_data else None

        if step == "subject":
            await self.handle_ticket_subject(message, user, state)
        elif step == "description":
            await self.handle_ticket_description(message, user, state)
        elif step == "reply":
            await self.handle_ticket_reply(message, user, state)
        elif step == "search_faq":
            await self.handle_faq_search(message, user, state)
        else:
            await message.reply(
                "لطفاً از منوی زیر استفاده کنید:",
                reply_markup=await self.get_main_menu_keyboard(user)
            )

    # ──────────────────────────────────────────────────────────────
    # 8. Helper & Notification Methods
    # ──────────────────────────────────────────────────────────────

    @staticmethod
    def _preview(value, limit=1200):
        parts, count = [], 0
        for char in str(value or ""):
            fragment = escape(char)
            if count + len(fragment) > limit:
                return "".join(parts) + "…"
            parts.append(fragment)
            count += len(fragment)
        return "".join(parts)

    def _get_status_emoji(self, status: str) -> str:
        return {
            "open": "🔵",
            "in_progress": "🟡",
            "pending_customer": "⏳",
            "pending_internal": "⏳",
            "resolved": "✅",
            "closed": "⚫",
            "cancelled": "❌"
        }.get(status, "❓")

    def _get_priority_emoji(self, priority: str) -> str:
        return {
            "low": "🟢",
            "normal": "⚪",
            "high": "🟠",
            "urgent": "🔴"
        }.get(priority, "⚪")

    async def _safe_edit_or_send(self, source, text: str, keyboard: InlineKeyboardMarkup):
        """Try to edit the message, fall back to sending a new one."""
        try:
            if hasattr(source, "message"):
                await self.edit_message_with_keyboard(
                    source.message.chat.id,
                    source.message.message_id,
                    text,
                    keyboard
                )
            else:
                await self.send_message_with_keyboard(source, text, keyboard)
        except Exception as e:
            logger.warning(f"Safe edit/send fallback: {e}")
            chat_id = source.message.chat.id if hasattr(source, "message") else source
            await self.send_message_with_keyboard(chat_id, text, keyboard)

    async def _notify_admins_new_ticket(self, user: User, ticket: SupportTicket):
        """Notify brand admins about a new ticket"""
        from .representatives import RepresentativeHandler
        from apps.support.representatives import admin_recipients
        delivered = await RepresentativeHandler(self.bot, self.brand).notify_ticket(ticket.pk)

        admin_text = f"""
🔔 <b>تیکت پشتیبانی جدید</b>

🎫 شماره: <code>{ticket.ticket_number}</code>
👤 کاربر: {escape(user.full_name or user.username)} (<code>{user.telegram_id}</code>)
📌 موضوع: {escape(ticket.subject)}
🏷 دسته: {escape(ticket.category.name)}
{self._get_priority_emoji(ticket.priority)} اولویت: {ticket.get_priority_display()}

📝 توضیحات:
{self._preview(ticket.description)}
        """

        from apps.support.ticket_policy import INTERNETS,SERVICES,CLIENT_APPS
        context=[]
        if ticket.client_app in CLIENT_APPS:context.append("📲 برنامه: "+CLIENT_APPS[ticket.client_app])
        if ticket.device_description:context.append("📱 دستگاه‌ها: "+ticket.device_description)
        if ticket.internet_types:context.append("🌐 اینترنت: "+"، ".join(INTERNETS.get(k,k) for k in ticket.internet_types))
        if ticket.service_type:context.append("🩺 سرویس: "+SERVICES.get(ticket.service_type,ticket.service_type))
        if context:admin_text+="\n"+"\n".join(context)
        for telegram_id in await sync_to_async(admin_recipients)(self.brand.pk):
            if telegram_id != delivered:
                try:
                    await self.bot.send_message(
                        chat_id=telegram_id,
                        text=admin_text,
                        parse_mode="HTML",
                        reply_markup=self.create_keyboard([[{"text":"مشاهده و پاسخ", "callback_data":f"admin_view_ticket_{ticket.pk}"}]])
                    )
                except Exception as e:
                    logger.warning("Ticket %s: admin delivery failed (%s)", ticket.pk, type(e).__name__)

    async def _notify_admins_new_reply(self, user: User, ticket: SupportTicket, content: str):
        """Notify assigned agent or all staff about a new reply"""
        from .representatives import RepresentativeHandler
        from apps.support.representatives import admin_recipients
        delivered = await RepresentativeHandler(self.bot, self.brand).notify_ticket(ticket.pk, content)

        admin_text = f"""
💬 <b>پاسخ جدید به تیکت</b>

🎫 شماره: <code>{ticket.ticket_number}</code>
👤 کاربر: {escape(user.full_name or user.username)} (<code>{user.telegram_id}</code>)
📌 موضوع: {escape(ticket.subject)}

📝 پیام:
{self._preview(content)}
        """

        for telegram_id in await sync_to_async(admin_recipients)(self.brand.pk):
            if telegram_id == delivered:
                continue
            try:
                await self.bot.send_message(chat_id=telegram_id, text=admin_text, parse_mode="HTML",
                    reply_markup=self.create_keyboard([[{"text":"مشاهده و پاسخ", "callback_data":f"admin_view_ticket_{ticket.pk}"}]]))
            except Exception as exc:
                logger.warning("Ticket %s: admin reply delivery failed (%s)", ticket.pk, type(exc).__name__)
