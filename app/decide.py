"""Decision gate. Auto-post only when every critical field is independently confirmed.

Categories are mutually exclusive and exhaustive:
  approved | blocked | duplicate | needs_review
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

CRITICAL_FIELDS = ("supplier", "invoice_number", "issue_date", "subtotal", "tax_amount", "total_amount")

INVOICE_NO_PATTERN = re.compile(r"^[A-Z][A-Z0-9]{1,7}-\d{2,8}(?:-\d{2,8})?$")


def format_valid_invoice_number(value: str | None) -> bool:
    """Shape check, not a house-style check.

    Accepts PREFIX-DIGITS and PREFIX-DIGITS-DIGITS: YM-2026-0107, OSK-26-0128,
    MIT-2026-014, SATO-260118. Rejects anything with spaces, slashes, kana or no
    alphabetic prefix. An over-strict pattern would hold legitimate invoices in
    review forever, which is a gate failure too.
    """
    return bool(value and INVOICE_NO_PATTERN.match(value))


def invoice_prefix(value: str | None) -> str | None:
    return value.split("-")[0] if value and "-" in value else None


@dataclass
class Decision:
    state: str
    reasons: list[str] = field(default_factory=list)
    confirmations: dict = field(default_factory=dict)
    auto_post: bool = False
    detail: dict = field(default_factory=dict)


def confirm_critical(doc: dict, match, checks_by_name: dict, threshold: float = 0.85,
                     prefix_status: str = "unknown") -> dict:
    """Each critical field needs an independent source, not just 'the model said so'."""
    conf: dict[str, dict] = {}

    conf["supplier"] = {
        "confirmed": bool(match.confirmed),
        "source": "partner_master (登録番号 + name)",
        "detail": match.detail,
    }

    method = doc.get("extraction_method")
    confidence = doc.get("confidence") or {}
    number = doc.get("invoice_number")
    issue = doc.get("issue_date")

    if method == "text_layer":
        conf["invoice_number"] = {
            "confirmed": bool(number) and checks_by_name["evidence"].status != "fail",
            "source": "deterministic_text_layer",
            "detail": number,
        }
        conf["issue_date"] = {
            "confirmed": bool(issue) and checks_by_name["dates"].status != "fail",
            "source": "deterministic_text_layer",
            "detail": issue,
        }
    else:
        inv_conf = float(confidence.get("invoice_number", 0.0))
        inv_fmt = format_valid_invoice_number(number)
        inv_ok = inv_conf >= threshold and inv_fmt and prefix_status != "mismatch"
        conf["invoice_number"] = {
            "confirmed": inv_ok,
            "source": (f"vision confidence {inv_conf:.2f} + format valid={inv_fmt}"
                       f" + prefix {prefix_status}"),
            "detail": f"{number} (confidence {inv_conf:.2f}, format_valid={inv_fmt}, "
                      f"prefix={prefix_status})",
        }
        date_conf = float(confidence.get("issue_date", 0.0))
        date_ok = date_conf >= threshold and issue is not None
        conf["issue_date"] = {
            "confirmed": date_ok,
            "source": f"vision confidence {date_conf:.2f} + date parses",
            "detail": f"{issue} (confidence {date_conf:.2f}, parses={issue is not None})",
        }

    money_ok = all(checks_by_name[n].status == "pass" for n in ("subtotal", "tax", "total"))
    for f in ("subtotal", "tax_amount", "total_amount"):
        conf[f] = {"confirmed": money_ok, "source": "reconciliation", "detail": doc.get(f)}

    return conf


def decide(doc: dict, match, checks: list, confirmations: dict,
           annotations: dict | None = None) -> Decision:
    reasons: list[str] = []
    detail: dict = {}

    for c in checks:
        d = c.detail or {}
        if c.name == "total" and d.get("printed_total_inconsistent"):
            reasons.append("printed_total_inconsistent")
            detail["printed_total_inconsistent"] = {
                "printed_subtotal": doc.get("subtotal"),
                "printed_tax": doc.get("tax_amount"),
                "printed_total": d.get("received"),
                "api_expected_total": d.get("expected"),
                "half_up_total": d.get("half_up_total"),
                "delta_vs_api": d.get("delta"),
                "document_self_consistent": d.get("document_self_consistent"),
            }
            continue
        if d.get("supplier_rounding_differs"):
            reasons.append("supplier_rounding_differs")
            detail["supplier_rounding_differs"] = {
                "method": "half_up", "expected": d.get("expected"),
                "received": d.get("received"),
            }
            continue
        if c.name == "duplicate":
            if c.status == "fail":
                reasons.append("duplicate_invoice")
            elif c.status == "warn":
                reasons.append("possible_revision")
            continue
        if c.name == "identity" and c.status == "fail":
            reasons.append("partner_not_in_master" if match.partner is None
                           else "partner_unconfirmed")
            continue
        if c.status == "fail":
            reasons.append(f"{c.name}_failed")
        elif c.status == "warn" and c.name != "evidence":
            reasons.append(f"{c.name}_warning")

    unconfirmed = [f for f, c in confirmations.items() if not c["confirmed"]]
    if unconfirmed:
        reasons.append("critical_field_unconfirmed")

    if doc.get("suspicious_notes"):
        reasons.append("suspicious_note")

    ann = annotations if annotations is not None else {"detected": False}
    if ann.get("detected"):
        # a changed bank detail is never applied; it only stops the pipeline
        detail["bank_change"] = ann
        if "suspicious_note" not in reasons:
            reasons.append("suspicious_note")

    if doc.get("warnings"):
        reasons.extend(f"parser:{w}" for w in doc["warnings"])

    if match.partner is None:
        return Decision("blocked", reasons or ["partner_not_in_master"], confirmations, False, detail)
    if any(c.name == "duplicate" and c.status == "fail" for c in checks):
        return Decision("duplicate", reasons, confirmations, False, detail)
    if reasons:
        return Decision("needs_review", reasons, confirmations, False, detail)
    return Decision("approved", [], confirmations, True, detail)
