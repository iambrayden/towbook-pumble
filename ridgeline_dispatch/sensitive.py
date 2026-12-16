"""Removes payment card data from anything read from Towbook before it is stored, shown or logged.

Towbook billing notes can hold a motor club's card number, expiry and security code. Ridgeline Admin
has no reason to keep them, so they are replaced as soon as a response is parsed."""
from __future__ import annotations

import re
from typing import Any

CARD_REMOVED = "[card removed]"
_CARD = re.compile(r"(?<![\d.])(?:\d[ -]?){12,18}\d(?![\d]|\.\d)")
_LABELED_CARD = re.compile(r"\b(CCN|CC\s*#|card(?:\s+(?:number|no\.?|#))?)(\s*[:#=]?\s*)(?:\d[ -]?){11,18}\d\b", re.IGNORECASE)
_CODE = re.compile(r"\b(CCV2?|CVV2?|CVC2?|CID|CSC|security\s+code)(\s*[:#=]?\s*)\d{3,4}\b", re.IGNORECASE)
_EXPIRY = re.compile(r"\b(exp(?:iry|iration)?(?:\s+date)?)(\s*[:#=]?\s*)(\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?|\d{1,2}\s*/\s*\d{2,4}|\d{4}\b)",
                     re.IGNORECASE)


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _card(m: re.Match) -> str:
    digits = re.sub(r"\D", "", m.group(0))
    return CARD_REMOVED if 13 <= len(digits) <= 19 and _luhn(digits) else m.group(0)


def scrub_text(text: str) -> str:
    if not text or not any(ch.isdigit() for ch in text):
        return text
    out = _LABELED_CARD.sub(lambda m: f"{m.group(1)}{m.group(2)}{CARD_REMOVED}", text)
    out = _CARD.sub(_card, out)
    if out != text or _CODE.search(out):
        out = _CODE.sub(lambda m: f"{m.group(1)}{m.group(2)}[removed]", out)
        out = _EXPIRY.sub(lambda m: f"{m.group(1)}{m.group(2)}[removed]", out)
    return out


def scrub(data: Any) -> Any:
    """Returns a copy of parsed JSON with card numbers, security codes and card expiry dates removed."""
    if isinstance(data, str):
        return scrub_text(data)
    if isinstance(data, dict):
        return {k: scrub(v) for k, v in data.items()}
    if isinstance(data, list):
        return [scrub(v) for v in data]
    return data
