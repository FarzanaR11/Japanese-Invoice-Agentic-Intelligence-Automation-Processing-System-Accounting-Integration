"""Decision gate. Auto-post only when every critical field is independently confirmed."""
from __future__ import annotations

from dataclasses import dataclass, field

CRITICAL_FIELDS = ("supplier", "invoice_number", "issue_date", "subtotal", "tax_amount", "total_amount")


@dataclass
class Decision:
    state: str
    reasons: list[str] = field(default_factory=list)
    confirmations: dict = field(default_factory=dict)
    auto_post: bool = False


def confirm_critical(doc: dict, match, checks: list, checks_by_name: dict) -> dict:
    """Each critical field needs an independent source, not just 'the model said so'."""
    conf: dict[str, dict] = {}

    conf["supplier"] = {
        "confirmed": bool(match.confirmed),
        "source": "partner_master (登録番号 + name)",
        "detail": match.detail,
    }

    # text-layer PDFs: the deterministic parse *is* the independent source
    method = doc.get("extraction_method")
    parse_source = "deterministic_text_layer" if method == "text_layer" else "model_confidence"

    conf["invoice_number"] = {
        "confirmed": bool(doc.get("invoice_number")) and method == "text_layer"
                     and checks_by_name["evidence"].status != "fail",
        "source": parse_source,
        "detail": doc.get("invoice_number"),
    }
    conf["issue_date"] = {
        "confirmed": bool(doc.get("issue_date")) and method == "text_layer"
                     and checks_by_name["dates"].status != "fail",
        "source": parse_source,
        "detail": doc.get("issue_date"),
    }

    money_ok = (checks_by_name["subtotal"].status == "pass"
                and checks_by_name["tax"].status == "pass"
                and checks_by_name["total"].status == "pass")
    for f in ("subtotal", "tax_amount", "total_amount"):
        conf[f] = {"confirmed": money_ok, "source": "reconciliation", "detail": doc.get(f)}

    return conf


def decide(doc: dict, match, checks: list, confirmations: dict) -> Decision:
    reasons: list[str] = []

    # evidence is informational (policy): it is surfaced in the UI/report but
    # never blocks a field that is confirmed by another independent source.
    for c in checks:
        if c.status == "fail":
            reasons.append(f"{c.name}_failed")
        elif c.status == "warn" and c.name != "evidence":
            reasons.append(f"{c.name}_warning")

    unconfirmed = [f for f, c in confirmations.items() if not c["confirmed"]]
    if unconfirmed:
        reasons.append("critical_field_unconfirmed")

    if doc.get("warnings"):
        reasons.extend(f"parser:{w}" for w in doc["warnings"])

    if reasons:
        return Decision("needs_review", reasons, confirmations, auto_post=False)
    return Decision("approved", [], confirmations, auto_post=True)
