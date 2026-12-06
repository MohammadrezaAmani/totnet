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

    def test_colors_only_mark_headers_mobile_devices_and_one_two_users(self):
        self.plan(30,users=1);self.plan(30,users=2);self.plan(30,users=3)
        self.open_service()
        def find(action,value):
            return next(b for b in self.buttons() if b.callback_data.endswith(':'+action+':'+value))
        self.assertEqual(find('header','internet').style,'success')
        self.assertEqual(find('device','iphone').style,'success')
        self.assertEqual(find('users','1').style,'success')
        self.assertEqual(find('users','2').style,'success')
        self.assertIsNone(find('users','3').style)
        self.assertIsNone(find('internet','mci').style)
        self.assertIsNone(find('duration','m1').style)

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

class NameOnlyOnboardingTests(TestCase):
    setUp=registration.RegistrationFlowTests.setUp
    feed=registration.RegistrationFlowTests.feed

    def test_signup_finishes_after_name_without_device_question(self):
        self.feed(text='/start VALID')
        self.feed(callback='onboarding_no_subscription')
        self.feed(text='کاربر آزمایشی')
        user=User.objects.get(telegram_id=2,brand=self.brand)
        self.assertEqual(BotState.objects.get(user=user).current_state,'main_menu')
        self.assertEqual(UserProfile.objects.get(user=user).devices,[])
        self.assertIsNone(user.phone_number)
