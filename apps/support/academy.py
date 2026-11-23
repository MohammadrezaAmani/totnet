"""Persist Telegram content independently of the original chat message."""

from aiogram.types import MessageEntity
from django.db import transaction
from django.db.models import Max

from .models import UsefulContent, UsefulContentMessage

# Telegram file_id is bot-specific. Never replay another bot's file_id.
MEDIA = (
    "photo",
    "video",
    "animation",
    "audio",
    "document",
    "voice",
    "video_note",
    "sticker",
)
CAPTIONED = frozenset(("photo", "video", "animation", "audio", "document", "voice"))


def _entities(values):
    return [
        entity.model_dump(mode="json", exclude_none=True) for entity in values or []
    ]


def capture_message(message, bot_id):
    source = {
        "source_chat_id": message.chat.id,
        "source_message_id": message.message_id,
        "bot_id": bot_id,
    }
    if message.text is not None:
        return {
            **source,
            "kind": "text",
            "text": message.text,
            "entities": _entities(message.entities),
        }
    for kind in MEDIA:
        media = getattr(message, kind, None)
        if media:
            if kind == "photo":
                media = media[-1]
            payload = {**source, "kind": kind, "file_id": media.file_id}
            if kind in CAPTIONED:
                payload.update(
                    caption=message.caption,
                    caption_entities=_entities(message.caption_entities),
                )
            return payload
    raise ValueError("این نوع پیام قابل ذخیره نیست.")


async def send_message(bot, chat_id, payload):
    kind = payload["kind"]
    if kind == "text":
        return await bot.send_message(
            chat_id,
            payload["text"],
            parse_mode=None,
            entities=[
                MessageEntity.model_validate(e) for e in payload.get("entities", [])
            ],
        )
    if kind not in MEDIA or payload.get("bot_id") != bot.id:
        raise ValueError("فایل باید دوباره برای همین ربات ارسال شود.")
    kwargs = {kind: payload["file_id"]}
    if kind in CAPTIONED:
        kwargs.update(
            caption=payload.get("caption"),
            parse_mode=None,
            caption_entities=[
                MessageEntity.model_validate(e)
                for e in payload.get("caption_entities", [])
            ],
        )
    return await getattr(bot, f"send_{kind}")(chat_id, **kwargs)


@transaction.atomic
def save_message(*, brand_id, lesson_id, payload, message_id=None):
    lesson = UsefulContent.objects.select_for_update().get(
        pk=lesson_id, brand_id=brand_id
    )
    if message_id:
        block = UsefulContentMessage.objects.get(pk=message_id, lesson=lesson)
        block.payload = payload
        block.save(update_fields=["payload"])
        return block
    if payload.get("source_message_id") is not None:
        existing = lesson.messages.filter(
            payload__source_chat_id=payload["source_chat_id"],
            payload__source_message_id=payload["source_message_id"],
            payload__bot_id=payload["bot_id"],
        ).first()
        if existing:
            return existing
    position = (lesson.messages.aggregate(last=Max("position"))["last"] or 0) + 1
    return UsefulContentMessage.objects.create(
        lesson=lesson, position=position, payload=payload
    )


@transaction.atomic
def change_message(*, brand_id, lesson_id, message_id, action):
    lesson = UsefulContent.objects.select_for_update().get(
        pk=lesson_id, brand_id=brand_id
    )
    block = lesson.messages.get(pk=message_id)
    if action == "delete":
        block.delete()
        return
    if action == "up":
        other = (
            lesson.messages.filter(position__lt=block.position)
            .order_by("-position")
            .first()
        )
    elif action == "down":
        other = (
            lesson.messages.filter(position__gt=block.position)
            .order_by("position")
            .first()
        )
    else:
        raise ValueError("عملیات نامعتبر است.")
    if other:
        old, new = block.position, other.position
        # Position zero is reserved for the temporary swap under the lesson lock.
        lesson.messages.filter(pk=block.pk).update(position=0)
        lesson.messages.filter(pk=other.pk).update(position=old)
        lesson.messages.filter(pk=block.pk).update(position=new)
