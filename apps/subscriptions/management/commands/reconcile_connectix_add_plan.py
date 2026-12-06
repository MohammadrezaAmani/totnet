"""Manually finalize an ambiguous plan addition after verifying it in Connectix."""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.orders.models import Order
from apps.subscriptions.models import SubscriptionPlanAddition


class Command(BaseCommand):
    help = "Finalize an ambiguous add-plan only after checking the Connectix account."

    def add_arguments(self, parser):
        parser.add_argument("--order", required=True, help="Local order number")
        parser.add_argument("--client-id", required=True, help="Verified Connectix account id")
        parser.add_argument("--plan-id", required=True, help="Verified Connectix plan id")
        parser.add_argument("--confirm-remote", action="store_true", help="Assert that this exact plan is present on the account")

    @transaction.atomic
    def handle(self, *args, **options):
        if not options["confirm_remote"]:
            raise CommandError("Explicit remote verification is required (--confirm-remote).")
        order = Order.objects.select_for_update().filter(
            order_number=options["order"], order_type=Order.OrderType.RENEWAL,
        ).first()
        if not order:
            raise CommandError("Renewal order not found")
        addition = SubscriptionPlanAddition.objects.select_for_update().filter(order=order).first()
        if not addition:
            raise CommandError("No plan-addition record for this order")
        if (addition.remote_client_id != options["client_id"]
                or addition.remote_plan_id != options["plan_id"]):
            raise CommandError("Supplied client/plan identifiers do not match the saved request")
        if addition.status == SubscriptionPlanAddition.Status.CONFIRMED:
            self.stdout.write("Already confirmed")
            return
        if addition.status != SubscriptionPlanAddition.Status.NEEDS_REVIEW:
            raise CommandError("Only operations needing review can be reconciled")
        addition.status = SubscriptionPlanAddition.Status.CONFIRMED
        addition.confirmed_at = timezone.now()
        addition.error_code = ""
        addition.save(update_fields=["status", "confirmed_at", "error_code", "updated_at"])
        order.status = Order.OrderStatus.COMPLETED
        order.save(update_fields=["status", "updated_at"])
        self.stdout.write(self.style.SUCCESS("Remote plan addition reconciled"))
