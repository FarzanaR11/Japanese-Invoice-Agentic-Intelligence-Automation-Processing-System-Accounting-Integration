"""Decision gate. Auto-post only when every critical field is independently confirmed."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

CRITICAL_FIELDS = ("supplier", "invoice_number", "issue_date", "subtotal", "tax_amount", "total_amount")

INVOICE_NO_PATTERN = re.compile(r"^[A-Z]{2,6}-\d{2,4}-\d{3,4}$")


def format_valid_invoice_number(value: str | None) -> bool:
    return bool(value and INVOICE_NO_PATTERN.match(value))


def invoice_prefix(value: str | None) -> str | None:
    return value.split("-")[0] if value and "-" in value else None


@dataclass
class Decision:
    state: str
    reasons: list[str] = field(default_factory=list)
    confirmations: dict = field(default_factory=dict)
    auto_post: bool = False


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

    money_ok = (checks_by_name["subtotal"].status == "pass"
                and checks_by_name["tax"].status == "pass"
                and checks_by_name["total"].status == "pass")
    for f in ("subtotal", "tax_amount", "total_amount"):
        conf[f] = {"confirmed": money_ok, "source": "reconciliation", "detail": doc.get(f)}

    return conf


def decide(doc: dict, match, checks: list, confirmations: dict) -> Decision:
    reasons: list[str] = []

    for c in checks:
        if c.status == "fail":
            if c.name == "total" and c.detail.get("supplier_rounding_differs"):
                reasons.append("supplier_rounding_differs")
            else:
                reasons.append(f"{c.name}_failed")
        elif c.status == "warn" and c.name != "evidence":
            reasons.append(f"{c.name}_warning")

    unconfirmed = [f for f, c in confirmations.items() if not c["confirmed"]]
    if unconfirmed:
        reasons.append("critical_field_unconfirmed")

    if doc.get("suspicious_notes"):
        reasons.append("suspicious_note")

    if doc.get("warnings"):
        reasons.extend(f"parser:{w}" for w in doc["warnings"])

    if reasons:
        return Decision("needs_review", reasons, confirmations, auto_post=False)
    return Decision("approved", [], confirmations, auto_post=True)
