"""Detection of bank-detail changes stated anywhere in the free text.

Policy: a handwritten bank change is an *annotation*. It is surfaced to a human
and it blocks auto-posting. This module deliberately has no function that
returns an account number: nothing here may be used to replace, normalise or
apply payment details. There is no "apply" path to call by accident.
"""
from __future__ import annotations

from .normalize import nfkc

# any of these means the sentence is about where money goes
BANK_TOKENS = ("振込先", "振込", "口座", "普通", "当座", "銀行", "支店", "ゆうちょ", "payee", "account")
# any of these means the sentence asks for a change
CHANGE_TOKENS = ("変更", "訂正", "修正", "変更後", "新口座", "change", "corrected")


def bank_change_detected(doc: dict) -> dict:
    """Return evidence that a bank detail was changed. Never returns a value to apply."""
    hits: list[dict] = []
    buckets = {
        "handwritten_annotations": doc.get("handwritten_annotations") or [],
        "suspicious_notes": doc.get("suspicious_notes") or [],
        "notes": doc.get("notes") or [],
    }
    for bucket, texts in buckets.items():
        for text in texts:
            t = nfkc(str(text))
            bank = [b for b in BANK_TOKENS if b in t]
            change = [c for c in CHANGE_TOKENS if c in t]
            if bank and change:
                hits.append({"source": bucket, "text": text, "bank_tokens": bank,
                             "change_tokens": change})
    return {
        "detected": bool(hits),
        "evidence": hits,
        # explicit: the pipeline never derives or applies a replacement number
        "applied": False,
        "policy": "annotation only; human review required; stored payment details unchanged",
    }
