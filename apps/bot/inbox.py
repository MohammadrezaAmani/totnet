"""Private inbox storage. No purchase, referral or reward mutations occur here."""
import hashlib,json,re,uuid,logging
from datetime import timedelta
from html import escape,unescape
from django.db import transaction
from django.db.models import Q,F
from django.utils import timezone
from apps.accounts.models import User
from apps.subscriptions.models import Subscription
from .inbox_models import InboxCampaign,InboxMessage
logger=logging.getLogger(__name__)

def title_for(text):
    plain=unescape(re.sub('<[^>]+>','',text or '')).strip()
    return (plain.splitlines()[0] if plain else 'پیام جدید')[:100]

def campaign_available(campaign,at=None):
    now=at or timezone.now()
    return campaign.is_active and campaign.starts_at<=now and (not campaign.expires_at or campaign.expires_at>now)

def message_available(message,at=None):
    now=at or timezone.now()
    if message.expires_at and message.expires_at<=now:return False
    if message.campaign_id:
        if not campaign_available(message.campaign,now):return False
        if not campaign_audience(message.campaign,now).filter(pk=message.user_id).exists():return False
    if message.notification_id:
        meta=message.notification.metadata or {}
        if meta.get('delivery_abandoned') and (message.is_offer or meta.get('abandonment_reason')):return False
        if message.notification.rule_id and not message.notification.rule.is_active:return False
        challenge_id=meta.get('challenge_id')
        if message.is_offer and challenge_id:
            from apps.referrals.models import UserChallenge
            return UserChallenge.objects.filter(pk=challenge_id,user_id=message.user_id,brand_id=message.brand_id,
                status__in=['offered','active'],program__is_active=True).filter(
                Q(status='offered',offer_expires_at__gt=now)|Q(status='active',ends_at__gt=now)).exists()
    return True

def mirror_notification(notification,payload=None):
    """Use the original ledger ID: repeated delivery never creates another inbox item."""
    payload=payload or (notification.metadata or {}).get('delivery_payload') or {}
    if not payload.get('text') or (notification.metadata or {}).get('delivery_abandoned'):return None
    if notification.user.brand_id!=notification.brand_id:return None
    linked=(notification.metadata or {}).get('inbox_message_id')
    if linked:
        InboxMessage.objects.filter(pk=linked,user_id=notification.user_id,brand_id=notification.brand_id).update(chat_sent_at=notification.sent_at)
        return None
    is_offer=notification.notification_type in {'challenge_offer','challenge_reminder'}
    expiry=None
    challenge_id=(notification.metadata or {}).get('challenge_id')
    if is_offer and challenge_id:
        from apps.referrals.models import UserChallenge
        challenge=UserChallenge.objects.filter(pk=challenge_id,user_id=notification.user_id,brand_id=notification.brand_id).first()
        if challenge:expiry=challenge.offer_expires_at if challenge.status=='offered' else challenge.ends_at
    body=payload['text']
    media=payload.get('media_payload') or {}
    if media.get('kind')=='text':body+='\n\n'+escape(media.get('text') or '')
    item,created=InboxMessage.objects.get_or_create(dedupe_key=f'notification:{notification.pk}',defaults={
        'brand_id':notification.brand_id,'user_id':notification.user_id,'notification':notification,
        'title':title_for(payload['text']),'body':body,'buttons':payload.get('buttons_data') or [],
        'media':payload.get('media_payload') or {},'is_offer':is_offer,'expires_at':expiry,
        'chat_sent_at':notification.sent_at})
    if not created:
        InboxMessage.objects.filter(pk=item.pk).update(chat_sent_at=notification.sent_at,expires_at=expiry)
    return item

def mirror_broadcast(brand_id,user_ids,text,buttons=None,msg_type='text',file_id=None,key=None):
    if not text:return
    event=key or uuid.uuid4().hex
    users=User.objects.filter(brand_id=brand_id,telegram_id__in=user_ids,is_active=True,is_staff=False,user_type='customer')
    for user in users:
        digest=hashlib.sha256(f'{brand_id}:{user.pk}:{event}'.encode()).hexdigest()
        InboxMessage.objects.get_or_create(dedupe_key='broadcast:'+digest,defaults={
            'brand_id':brand_id,'user':user,'title':title_for(text),'body':text,'buttons':buttons or [],
            'media':{'kind':msg_type,'file_id':file_id} if file_id else {}})

def campaign_audience(campaign,at=None):
    now=at or timezone.now()
    users=User.objects.filter(brand_id=campaign.brand_id,is_active=True,is_staff=False,user_type='customer',telegram_id__gt=0)
    subs=Subscription.objects.filter(brand_id=campaign.brand_id)
    if campaign.service_category:subs=subs.filter(plan__service_category=campaign.service_category)
    active=subs.filter(status='active').filter(Q(expires_at__isnull=True)|Q(expires_at__gt=now)).filter(
        Q(starts_at__isnull=True)|Q(starts_at__lte=now)).filter(Q(traffic_limit_gb__isnull=True)|Q(traffic_used_gb__lt=F('traffic_limit_gb')))
    if campaign.audience=='user':users=users.filter(pk=campaign.recipient_id)
    elif campaign.audience=='active':users=users.filter(pk__in=active.values('owner_id'))
    elif campaign.audience=='expired':users=users.filter(pk__in=subs.values('owner_id')).exclude(pk__in=active.values('owner_id'))
    elif campaign.audience=='expiring':users=users.filter(pk__in=active.filter(expires_at__lte=now+timedelta(days=campaign.expiry_days)).values('owner_id'))
    if campaign.service_category and campaign.audience in {'all','user'}:users=users.filter(pk__in=subs.values('owner_id'))
    return users.order_by('pk')

def campaign_buttons(campaign):
    if not campaign.action:return []
    button={'text':campaign.action_label or dict(campaign._meta.get_field('action').choices).get(campaign.action,'مشاهده'),'style':'success'}
    if campaign.action=='url':button['url']=campaign.action_url
    else:button['callback_data']=campaign.action
    return [[button]]

@transaction.atomic
def publish_campaign(campaign_id,batch_size=200):
    campaign=InboxCampaign.objects.select_for_update().get(pk=campaign_id)
    if campaign.dispatched_at or not campaign_available(campaign):return 0
    campaign.full_clean()
    users=list(campaign_audience(campaign).filter(pk__gt=campaign.last_user_id)[:batch_size])
    body=f'<b>{escape(campaign.title)}</b>\n\n{escape(campaign.body)}'
    for user in users:
        message,created=InboxMessage.objects.get_or_create(campaign=campaign,user=user,defaults={
            'brand_id':campaign.brand_id,'dedupe_key':f'campaign:{campaign.pk}:{user.pk}',
            'title':campaign.title,'body':body,'buttons':campaign_buttons(campaign),
            'photo':campaign.photo.name,'is_offer':campaign.is_offer,'expires_at':campaign.expires_at})
        if campaign.send_to_chat and not message.chat_sent_at:
            from apps.referrals.tasks import _queue_once
            _queue_once(user=user,brand_id=campaign.brand_id,notification_type='custom',
                dedupe_key=f'inbox-campaign:{campaign.pk}:{user.pk}',text=body,
                buttons_data=[[{'text':'📬 مشاهده در صندوق','callback_data':f'inbox_item_{message.pk}','style':'primary'}]],
                metadata={'inbox_message_id':message.pk})
        campaign.last_user_id=user.pk
    if len(users)<batch_size:campaign.dispatched_at=timezone.now()
    campaign.save(update_fields=['last_user_id','dispatched_at','updated_at'])
    return len(users)
