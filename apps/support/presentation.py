"""Shared customer-facing ticket replies for admins and service representatives."""
from html import escape


def customer_reply_buttons(ticket_id):
    return [[
        {"text": "✅ مشکلم حل شد", "callback_data": f"ticket_close_{ticket_id}"},
        {"text": "💬 مشکلم حل نشد / پاسخ", "callback_data": f"ticket_reply_{ticket_id}"},
    ]]


def customer_reply_text(ticket, content):
    preview = content[:3200]
    if len(content) > 3200:
        preview += "\n… متن کامل در تیکت قابل مشاهده است."
    return (f"💬 <b>پاسخ پشتیبانی</b>\n"
            f"🎫 تیکت: <code>{escape(ticket.ticket_number)}</code>\n"
            f"📌 موضوع: {escape(ticket.subject)}\n\n{escape(preview)}\n\n"
            "اگر مشکل حل نشده، دکمهٔ پاسخ را بزنید یا روی همین پیام ریپلای کنید.")
