from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from asgiref.sync import async_to_sync
from django.test import TestCase, SimpleTestCase
from apps.subscriptions.free_plan_display import display_pages, hardening_ids
from apps.bot import test_plan_picker as fixture
from apps.orders.models import Order
from apps.brands.models import BrandConfiguration
from apps.vpn_providers.models import VPNProvider


def plan(volume, price, currency='T', provider=1):
    return SimpleNamespace(pk=volume, discounted_price=Decimal(price), currency=currency,
        traffic_limit_gb=Decimal(volume), vpn_provider_id=provider, display_order=volume)


class FreePagesTests(SimpleTestCase):
    def test_requested_five_plan_example_and_all_view(self):
        plans=[plan(v,1000 if v<50 else 5000) for v in (30,40,45,50,60)]
        extra=[plan(80,6000),plan(70,6000),plan(90,6000)]
        eligible={p.pk for p in plans+extra}
        pages=display_pages(plans,{'T':Decimal(2000)},eligible,8,filtered=True,universe=plans+extra,next_plans=extra)
        self.assertEqual([[p.pk for p in page] for page in pages],[[50,60],[40,45,70,80]])
        all_pages=display_pages(plans,{'T':Decimal(2000)},eligible,8)
        self.assertEqual([[p.pk for p in page] for page in all_pages],[[50,60],[30,40,45]])

    def test_rounding_currency_and_zero_price_are_respected(self):
        plans=[plan(1,1500),plan(2,0),plan(3,1000,'IRR')]
        pages=display_pages(plans,{'T':Decimal(1500),'IRR':Decimal(1000)}, {1,2,3},8)
        self.assertEqual([[p.pk for p in page] for page in pages],[[1,2,3]])

    def test_no_credit_or_disabled_preserves_order(self):
        plans=[plan(40,1000),plan(30,2000)]
        for credit,eligible in ((0,{30,40}),(10000,set())):
            self.assertEqual(display_pages(plans,{'T':Decimal(credit)},eligible,8),[plans])


class HardeningFlowTests(TestCase):
    setUp=fixture.PlanPickerTests.setUp
    feed=fixture.PlanPickerTests.feed
    plan=fixture.PlanPickerTests.plan
    picker=fixture.PlanPickerTests.picker
    click=fixture.PlanPickerTests.click
    buttons=fixture.PlanPickerTests.buttons
    open_service=fixture.PlanPickerTests.open_service

    def purchase(self,plan):
        return Order.objects.create(user=self.user,brand=self.brand,plan=plan,
            original_price=100,final_price=100,currency=plan.currency,status='completed')

    def test_policy_requires_first_completed_purchase_and_supports_overrides(self):
        plan=self.plan(30)
        self.assertEqual(async_to_sync(hardening_ids)(self.user,self.brand.pk,[plan]),set())
        order=self.purchase(plan)
        self.assertEqual(async_to_sync(hardening_ids)(self.user,self.brand.pk,[plan]),{plan.pk})
        config,_=BrandConfiguration.objects.get_or_create(brand=self.brand)
        config.custom_fields={'free_plan_hardening':{'disabled_services':['normal']}}
        config.save()
        self.assertEqual(async_to_sync(hardening_ids)(self.user,self.brand.pk,[plan]),set())
        config.custom_fields={};config.save()
        provider=VPNProvider.objects.create(brand=self.brand,name='Local panel',provider_type='connectix',
            base_url='https://example.invalid',configuration={'free_plan_hardening':False})
        plan.vpn_provider=provider;plan.save()
        self.assertEqual(async_to_sync(hardening_ids)(self.user,self.brand.pk,[plan]),set())
        order.status='pending';order.save()
        self.assertEqual(async_to_sync(hardening_ids)(self.user,self.brand.pk,[plan]),set())

    def test_next_range_choices_are_selectable_and_minimum_is_only_in_all(self):
        plans=[self.plan(v,price=100 if v<50 else 500) for v in (30,40,45,50,60)]
        extra=[self.plan(v,price=600) for v in (70,80,90)]
        self.purchase(plans[0])
        self.handlers['purchase'].purchase_credit=AsyncMock(return_value=Decimal(200))
        self.open_service();self.click('duration','m1');self.click('users','1');self.click('next');self.click('range','a')
        selected=lambda:[int(b.callback_data.removeprefix('select_plan_')) for b in self.buttons() if b.callback_data.startswith('select_plan_')]
        self.assertEqual(selected(),[p.pk for p in plans[3:]])
        self.click('page','2')
        self.assertEqual(selected(),[p.pk for p in plans[1:3]+extra[:2]])
        self.feed(callback=f'select_plan_{extra[0].pk}',user_id=1)
        self.assertEqual(Order.objects.exclude(status='completed').get().plan_id,extra[0].pk)
