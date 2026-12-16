"""Normalisation primitives: dates, money, names, tax codes."""
from __future__ import annotations

import re
import unicodedata
from datetime import date

ERA_OFFSETS = {"令和": 2018, "平成": 1988, "昭和": 1925, "大正": 1911, "明治": 1867}

_ERA_RE = re.compile(r"(令和|平成|昭和|大正|明治)\s*(\d+)\s*年\s*(\d+)\s*月\s*(\d+)\s*日")
_ISO_RE = re.compile(r"(\d{4})\s*[年/.\-]\s*(\d{1,2})\s*[月/.\-]\s*(\d{1,2})")
_MONEY_RE = re.compile(r"^\d+$")
_NEG_PREFIX = "△▲-−－"


def nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def parse_date(raw: str | None) -> date | None:
    """2026年1月7日 / 2026/01/18 / 2026-01-07 / 令和8年2月5日 -> date."""
    if not raw:
        return None
    s = nfkc(raw)
    m = _ERA_RE.search(s)
    if m:
        era, year, month, day = m.group(1), int(m.group(2)), int(m.group(3)), int(m.group(4))
        try:
            return date(ERA_OFFSETS[era] + year, month, day)
        except ValueError:
            return None
    m = _ISO_RE.search(s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def parse_money(raw: str | None) -> int | None:
    """'¥1,250' / '△ 30,000' / '150,000' -> int. Returns None if not numeric."""
    if raw is None:
        return None
    s = nfkc(raw).strip().replace(",", "").replace("¥", "").replace("￥", "").replace(" ", "")
    negative = bool(s) and s[0] in _NEG_PREFIX
    if negative:
        s = s[1:]
    if not _MONEY_RE.match(s or ""):
        return None
    value = int(s)
    return -value if negative else value


def parse_rate(raw: str | None) -> int | None:
    """'8%' / '10％' / '10' / '0.1' -> 8 / 10 / 10 / 10.

    Vision models return the rate column inconsistently: sometimes '10%',
    sometimes a bare '10'. Both mean ten percent, so a bare number is accepted.
    """
    if not raw:
        return None
    s = nfkc(raw).strip()
    m = re.search(r"(\d+(?:\.\d+)?)\s*[%％]", s)
    if m:
        value = float(m.group(1))
    elif re.fullmatch(r"\d+(?:\.\d+)?", s):
        value = float(s)
    else:
        return None
    if 0 < value <= 1 and "." in s:   # '0.1' == 10%; a bare '1' is 1%
        value *= 100
    return int(round(value))


def tax_code_for_rate(rate: int | None) -> str | None:
    return {10: "T10", 8: "T08"}.get(rate or -1)


def normalize_name(name: str | None) -> str:
    if not name:
        return ""
    s = re.sub(r"\s+", "", nfkc(name))
    for suffix in ("株式会社", "有限会社", "合同会社", "合名会社", "合資会社"):
        s = s.replace(suffix, "")
    return s.replace("(株)", "").replace("(有)", "")


def compact(text: str) -> str:
    """Whitespace-insensitive form used for evidence substring checks."""
    return re.sub(r"\s+", "", nfkc(text))


_DASHES = "‐‑‒–—―−－ー"


def normalize_invoice_number(value: str | None) -> str:
    """NFKC, upper case, unify dash variants, drop spaces.

    'YM－2026－0107' and 'ym-2026-0107' are the same invoice number. Used for the
    duplicate content key; the *printed* form is what gets sent to the API.
    """
    if not value:
        return ""
    s = nfkc(value).upper()
    for d in _DASHES:
        s = s.replace(d, "-")
    return re.sub(r"[\s・]", "", s)


def content_key(partner_code: str | None, invoice_number: str | None,
                issue_date: str | None, total_amount: int | None) -> str:
    """Normalised identity of an invoice's *content*, independent of the file.

    partner + invoice number + issue date + total. Two different files that
    describe the same invoice collide here; the same file read twice also
    collides. A file hash is deliberately NOT part of this: a re-scan of the same
    invoice must still be caught as a duplicate.
    """
    import hashlib
    raw = "|".join([
        (partner_code or "").strip(),
        normalize_invoice_number(invoice_number),
        (issue_date or "").strip(),
        "" if total_amount is None else str(total_amount),
    ])
    return hashlib.sha256(raw.encode()).hexdigest()[:24]
