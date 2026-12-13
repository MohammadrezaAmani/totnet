import uuid
from django.db import models
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator,MaxValueValidator,MinValueValidator
from django.utils import timezone

INBOX_ACTIONS=[('', 'بدون دکمه'),('purchase_subscription','خرید اشتراک'),('my_subscriptions','اشتراک‌های من'),
    ('referral_system','معرفی دوستان'),('active_challenges','چالش‌های فعال'),('rewards','امتیازات'),
    ('support','پشتیبانی'),('useful_content','آکادمی'),('url','لینک HTTPS')]

class InboxCampaign(models.Model):
    brand=models.ForeignKey('brands.Brand',on_delete=models.CASCADE,verbose_name='برند')
    title=models.CharField('عنوان',max_length=100)
    body=models.TextField('متن پیام',max_length=2800,help_text='متن ساده؛ عنوان به‌صورت بولد نمایش داده می‌شود.')
    photo=models.FileField('عکس اختیاری',upload_to='inbox_campaigns/%Y/%m/',blank=True,
        validators=[FileExtensionValidator(['jpg','jpeg','png','webp'])])
    is_offer=models.BooleanField('نمایش در فرصت‌های فعال',default=False)
    audience=models.CharField('مخاطبان',max_length=12,default='all',choices=[('all','همه مشتریان'),
        ('active','اشتراک فعال'),('expired','اشتراک تمام‌شده'),('expiring','نزدیک انقضا'),('user','یک مشتری مشخص')])
    recipient=models.ForeignKey('accounts.User',on_delete=models.SET_NULL,null=True,blank=True,verbose_name='مشتری مشخص')
    service_category=models.CharField('فیلتر سرویس',max_length=20,blank=True,choices=[('','همه سرویس‌ها'),
        ('normal','نرمال'),('royal','رویال'),('iran_ip','IP ایران')])
    expiry_days=models.PositiveSmallIntegerField('بازه نزدیک انقضا (روز)',default=3,validators=[MinValueValidator(1),MaxValueValidator(90)])
    starts_at=models.DateTimeField('زمان انتشار',default=timezone.now)
    expires_at=models.DateTimeField('پایان اعتبار',null=True,blank=True)
    send_to_chat=models.BooleanField('اعلان در چت تلگرام هم ارسال شود',default=False)
    action=models.CharField('مقصد دکمه',max_length=40,blank=True,choices=INBOX_ACTIONS)
    action_label=models.CharField('متن دکمه',max_length=60,blank=True)
    action_url=models.URLField('آدرس HTTPS',blank=True)
    is_active=models.BooleanField('فعال / آماده انتشار',default=False,help_text='پیش‌نویس به مشتری نشان داده نمی‌شود؛ انتشار خودکار در زمان تعیین‌شده انجام می‌شود.')
    last_user_id=models.PositiveBigIntegerField(default=0,editable=False)
    dispatched_at=models.DateTimeField(null=True,blank=True,editable=False,verbose_name='پایان توزیع')
    created_at=models.DateTimeField(auto_now_add=True)
    updated_at=models.DateTimeField(auto_now=True)
    class Meta:
        verbose_name='پیام یا فرصت صندوق';verbose_name_plural='پیام‌ها و فرصت‌های صندوق'
        indexes=[models.Index(fields=['is_active','starts_at'],name='inbox_campaign_due_idx')]
    def __str__(self):return self.title
    def clean(self):
        errors={}
        if self.expires_at and self.expires_at<=self.starts_at:errors['expires_at']='پایان اعتبار باید بعد از زمان انتشار باشد.'
        if self.is_offer and not self.expires_at:errors['expires_at']='برای فرصت، پایان اعتبار تعیین کنید.'
        if self.audience=='user' and not self.recipient_id:errors['recipient']='مشتری را انتخاب کنید.'
        if self.recipient_id and (self.recipient.brand_id!=self.brand_id or self.recipient.is_staff or self.recipient.user_type!='customer'):
            errors['recipient']='مشتری باید متعلق به همین برند باشد.'
        if self.action=='url' and not self.action_url.startswith('https://'):errors['action_url']='لینک باید با https:// شروع شود.'
        if len((self.title+'\n'+self.body).encode('utf-16-le'))//2>3500:errors['body']='متن برای یک پیام تلگرام طولانی است.'
        if errors:raise ValidationError(errors)

class InboxMessage(models.Model):
    brand=models.ForeignKey('brands.Brand',on_delete=models.CASCADE)
    user=models.ForeignKey('accounts.User',on_delete=models.CASCADE,related_name='inbox_messages')
    campaign=models.ForeignKey(InboxCampaign,on_delete=models.PROTECT,null=True,blank=True)
    notification=models.OneToOneField('referrals.GamificationNotification',on_delete=models.SET_NULL,null=True,blank=True)
    dedupe_key=models.CharField(max_length=220,unique=True,default=uuid.uuid4)
    title=models.CharField(max_length=100)
    body=models.TextField()
    buttons=models.JSONField(default=list,blank=True)
    media=models.JSONField(default=dict,blank=True)
    photo=models.FileField(upload_to='inbox_campaigns/',blank=True)
    is_offer=models.BooleanField(default=False)
    expires_at=models.DateTimeField(null=True,blank=True)
    read_at=models.DateTimeField(null=True,blank=True)
    chat_sent_at=models.DateTimeField(null=True,blank=True)
    created_at=models.DateTimeField(default=timezone.now)
    class Meta:
        verbose_name='پیام صندوق کاربر';verbose_name_plural='صندوق پیام‌های کاربران'
        ordering=['-created_at','-pk']
        constraints=[models.UniqueConstraint(fields=['campaign','user'],name='unique_inbox_campaign_user')]
        indexes=[models.Index(fields=['brand','user','read_at'],name='inbox_unread_idx')]
    def __str__(self):return self.title
    def clean(self):
        if self.user_id and self.user.brand_id!=self.brand_id:raise ValidationError('کاربر متعلق به این برند نیست.')
        if self.campaign_id and self.campaign.brand_id!=self.brand_id:raise ValidationError('پیام متعلق به این برند نیست.')
