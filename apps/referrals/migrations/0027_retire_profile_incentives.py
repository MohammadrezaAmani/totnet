from django.db import migrations
from django.db.models import Q


def retire(apps, schema_editor):
    Rule=apps.get_model('referrals','NotificationRule')
    Notice=apps.get_model('referrals','GamificationNotification')
    retired=Rule.objects.filter(Q(kind='profile_completion')|Q(button_action='complete_profile'))
    retired_ids=list(retired.values_list('pk',flat=True))
    retired.update(is_active=False)
    for notice in Notice.objects.filter(sent_at__isnull=True).filter(
        Q(notification_type='profile_completion')|Q(rule_id__in=retired_ids)
    ).iterator():
        metadata=dict(notice.metadata or {})
        if metadata.get('event')=='purchase_profile_required':
            continue
        metadata.update(delivery_abandoned=True,abandonment_reason='profile_incentive_retired')
        notice.metadata=metadata
        notice.save(update_fields=['metadata'])


class Migration(migrations.Migration):
    dependencies=[('referrals','0026_alter_challengeprogram_offer_delay_minutes_and_more')]
    operations=[migrations.RunPython(retire,migrations.RunPython.noop)]
