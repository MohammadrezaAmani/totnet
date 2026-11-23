from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.types import MessageEntity
from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, TestCase

from apps.brands.models import Brand

from .academy import (
    CAPTIONED,
    MEDIA,
    capture_message,
    change_message,
    save_message,
    send_message,
)
from .models import UsefulContent


class AcademyPayloadTests(SimpleTestCase):
    def test_text_preserves_entities_and_plain_markup(self):
        message = SimpleNamespace(
            chat=SimpleNamespace(id=55),
            message_id=1,
            text="test <&>",
            entities=[MessageEntity(type="bold", offset=0, length=4)],
        )
        payload = capture_message(message, 100)
        bot = SimpleNamespace(id=100, send_message=AsyncMock())
        async_to_sync(send_message)(bot, 200, payload)
        self.assertEqual(bot.send_message.await_args.args, (200, "test <&>"))
        self.assertIsNone(bot.send_message.await_args.kwargs["parse_mode"])
        self.assertEqual(bot.send_message.await_args.kwargs["entities"][0].type, "bold")

    def test_supported_media_and_caption_are_replayed_without_original_message(self):
        for kind in MEDIA:
            with self.subTest(kind=kind):
                media = SimpleNamespace(file_id="file-id")
                message = SimpleNamespace(
                    chat=SimpleNamespace(id=55),
                    message_id=2,
                    text=None,
                    caption="کپشن <&>",
                    caption_entities=[],
                    **{kind: [media] if kind == "photo" else media},
                )
                payload = capture_message(message, 100)
                sender = AsyncMock()
                bot = SimpleNamespace(id=100, **{f"send_{kind}": sender})
                async_to_sync(send_message)(bot, 200, payload)
                self.assertEqual(sender.await_args.kwargs[kind], "file-id")
                if kind in CAPTIONED:
                    self.assertEqual(sender.await_args.kwargs["caption"], "کپشن <&>")
                    self.assertIsNone(sender.await_args.kwargs["parse_mode"])
                with self.assertRaises(ValueError):
                    async_to_sync(send_message)(SimpleNamespace(id=999), 200, payload)


class AcademyStorageTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(
            name="Academy",
            slug="academy-test",
            contact_email="a@example.com",
            bot_token="100:test",
        )
        self.other = Brand.objects.create(
            name="Other",
            slug="academy-other",
            contact_email="b@example.com",
            bot_token="200:test",
        )
        self.lesson = UsefulContent.objects.create(
            brand=self.brand, category="install", title="Lesson", is_active=False
        )

    def test_append_replace_reorder_delete_and_brand_isolation(self):
        first = save_message(
            brand_id=self.brand.pk,
            lesson_id=self.lesson.pk,
            payload={"kind": "text", "text": "first"},
        )
        second_payload = {
            "kind": "photo",
            "file_id": "file",
            "source_chat_id": 55,
            "source_message_id": 8,
            "bot_id": 100,
        }
        second = save_message(
            brand_id=self.brand.pk, lesson_id=self.lesson.pk, payload=second_payload
        )
        self.assertEqual(
            save_message(
                brand_id=self.brand.pk, lesson_id=self.lesson.pk, payload=second_payload
            ).pk,
            second.pk,
        )
        with self.assertRaises(UsefulContent.DoesNotExist):
            save_message(
                brand_id=self.other.pk, lesson_id=self.lesson.pk, payload=second_payload
            )
        with self.assertRaises(UsefulContent.DoesNotExist):
            change_message(
                brand_id=self.other.pk,
                lesson_id=self.lesson.pk,
                message_id=first.pk,
                action="delete",
            )
        change_message(
            brand_id=self.brand.pk,
            lesson_id=self.lesson.pk,
            message_id=second.pk,
            action="up",
        )
        self.assertEqual(
            list(self.lesson.messages.values_list("pk", flat=True)),
            [second.pk, first.pk],
        )
        save_message(
            brand_id=self.brand.pk,
            lesson_id=self.lesson.pk,
            message_id=second.pk,
            payload={"kind": "text", "text": "updated"},
        )
        second.refresh_from_db()
        self.assertEqual(second.payload["text"], "updated")
        change_message(
            brand_id=self.brand.pk,
            lesson_id=self.lesson.pk,
            message_id=first.pk,
            action="delete",
        )
        self.assertEqual(self.lesson.messages.count(), 1)
        self.assertFalse(self.lesson.is_active)
