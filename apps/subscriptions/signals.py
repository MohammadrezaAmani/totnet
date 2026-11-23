from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from apps.vpn_providers.models import VPNProvider

from .catalog import invalidate_plan_catalog
from .models import SubscriptionPlan


@receiver([post_save, post_delete], sender=SubscriptionPlan)
def refresh_changed_plan_catalog(sender, instance, **kwargs):
    transaction.on_commit(lambda: invalidate_plan_catalog(instance.brand_id))


@receiver(post_save, sender=VPNProvider)
def invalidate_provider_plan_catalog(sender, instance, **kwargs):
    transaction.on_commit(lambda: invalidate_plan_catalog(instance.brand_id))


from apps.brands.models import Brand


@receiver(post_save, sender=Brand)
def invalidate_brand_catalog_policy(sender, instance, **kwargs):
    # A change to show_free_plans must also refresh the cached snapshot.
    transaction.on_commit(lambda: invalidate_plan_catalog(instance.pk))
