from datetime import timedelta
import re
from html import unescape,escape
from django.db import migrations
from django.utils import timezone

def backfill(apps,schema_editor):
    Notification=apps.get_model('referrals','GamificationNotification')
    Inbox=apps.get_model('bot','InboxMessage')
    Challenge=apps.get_model('referrals','UserChallenge')
    alias=schema_editor.connection.alias
    counts={}
    recent=Notification.objects.using(alias).filter(sent_at__gte=timezone.now()-timedelta(days=30)).exclude(
        notification_type__in=['profile_completion','expiry_5d']).select_related('user').order_by('-sent_at','-pk')
    for notice in recent.iterator(chunk_size=200):
        if counts.get(notice.user_id,0)>=100 or notice.user.brand_id!=notice.brand_id:continue
        meta=notice.metadata or {};payload=meta.get('delivery_payload') or {}
        if meta.get('delivery_abandoned') or not payload.get('text'):continue
        counts[notice.user_id]=counts.get(notice.user_id,0)+1
        text=payload['text'];media=payload.get('media_payload') or {}
        if media.get('kind')=='text':text+='\n\n'+escape(media.get('text') or '')
        title=unescape(re.sub('<[^>]+>','',text)).strip().splitlines()[0][:100]
        is_offer=notice.notification_type in {'challenge_offer','challenge_reminder'}
        expiry=None
        if is_offer and meta.get('challenge_id'):
            challenge=Challenge.objects.using(alias).filter(pk=meta['challenge_id'],user_id=notice.user_id,brand_id=notice.brand_id).first()
            if challenge:expiry=challenge.offer_expires_at if challenge.status=='offered' else challenge.ends_at
        Inbox.objects.using(alias).get_or_create(dedupe_key=f'notification:{notice.pk}',defaults={
            'brand_id':notice.brand_id,'user_id':notice.user_id,'notification_id':notice.pk,
            'title':title or 'پیام','body':text,'buttons':payload.get('buttons_data') or [],
            'media':media,'is_offer':is_offer,'expires_at':expiry,'read_at':notice.sent_at,
            'chat_sent_at':notice.sent_at,'created_at':notice.sent_at})

class Migration(migrations.Migration):
    dependencies=[('bot','0009_inboxcampaign_inboxmessage_and_more')]
    operations=[migrations.RunPython(backfill,migrations.RunPython.noop)]
