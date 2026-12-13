from django.contrib import admin,messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q,Count
from django.utils import timezone
from zoneinfo import ZoneInfo
from .inbox_models import InboxCampaign,InboxMessage

class ScopedInboxAdmin(admin.ModelAdmin):
    def changeform_view(self,request,object_id=None,form_url='',extra_context=None):
        with timezone.override(ZoneInfo('Asia/Tehran')):
            response=super().changeform_view(request,object_id,form_url,extra_context)
            if hasattr(response,'render'):response.render()
            return response
    def changelist_view(self,request,extra_context=None):
        with timezone.override(ZoneInfo('Asia/Tehran')):
            response=super().changelist_view(request,extra_context)
            if hasattr(response,'render'):response.render()
            return response
    def formfield_for_dbfield(self,db_field,request,**kwargs):
        if db_field.name in {'starts_at','expires_at'}:kwargs['help_text']='تاریخ و ساعت به وقت تهران وارد می‌شود.'
        return super().formfield_for_dbfield(db_field,request,**kwargs)
    def brands(self,request):
        from apps.brands.models import Brand
        if request.user.is_superuser:return Brand.objects.all()
        return Brand.objects.filter(Q(pk=request.user.brand_id)|Q(pk__in=request.user.admin_brands.values('pk')))
    def get_queryset(self,request):
        return super().get_queryset(request).filter(brand__in=self.brands(request))
    def formfield_for_foreignkey(self,db_field,request,**kwargs):
        if db_field.name=='brand':kwargs['queryset']=self.brands(request)
        elif db_field.name=='recipient':
            from apps.accounts.models import User
            kwargs['queryset']=User.objects.filter(brand__in=self.brands(request),is_staff=False,user_type='customer')
        return super().formfield_for_foreignkey(db_field,request,**kwargs)
    def save_model(self,request,obj,form,change):
        if not self.brands(request).filter(pk=obj.brand_id).exists():raise PermissionDenied
        super().save_model(request,obj,form,change)

@admin.register(InboxCampaign)
class InboxCampaignAdmin(ScopedInboxAdmin):
    list_display=['title','brand','audience','is_offer','starts_at','expires_at','is_active','send_to_chat','dispatched_at','recipient_count','opened_count']
    list_filter=['brand','is_active','is_offer','audience','send_to_chat']
    search_fields=['title','body']
    readonly_fields=['last_user_id','dispatched_at','created_at','updated_at','recipient_count','opened_count','chat_count']
    actions=['activate','pause']
    def get_readonly_fields(self,request,obj=None):
        fields=list(self.readonly_fields)
        if obj and (obj.last_user_id or obj.dispatched_at):
            fields += [f.name for f in self.model._meta.fields if f.name not in {'id','is_active'}]
        return list(dict.fromkeys(fields))
    def get_queryset(self,request):
        return super().get_queryset(request).annotate(_recipients=Count('inboxmessage'),
            _opened=Count('inboxmessage',filter=Q(inboxmessage__read_at__isnull=False)),
            _sent=Count('inboxmessage',filter=Q(inboxmessage__chat_sent_at__isnull=False)))
    @admin.display(description='ثبت در صندوق')
    def recipient_count(self,obj):return getattr(obj,'_recipients',obj.inboxmessage_set.count()) if obj.pk else 0
    @admin.display(description='بازشده در صندوق')
    def opened_count(self,obj):return obj.inboxmessage_set.filter(read_at__isnull=False).count() if obj.pk else 0
    @admin.display(description='ارسال‌شده در چت')
    def chat_count(self,obj):return obj.inboxmessage_set.filter(chat_sent_at__isnull=False).count() if obj.pk else 0
    def save_model(self,request,obj,form,change):
        super().save_model(request,obj,form,change)
        if obj.is_active:
            transaction.on_commit(self.enqueue)
    @staticmethod
    def enqueue():
        from .inbox_tasks import publish_due_inbox_campaigns
        try:publish_due_inbox_campaigns.delay()
        except Exception:pass # The periodic job retries pending campaigns.
    @admin.action(description='فعال‌کردن و انتشار در زمان تعیین‌شده')
    def activate(self,request,queryset):
        for campaign in queryset:
            campaign.is_active=True;campaign.full_clean();campaign.save(update_fields=['is_active','updated_at'])
        transaction.on_commit(self.enqueue)
        self.message_user(request,'پیام‌ها برای انتشار آماده شدند.',messages.SUCCESS)
    @admin.action(description='توقف انتشار و غیرفعال‌کردن پیشنهاد')
    def pause(self,request,queryset):queryset.update(is_active=False)

@admin.register(InboxMessage)
class InboxMessageAdmin(ScopedInboxAdmin):
    list_display=['title','brand','user','is_offer','created_at','read_at','chat_sent_at','expires_at']
    list_filter=['brand','is_offer','created_at']
    search_fields=['title','user__username','user__telegram_id']
    readonly_fields=[f.name for f in InboxMessage._meta.fields]
    def has_add_permission(self,request):return False
    def has_delete_permission(self,request,obj=None):return False
