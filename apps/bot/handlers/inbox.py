import logging
from pathlib import Path
from html import escape
from aiogram import types
from aiogram.types import FSInputFile
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from apps.bot.inbox_models import InboxMessage
from apps.bot.inbox import message_available
from utils.jalali import jalali_date
from .base import BaseHandler
logger=logging.getLogger(__name__)

@sync_to_async
def inbox_page(user_id,brand_id,section,page):
    query=InboxMessage.objects.filter(user_id=user_id,brand_id=brand_id).select_related('campaign','notification')
    if section=='offers':
        query=query.filter(is_offer=True).filter(Q(expires_at__isnull=True)|Q(expires_at__gt=timezone.now()))
        items=[m for m in query if message_available(m)]
        total=len(items)
    else:
        total=query.count();items=query
    last=max(1,(total+7)//8);page=max(1,min(page,last))
    selected=list(items[(page-1)*8:page*8])
    rows=[]
    for m in selected:
        active=message_available(m)
        label=('🆕 ' if not m.read_at else '✉️ ')+m.title[:48]+(' · منقضی/غیرفعال' if not active else '')
        rows.append([{'text':label,'callback_data':f'inbox_item_{m.pk}'}])
    return rows,page,last,total

@sync_to_async
def owned_item(user_id,brand_id,pk):
    item=InboxMessage.objects.filter(pk=pk,user_id=user_id,brand_id=brand_id).select_related('campaign','notification').first()
    if item is None:return None,False
    return item,message_available(item)

class InboxHandler(BaseHandler):
    async def show_inbox(self,callback,section='all',page=1):
        if section not in {'all','offers'}:
            await callback.answer('بخش نامعتبر است.',show_alert=True);return
        user,_=await self.get_or_create_user(callback.from_user)
        rows,page,last,total=await inbox_page(user.pk,self.brand.pk,section,page)
        text='📬 <b>صندوق پیام‌ها</b>' if section=='all' else '🎁 <b>فرصت‌های فعال</b>'
        text+='\n\n'+('پیام‌های شخصی و اطلاعیه‌های شما.' if section=='all' else 'پیشنهادهایی که هنوز برای شما فعال‌اند.')
        if not total:text+='\n\n'+('هنوز پیامی در صندوق ندارید.' if section=='all' else 'فعلاً فرصت فعالی ندارید.')
        if last>1:
            text+=f'\n\nصفحه {page} از {last}'
            rows.append([{'text':label,'callback_data':f'inbox_list_{section}_{number}'}
                for number,label in [(page-1,'◀️ قبلی'),(page+1,'بعدی ▶️')] if 1<=number<=last])
        rows.append([{'text':'✉️ پیام‌های من','callback_data':'inbox_list_all_1'},
                     {'text':'🎁 فرصت‌های فعال','callback_data':'inbox_list_offers_1'}])
        rows.append([{'text':'منوی اصلی','callback_data':'main_menu'}])
        await self.render_navigation(callback.message.chat.id,user,text,self.create_keyboard(rows),source_message_id=callback.message.message_id)
        await callback.answer()

    async def show_item(self,callback,pk):
        user,_=await self.get_or_create_user(callback.from_user)
        item,active=await owned_item(user.pk,self.brand.pk,pk)
        if item is None:
            await callback.answer('این پیام در صندوق شما نیست.',show_alert=True);return
        text=f'📅 {jalali_date(item.created_at,time=True)}\n\n'+item.body
        if not active:text+='\n\n⏳ این پیشنهاد منقضی یا غیرفعال شده است.'
        elif item.expires_at:text+='\n\n⏳ مهلت: '+jalali_date(item.expires_at,time=True)
        if len(text.encode('utf-16-le'))//2>4096:text=item.body
        rows=[]
        if active:
            for row in item.buttons or []:
                clean=[]
                for button in row:
                    callback_data=str(button.get('callback_data') or '')
                    url=str(button.get('url') or '')
                    if callback_data.startswith(('admin_','/')):continue
                    if url and not url.startswith('https://'):continue
                    if not(callback_data or url or button.get('copy_text')):continue
                    clean.append({k:v for k,v in button.items() if k in {'text','callback_data','url','copy_text','style'}})
                if clean:rows.append(clean)
        rows.extend([[{'text':'📬 صندوق پیام‌ها','callback_data':'inbox'}],[{'text':'منوی اصلی','callback_data':'main_menu'}]])
        await self.render_navigation(callback.message.chat.id,user,text,self.create_keyboard(rows),source_message_id=callback.message.message_id)
        try:
            if item.photo:
                path=Path(item.photo.path).resolve()
                if path.is_relative_to(Path(settings.MEDIA_ROOT).resolve()) and path.is_file():
                    await self.bot.send_photo(callback.message.chat.id,photo=FSInputFile(path))
            elif item.media:
                kind=item.media.get('kind');file_id=item.media.get('file_id');bot_id=item.media.get('bot_id')
                if file_id and kind in {'photo','video','document','audio','voice','animation'} and (not bot_id or str(bot_id)==str(self.bot.id)):
                    await getattr(self.bot,'send_'+kind)(callback.message.chat.id,**{kind:file_id})
        except Exception as exc:logger.warning('Inbox attachment delivery failed (%s)',type(exc).__name__)
        await InboxMessage.objects.filter(pk=item.pk,user_id=user.pk,brand_id=self.brand.pk,read_at__isnull=True).aupdate(read_at=timezone.now())
        await callback.answer()
