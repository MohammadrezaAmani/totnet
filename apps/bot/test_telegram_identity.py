from unittest.mock import MagicMock, patch
from asgiref.sync import async_to_sync
from aiogram.types import User as TelegramUser
from django.test import TestCase
from django.core.cache import cache
from apps.accounts.models import User, UserProfile
from apps.brands.models import Brand
from apps.bot.models import BotState
from apps.bot.handlers.base import BaseHandler

class TelegramIdentityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.brand = Brand.objects.create(name="Identity", slug="identity", bot_token="identity-token", contact_email="a@example.invalid")
        self.handler = BaseHandler(MagicMock(), self.brand)
        self.telegram = TelegramUser(id=98765, is_bot=False, first_name="Person", username="person")

    def test_duplicate_identity_uses_original_without_deleting_rows(self):
        first = User.objects.create(username="original", brand=self.brand, telegram_id=98765, wallet_balance=42)
        second = User.objects.create(username="duplicate", brand=self.brand, telegram_id=98765)
        for use_cache in (False, True, True):
            user, created = async_to_sync(self.handler.get_or_create_user)(self.telegram, use_cache=use_cache)
            self.assertEqual(user.pk, first.pk)
            self.assertFalse(created)
        first.refresh_from_db()
        self.assertEqual(first.wallet_balance, 42)
        self.assertTrue(User.objects.filter(pk=second.pk, telegram_id=98765).exists())

    def test_repeated_registration_reuses_identity_and_initializes_once(self):
        first, created = async_to_sync(self.handler._register_telegram_user)(self.telegram, False)
        second, again = async_to_sync(self.handler._register_telegram_user)(self.telegram, False)
        self.assertTrue(created)
        self.assertFalse(again)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(BotState.objects.filter(user=first).count(), 1)
        self.assertEqual(UserProfile.objects.filter(user=first).count(), 1)

    def test_profile_failure_rolls_back_entire_registration(self):
        with patch("apps.accounts.models.UserProfile.objects.create", side_effect=RuntimeError("failed")):
            with self.assertRaises(RuntimeError):
                async_to_sync(self.handler._register_telegram_user)(self.telegram, False)
        self.assertFalse(User.objects.filter(brand=self.brand, telegram_id=98765).exists())
        self.assertFalse(BotState.objects.filter(brand=self.brand).exists())
