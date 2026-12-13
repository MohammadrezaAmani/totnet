from asgiref.sync import async_to_sync
from django.test import TestCase
from apps.bot import test_plan_picker as picker_fixture
from apps.bot import test_registration as registration
from apps.accounts.models import User,UserProfile
from apps.bot.models import BotState
from apps.orders.models import Order

class PurchaseContextTests(TestCase):
    setUp=picker_fixture.PlanPickerTests.setUp
    feed=picker_fixture.PlanPickerTests.feed
    plan=picker_fixture.PlanPickerTests.plan
    picker=picker_fixture.PlanPickerTests.picker
    click=picker_fixture.PlanPickerTests.click
    buttons=picker_fixture.PlanPickerTests.buttons
    open_service=picker_fixture.PlanPickerTests.open_service

    def test_multi_selection_stays_on_form_until_explicit_submission(self):
        self.plan(70,users=2)
        self.open_service()
        for action,value in [('device','iphone'),('device','windows'),('internet','mci'),('internet','adsl'),('duration','m1'),('users','2')]:
            self.click(action,value)
            self.assertEqual(self.picker()['stage'],'bundle')
        self.assertEqual(self.picker()['devices'],['iphone','windows'])
        self.assertEqual(self.picker()['internets'],['mci','adsl'])
        before=dict(self.picker());self.click('header','device');self.assertEqual(self.picker(),before)
        self.click('next');self.assertEqual(self.picker()['stage'],'ranges')
        self.click('back');self.assertEqual(self.picker()['devices'],['iphone','windows'])

    def test_purchase_questions_are_blue_and_choices_neutral(self):
        self.plan(30, users=1)
        self.plan(30, users=2)
        self.open_service()
        buttons = self.buttons()
        self.assertEqual(len([b for b in buttons if ':header:' in b.callback_data]), 2)
        for button in buttons:
            self.assertEqual(button.style, 'primary' if ':header:' in button.callback_data else 'success' if ':next:' in button.callback_data else None)
        self.assertFalse(any(':preferences:' in b.callback_data for b in buttons))
        self.click('users', '2')
        selected = next(b for b in self.buttons() if b.callback_data.endswith(':users:2'))
        self.assertIn('✓', selected.text)
        self.assertIsNone(selected.style)

    def test_optional_pages_keep_selections_and_return_to_purchase(self):
        self.plan(30)
        self.open_service()
        self.click('duration', 'm1')
        self.click('users', '1')
        self.click('preferences', 'device')
        self.assertEqual(self.picker()['stage'], 'devices')
        self.click('device', 'iphone')
        self.click('device', 'windows')
        self.assertEqual(self.picker()['stage'], 'devices')
        self.assertFalse(any(':internet:' in b.callback_data for b in self.buttons()))
        self.click('preferences', 'internet')
        self.click('internet', 'mci')
        self.click('internet', 'adsl')
        self.assertEqual(self.picker()['stage'], 'internets')
        self.assertEqual(sum(b.style == 'success' for b in self.buttons()), 0)
        self.click('preferences_done')
        self.assertEqual(self.picker()['stage'], 'bundle')
        self.assertEqual(self.picker()['devices'], ['iphone', 'windows'])
        self.assertEqual(self.picker()['internets'], ['mci', 'adsl'])
        self.click('next')
        self.assertEqual(self.picker()['stage'], 'ranges')
        self.assertEqual(Order.objects.count(), 0)

    def test_deselection_and_missing_required_filters_do_not_advance(self):
        self.plan(30);self.open_service()
        self.click('device','iphone');self.click('device','iphone')
        self.assertEqual(self.picker()['devices'],[])
        self.click('next');self.assertEqual(self.picker()['stage'],'bundle')
        self.click('device','forged');self.assertEqual(self.picker()['devices'],[])

    def test_context_is_saved_without_changing_price_and_gift_does_not_change_buyer_device(self):
        plan=self.plan(30);self.open_service()
        self.click('device','iphone');self.click('internet','mci')
        order=Order.objects.create(user=self.user,brand=self.brand,plan=plan,order_type='new_subscription',
            original_price=100,final_price=100,currency='USD')
        handler=self.handlers['purchase']
        async_to_sync(handler._save_selection_context)(self.user,order)
        order.refresh_from_db()
        self.assertEqual(order.selection_context,{'devices':['iphone'],'internet_types':['mci']})
        self.assertEqual(order.final_price,100)
        self.assertEqual(UserProfile.objects.get(user=self.user).devices,['iphone'])
        self.click('device','iphone');self.click('device','windows')
        gift=Order.objects.create(user=self.user,brand=self.brand,plan=plan,order_type='gift',
            original_price=100,final_price=100,currency='USD')
        async_to_sync(handler._save_selection_context)(self.user,gift)
        gift.refresh_from_db()
        self.assertEqual(gift.selection_context['devices'],['windows'])
        self.assertEqual(UserProfile.objects.get(user=self.user).devices,['iphone'])

class IdentityOnboardingTests(TestCase):
    setUp=registration.RegistrationFlowTests.setUp
    feed=registration.RegistrationFlowTests.feed

    def test_signup_collects_devices_then_offers_existing_subscription(self):
        self.feed(text='/start VALID')
        self.feed(callback='onboarding_no_subscription')
        self.feed(text='کاربر آزمایشی')
        user=User.objects.get(telegram_id=2,brand=self.brand)
        self.assertEqual(BotState.objects.get(user=user).state_data['step'],'device')
        self.feed(callback='setup_device_windows')
        self.feed(callback='finish_devices')
        self.assertEqual(BotState.objects.get(user=user).state_data['step'],'claim_existing_subscription')
        self.feed(callback='onboarding_finish_claims')
        self.assertEqual(BotState.objects.get(user=user).current_state,'main_menu')
        self.assertEqual(UserProfile.objects.get(user=user).devices,['windows'])
        self.assertIsNone(user.phone_number)
