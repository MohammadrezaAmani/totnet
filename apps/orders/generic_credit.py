"""Bank-independent, conservative incoming-credit recognition.

No sender/bank-name allowlist. Destination identifiers must be explicitly enrolled.
Unknown or ambiguous wording is never evidence of a credit.
"""
import re
from decimal import Decimal

from .sms_relay import normalize

NUMBER = r'(?:[0-9]{1,3}(?:[,٬][0-9]{3})+|[0-9]+)'
UNIT = r'(?:ریال|تومان|IRR|IRT|rial|toman)'
CREDIT = r'(?:واریز(?:ی)?|بستانکار|افزایش\s+موجودی|دریافت\s+وجه|credit|deposit)'
DENY = re.compile(r'برداشت|بدهکار|خرید|پرداخت|عدم\s+واریز|ناموفق|برگشت|ابطال|رمز|گذر\s*واژه|احراز|کد\s*(?:ورود|تایید|تأیید)|\b(?:debit|withdrawal|purchase|payment|otp|password|verification|login)\b', re.I)
ACCOUNT = re.compile(r'(?:^|[\s،؛])(?:به\s+)?(?:شماره\s+)?(?:حساب|کارت|شبا|account|card|iban)(?:\s+مقصد)?\s*[:：=]?\s*(?P<id>(?:IR)?[0-9*][0-9*./-]{3,99})(?![0-9*./-])', re.I)
AMOUNT = re.compile(r'(?<!\w)' + CREDIT + r'\s*[:：=]?\s*(?:مبلغ\s*[:：=]?\s*)?\+?\s*(?P<amount>' + NUMBER + r')(?:\s*(?P<unit>' + UNIT + r'))?(?![0-9,٬.])', re.I)
LABELED = re.compile(r'(?:^|\n)\s*(?:مبلغ|amount)\s*[:：=]\s*\+?\s*(?P<amount>' + NUMBER + r')(?:\s*(?P<unit>' + UNIT + r'))?(?![0-9,٬.])', re.I)
MASKAN = re.compile(r'(?:^|\n)\s*انتقال\s+اینترنت\s*[:：]\s*\+\s*(?P<amount>' + NUMBER + r')(?:\s*(?P<unit>' + UNIT + r'))?(?![0-9,٬.])', re.I)
REFERENCE = re.compile(r'(?:^|\n)\s*(?:شماره\s+)?(?:پیگیری|مرجع|reference|ref)\s*[:：=]\s*([0-9A-Za-z./-]{1,100})\s*(?:\n|$)', re.I)


def parse_generic_credit(relay, sender, original):
    text = normalize(original)
    if re.search(r'دلار|یورو|\b(?:USD|EUR|GBP|AED)\b', text, re.I):
        return None
    if DENY.search(text):
        return None
    # A configured masked account must match literally; no suffix guessing.
    accounts = {m['id'].upper() for m in ACCOUNT.finditer(text)
                if not re.search(r'(?:از|from)\s*$', text[:m.start()], re.I)}
    if accounts != {normalize(relay.recipient).upper()}:
        return None
    matches = list(AMOUNT.finditer(text)) + list(MASKAN.finditer(text))
    labeled = list(LABELED.finditer(text))
    if not matches and re.search(r'(?<!\w)' + CREDIT + r'(?!\w)', text, re.I):
        matches = labeled
    elif matches and labeled:
        matches += labeled
    if not matches:
        return None
    amounts = set()
    for match in matches:
        unit = (match['unit'] or '').lower()
        if not unit and re.match(r'[A-Za-zآ-ی]', text[match.end():]):
            return None
        if match.re is MASKAN:
            if unit and unit not in {'ریال', 'irr', 'rial'}:
                return None
            unit = 'irr'
        if not unit:
            # Several banks omit the unit. It must be enrolled per account.
            unit = relay.amount_unit.lower()
        if unit not in {'ریال', 'irr', 'rial', 'تومان', 'irt', 'toman'}:
            return None
        amount = Decimal(match['amount'].replace(',', '').replace('٬', ''))
        amount *= 10 if unit in {'تومان', 'irt', 'toman'} else 1
        if not 0 < amount <= Decimal('9999999999999999'):
            return None
        amounts.add(amount)
    if len(amounts) != 1:
        return None
    refs = set(REFERENCE.findall(text))
    if len(refs) > 1:
        return None
    return amounts.pop(), next(iter(refs), None)
