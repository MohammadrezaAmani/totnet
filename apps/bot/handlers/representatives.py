from html import escape
from apps.support.presentation import customer_reply_buttons, customer_reply_text
import logging

from asgiref.sync import sync_to_async

from apps.bot.admission import is_service_representative
from apps.bot.models import BotState
from apps.support.models import SupportMessage, SupportTicket
from apps.support.representatives import save_representative_reply, tickets_for
from .base import BaseHandler

logger = logging.getLogger(__name__)


class RepresentativeHandler(BaseHandler):
    async def allowed(self, telegram_id):
        return await is_service_representative(self.brand.pk, telegram_id)

    async def show_menu(self, message):
        if message.chat.type != 'private' or not await self.allowed(message.from_user.id):
            await message.answer('دسترسی نمایندگی پشتیبانی ندارید.')
            return
        user, _ = await self.get_or_create_user(message.from_user)
        await self.update_user_state(user, BotState.StateType.MAIN_MENU, {})
        await self.list_tickets(message.chat.id, message.from_user.id)

    async def list_tickets(self, chat_id, telegram_id, page=0):
        page = max(0, min(page, 100000))
        query = tickets_for(self.brand.pk, telegram_id).exclude(status__in=['closed', 'cancelled', 'resolved'])
        tickets = [ticket async for ticket in query.order_by('-updated_at', '-pk')[page*8:page*8+9]]
        rows = [[{'text': f'{t.ticket_number} · {t.vpn_provider.name}'[:64],
                  'callback_data': f'rep:view:{t.pk}:0'}] for t in tickets[:8]]
        nav = []
        if page:
            nav.append({'text': 'قبلی', 'callback_data': f'rep:list:{page-1}'})
        if len(tickets) > 8:
            nav.append({'text': 'بعدی', 'callback_data': f'rep:list:{page+1}'})
        if nav:
            rows.append(nav)
        rows.append([{'text': 'تازه‌سازی', 'callback_data': f'rep:list:{page}'}])
        await self.bot.send_message(chat_id, 'تیکت‌های پنل‌های شما:' if tickets else 'تیکت بازی برای پنل‌های شما وجود ندارد.',
            reply_markup=self.create_keyboard(rows))

    async def callback(self, callback, user):
        if (not callback.message or callback.message.chat.type != 'private' or
                user.brand_id != self.brand.pk or callback.from_user.id != user.telegram_id or
                not await self.allowed(user.telegram_id)):
            await callback.answer('دسترسی ندارید.', show_alert=True)
            return
        parts = (callback.data or '').split(':')
        try:
            action = parts[1]
            ticket_id = int(parts[2])
            page = max(0, min(int(parts[3]), 100000)) if len(parts) == 4 else 0
        except (ValueError, IndexError):
            await callback.answer('درخواست نامعتبر است.', show_alert=True)
            return
        await self.update_user_state(user, BotState.StateType.MAIN_MENU, {})
        if action == 'list':
            await self.list_tickets(callback.message.chat.id, user.telegram_id, ticket_id)
            await callback.answer()
            return
        ticket = await tickets_for(self.brand.pk, user.telegram_id).filter(pk=ticket_id).afirst()
        if not ticket:
            await callback.answer('به این تیکت دسترسی ندارید.', show_alert=True)
            return
        if action == 'reply':
            if ticket.status in {'closed', 'resolved', 'cancelled'}:
                await callback.answer('این تیکت بسته شده است.', show_alert=True)
                return
            await self.update_user_state(user, BotState.StateType.SUPPORT_TICKET,
                {'step':'representative_reply', 'ticket_id':ticket.pk})
            await self.bot.send_message(callback.message.chat.id,
                f'پاسخ تیکت {ticket.ticket_number} را بنویسید (۲ تا ۳۵۰۰ کاراکتر):',
                reply_markup=self.create_keyboard([[{'text':'انصراف', 'callback_data':f'rep:view:{ticket.pk}:0'}]]))
        elif action == 'view':
            messages = [m async for m in SupportMessage.objects.filter(ticket=ticket, is_public=True)
                .order_by('-created_at', '-pk')[page*4:page*4+5]]
            text = (f'🎫 {ticket.ticket_number}\n'
                    f'پنل: {ticket.vpn_provider.name}\n'
                    f'موضوع: {ticket.subject}\nوضعیت: {ticket.get_status_display()}')
            from apps.support.ticket_policy import INTERNETS, SERVICES, CLIENT_APPS
            context = []
            if ticket.client_app in CLIENT_APPS:
                context.append("برنامه: " + CLIENT_APPS[ticket.client_app])
            if ticket.device_description:
                context.append('دستگاه‌ها: ' + ticket.device_description)
            if ticket.internet_types:
                context.append('اینترنت‌ها: ' + '، '.join(INTERNETS.get(k, k) for k in ticket.internet_types))
            if ticket.service_type in SERVICES:
                context.append('سرویس: ' + SERVICES[ticket.service_type])
            if context:
                text += '\n' + '\n'.join(context)
            await self.send_plain(callback.message.chat.id, text+'\n\nتوضیحات:\n'+ticket.description)
            for m in reversed(messages[:4]):
                role = 'کاربر' if m.message_type == 'customer' else 'پشتیبانی'
                await self.send_plain(callback.message.chat.id, role+':\n'+m.content)
            rows = []
            if ticket.status not in {'closed', 'cancelled', 'resolved'}:
                rows.append([{'text':'پاسخ به تیکت', 'callback_data':f'rep:reply:{ticket.pk}'}])
            nav = []
            if page:
                nav.append({'text':'پیام‌های جدیدتر', 'callback_data':f'rep:view:{ticket.pk}:{page-1}'})
            if len(messages) > 4:
                nav.append({'text':'پیام‌های قبلی', 'callback_data':f'rep:view:{ticket.pk}:{page+1}'})
            if nav:
                rows.append(nav)
            rows.append([{'text':'فهرست تیکت‌ها', 'callback_data':'rep:list:0'}])
            await self.bot.send_message(callback.message.chat.id, 'گزینه‌های تیکت:',
                reply_markup=self.create_keyboard(rows))
        else:
            await callback.answer('درخواست نامعتبر است.', show_alert=True)
            return
        await callback.answer()

    async def send_plain(self, chat_id, text):
        for start in range(0, len(text), 3000):
            await self.bot.send_message(chat_id, text[start:start+3000], parse_mode=None)

    async def handle_reply(self, message, user, state):
        if message.chat.type != 'private':
            return
        try:
            ticket, reply, created = await sync_to_async(save_representative_reply)(
                brand_id=self.brand.pk, user_id=user.pk, telegram_id=user.telegram_id,
                ticket_id=(state.state_data or {}).get('ticket_id'), content=message.text,
                message_id=message.message_id)
        except (ValueError, SupportTicket.DoesNotExist) as exc:
            await message.answer(str(exc))
            return
        await self.update_user_state(user, BotState.StateType.MAIN_MENU, {})
        delivered = bool(ticket.customer.telegram_id)
        if created and ticket.customer.telegram_id:
            try:
                await self.bot.send_message(ticket.customer.telegram_id,
                    customer_reply_text(ticket, reply.content),
                    parse_mode='HTML', reply_markup=self.create_keyboard(customer_reply_buttons(ticket.pk)))
            except Exception as exc:
                delivered = False
                logger.warning('Ticket %s reply %s saved; customer delivery failed (%s)', ticket.pk, reply.pk, type(exc).__name__)
        await message.answer('این پاسخ قبلاً ثبت شده است.' if not created else
            'پاسخ در تیکت ثبت و برای کاربر ارسال شد.' if delivered else
            'پاسخ در تیکت ثبت شد؛ ارسال اعلان به کاربر ناموفق بود. پاسخ در تیکت او قابل مشاهده است.')

    async def notify_ticket(self, ticket_id, content=None):
        ticket = await SupportTicket.objects.select_related('vpn_provider', 'category', 'customer').filter(
            pk=ticket_id, brand=self.brand).afirst()
        if not ticket or not ticket.vpn_provider_id or ticket.category.kind == 'legacy_referrals':
            return
        representative = ticket.vpn_provider.support_telegram_id
        if (not representative or ticket.vpn_provider.brand_id != self.brand.pk or
                not await self.allowed(representative)):
            return
        text = (f'🎫 <b>{escape(ticket.ticket_number)}</b>\nپنل: {escape(ticket.vpn_provider.name)}\n'
                f'موضوع: {escape(ticket.subject)}\n'
                f'کاربر: {escape(ticket.customer.full_name or ticket.customer.username)} '
                f'(<code>{ticket.customer.telegram_id}</code>)\n\n{escape((content or ticket.description)[:1800])}')
        from apps.support.ticket_policy import INTERNETS, SERVICES, CLIENT_APPS
        context = []
        if ticket.client_app in CLIENT_APPS:
            context.append("برنامه: " + CLIENT_APPS[ticket.client_app])
        if ticket.device_description:
            context.append('دستگاه‌ها: ' + ticket.device_description)
        if ticket.internet_types:
            context.append('اینترنت‌ها: ' + '، '.join(INTERNETS.get(k, k) for k in ticket.internet_types))
        if ticket.service_type in SERVICES:
            context.append('سرویس: ' + SERVICES[ticket.service_type])
        if context:
            text += '\n\n' + escape('\n'.join(context))
        try:
            await self.bot.send_message(representative, text, parse_mode='HTML',
                reply_markup=self.create_keyboard([
                    [{'text':'مشاهده تیکت', 'callback_data':f'rep:view:{ticket.pk}:0'},
                     {'text':'پاسخ', 'callback_data':f'rep:reply:{ticket.pk}'}]]))
            return representative
        except Exception as exc:
            logger.warning('Ticket %s saved; representative delivery failed (%s)', ticket.pk, type(exc).__name__)
