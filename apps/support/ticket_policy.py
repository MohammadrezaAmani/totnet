from datetime import timedelta
from django.db import transaction
from django.db.models import Q, F
from django.utils import timezone
from apps.accounts.models import User
from apps.subscriptions.models import Subscription
from .models import SupportCategory, SupportTicket

DEFAULT_CATEGORIES=('قطعی یا کندی سرعت','پرداخت،خرید و تمدید','دریافت و استفاده از امتیازات','نصب برنامه ها و استفاده از اشتراک')
INTERNETS={'mci':'همراه اول','irancell':'ایرانسل','rightel':'رایتل','adsl':'ADSL/VDSL','fiber':'فیبر نوری','other':'سایر'}
TICKET_INTERNET_CHOICES={'mci':'همراه اول','irancell_rightel':'ایرانسل/رایتل','wifi':'وای فای (اپراتور در متن تیکت اعلام می‌شود)'}
INTERNETS.update(TICKET_INTERNET_CHOICES)
SERVICES={'normal':'نرمال','royal':'رویال','iran_ip':'ip ایران'}

def ensure_defaults(brand):
    # Keep historical categories/tickets and the separate manual-referral flow.
    SupportCategory.objects.get_or_create(brand=brand,name='ثبت معرفی‌های گذشته',defaults={
        'kind':'legacy_referrals','display_order':0,'is_active':True})
    SupportCategory.objects.filter(brand=brand, kind='general').exclude(
        name__in=DEFAULT_CATEGORIES).update(is_active=False)
    for index,name in enumerate(DEFAULT_CATEGORIES):
        SupportCategory.objects.update_or_create(brand=brand,name=name,defaults={
            'kind':'general','display_order':index,'is_active':True})


def active_subscription(user_id,brand_id):
    now=timezone.now()
    return Subscription.objects.filter(owner_id=user_id,brand_id=brand_id,status='active',vpn_provider__status='active').exclude(plan__is_trial=True).filter(Q(is_gift=False)|Q(order__recipient_id=F('owner_id'))).filter(
        Q(expires_at__isnull=True)|Q(expires_at__gt=now)).filter(
        Q(traffic_limit_gb__isnull=True)|Q(traffic_used_gb__lt=F('traffic_limit_gb'))).filter(
        Q(starts_at__isnull=True)|Q(starts_at__lte=now)).exists()

@transaction.atomic
def approve_legacy_ticket(ticket_id,reviewer):
    ticket=SupportTicket.objects.select_for_update(of=("self",)).select_related('category','customer','legacy_referral_target').get(pk=ticket_id)
    permitted=reviewer.is_superuser or (reviewer.is_staff and (reviewer.brand_id==ticket.brand_id or reviewer.admin_brands.filter(pk=ticket.brand_id).exists()))
    if not permitted:raise ValueError('دسترسی بررسی این برند را ندارید.')
    target=ticket.legacy_referral_target
    if not ticket.category_id or ticket.category.kind!='legacy_referrals' or ticket.legacy_referral_applied_at:
        raise ValueError('این تیکت قابل تأیید معرفی نیست.')
    if ticket.customer.brand_id!=ticket.brand_id or not target or target.brand_id!=ticket.brand_id or target.pk==ticket.customer_id or not target.is_active:
        raise ValueError('کاربر معرفی‌شده معتبر و متعلق به همین برند را انتخاب کنید.')
    if not active_subscription(target.pk,ticket.brand_id):raise ValueError('کاربر معرفی‌شده اشتراک فعال ندارد.')
    if target.referred_by_id and target.referred_by_id!=ticket.customer_id:raise ValueError('برای این کاربر معرف دیگری ثبت شده است.')
    ticket.legacy_referral_approved_at=timezone.now()
    ticket.legacy_referral_reviewed_by=reviewer
    ticket.legacy_referral_error=''
    ticket.status='pending_internal'
    ticket.save(update_fields=['legacy_referral_approved_at','legacy_referral_reviewed_by','legacy_referral_error','status','updated_at'])

@transaction.atomic
def apply_legacy_ticket(ticket_id,at=None):
    now=at or timezone.now()
    ticket=SupportTicket.objects.select_for_update(of=("self",)).select_related('category','customer','legacy_referral_target').get(pk=ticket_id)
    if (ticket.category.kind!='legacy_referrals' or not ticket.legacy_referral_approved_at or ticket.legacy_referral_applied_at
        or ticket.status in {'cancelled','closed','resolved'} or ticket.legacy_referral_approved_at+timedelta(hours=3)>now):return False
    target=ticket.legacy_referral_target
    error=''
    if ticket.customer.brand_id!=ticket.brand_id or not target or target.brand_id!=ticket.brand_id or not target.is_active or not ticket.customer.is_active:error='اطلاعات کاربر معتبر نیست.'
    elif not active_subscription(target.pk,ticket.brand_id):error='اشتراک کاربر دیگر فعال نیست.'
    elif target.referred_by_id and target.referred_by_id!=ticket.customer_id:error='معرف دیگری ثبت شده است.'
    if error:
        ticket.legacy_referral_error=error;ticket.save(update_fields=['legacy_referral_error','updated_at']);return False
    from apps.referrals.models import ReferralLink, Referral
    from apps.referrals.services import attribute_referral
    existing=Referral.objects.filter(brand_id=ticket.brand_id,referee_id=target.pk,referrer_id=ticket.customer_id).exclude(status='rejected').exists()
    if not existing:
        link=ReferralLink.objects.filter(brand_id=ticket.brand_id,user_id=ticket.customer_id,is_active=True,crypto_only=False).first()
        if not link:link=ReferralLink.objects.create(brand_id=ticket.brand_id,user_id=ticket.customer_id,campaign_name='ثبت تأییدشده معرفی‌های گذشته')
        if not attribute_referral(user_id=target.pk,brand_id=ticket.brand_id,code=link.code,notify_join=False):
            ticket.legacy_referral_error='ثبت معرفی ممکن نشد؛ تعارض یا چرخه را بررسی کنید.'
            ticket.save(update_fields=['legacy_referral_error','updated_at']);return False
    ticket.legacy_referral_applied_at=now
    ticket.legacy_referral_error=''
    ticket.status='resolved';ticket.resolved_at=now
    ticket.save(update_fields=['legacy_referral_applied_at','legacy_referral_error','status','resolved_at','updated_at'])
    return True

CLIENT_APPS={'connectix':'Connectix','v2rayng':'V2rayng','streinsand':'Streinsand','v2box':'V2box','happ':'Happ','others':'others'}
