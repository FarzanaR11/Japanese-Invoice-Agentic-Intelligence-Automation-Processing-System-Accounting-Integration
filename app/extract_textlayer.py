"""Deterministic parser for PDFs that carry a text layer.

No model is involved. Every value is derived from word coordinates, and the
exact printed substring plus its bounding box is kept as evidence.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pymupdf

from .normalize import nfkc, parse_date, parse_money, parse_rate, tax_code_for_rate

ID_LABELS = ("請求書番号", "請求書No", "請求No")
SKIP_RIGHT_PREFIXES = ("請求書番号", "発行日", "TEL", "登録番号", "お支払", "御請求金額")
INVOICE_NO_RE = re.compile(r"[A-Z]{2,6}-\d{2,4}-\d{3,4}")


@dataclass
class Row:
    y: float
    words: list
    page: int = 1

    @property
    def text(self) -> str:
        return " ".join(w[4] for w in self.words)

    @property
    def x0(self) -> float:
        return min(w[0] for w in self.words)

    @property
    def x1(self) -> float:
        return max(w[2] for w in self.words)


def _rows(words: list, tol: float = 4.0) -> list[Row]:
    rows: list[Row] = []
    for w in sorted(words, key=lambda w: (w[1], w[0])):
        for r in rows:
            if abs(r.y - w[1]) <= tol:
                r.words.append(w)
                break
        else:
            rows.append(Row(w[1], [w]))
    for r in rows:
        r.words.sort(key=lambda w: w[0])
    rows.sort(key=lambda r: r.y)
    return rows


def _bbox(words: list) -> list[float]:
    return [min(w[0] for w in words), min(w[1] for w in words),
            max(w[2] for w in words), max(w[3] for w in words)]


def _money_words(row: Row) -> list:
    return [w for w in row.words if parse_money(w[4]) is not None]


def _row_after_label(rows: list[Row], label: str) -> Row | None:
    for r in rows:
        if any(w[4].startswith(label) for w in r.words):
            return r
    return None


def _value_after_label(row: Row, label: str, max_gap: float = 20.0) -> tuple[str, list]:
    """Return (value_text, words) following a label, stopping at a large horizontal gap.

    A visual row can contain several fields from different blocks (e.g. the due
    date and the grand total), so the value is the contiguous run after the label.
    """
    idx = None
    for i, w in enumerate(row.words):
        if w[4].startswith(label):
            idx = i
            break
    if idx is None:
        return "", []
    out = []
    prev_x1 = row.words[idx][2]
    for w in row.words[idx + 1:]:
        if w[0] - prev_x1 > max_gap:
            break
        out.append(w)
        prev_x1 = w[2]
    return "".join(w[4] for w in out), out


def _right_column_name(rows: list[Row], reg_row: Row | None, page_width: float) -> tuple[str, list]:
    limit_y = reg_row.y if reg_row else page_width
    for r in rows:
        if r.y >= limit_y:
            continue
        if not r.words or r.x0 < page_width * 0.5:
            continue
        if r.text.startswith(SKIP_RIGHT_PREFIXES):
            continue
        if "御請求金額" in r.text:
            continue
        return r.text, r.words
    return "", []


def parse_pdf(path: str | Path) -> dict:
    doc = pymupdf.open(str(path))
    pages = list(doc)
    all_rows: list[Row] = []
    page_rows: list[list[Row]] = []
    page_texts: list[str] = []

    for page in pages:
        words = page.get_text("words")
        rows = _rows(words)
        page_rows.append(rows)
        all_rows.extend(rows)
        page_texts.append(nfkc(page.get_text()))

    for pi, rows in enumerate(page_rows, start=1):
        for r in rows:
            r.page = pi

    page_width = pages[0].rect.width
    first = page_rows[0]

    # --- header fields -------------------------------------------------
    header: dict = {"evidence": {}, "warnings": []}

    inv_row = _row_after_label(first, "請求書番号")
    if inv_row:
        value, words = _value_after_label(inv_row, "請求書番号")
        header["invoice_number"] = value.strip()
        header["evidence"]["invoice_number"] = {
            "text": value.strip(), "page": 1, "bbox": _bbox(words or inv_row.words),
            "source": "text_layer"}

    issue_row = _row_after_label(first, "発行日")
    if issue_row:
        value, words = _value_after_label(issue_row, "発行日")
        d = parse_date(value)
        header["issue_date"] = d.isoformat() if d else None
        header["evidence"]["issue_date"] = {
            "text": value.strip(), "page": 1, "bbox": _bbox(words or issue_row.words),
            "source": "text_layer"}

    due_row = _row_after_label(all_rows, "お支払期日")
    if due_row:
        value, words = _value_after_label(due_row, "お支払期日")
        d = parse_date(value)
        header["due_date"] = d.isoformat() if d else None
        header["evidence"]["due_date"] = {
            "text": value.strip(), "page": due_row.page, "bbox": _bbox(words or due_row.words),
            "source": "text_layer"}

    reg_row = _row_after_label(first, "登録番号")
    if reg_row:
        value, words = _value_after_label(reg_row, "登録番号")
        header["registration_no"] = value.strip()
        header["evidence"]["registration_no"] = {
            "text": value.strip(), "page": 1, "bbox": _bbox(words or reg_row.words),
            "source": "text_layer"}

    name, name_words = _right_column_name(first, reg_row, page_width)
    header["partner_name"] = name
    if name:
        header["evidence"]["partner_name"] = {
            "text": name, "page": 1, "bbox": _bbox(name_words), "source": "text_layer"}
        # the address is the next row's right-hand words (the row may also hold
        # left-column content such as the 御請求金額 box)
        name_y = name_words[0][1]
        for r in first:
            if name_y < r.y <= name_y + 30:
                right = [w for w in r.words if w[0] > page_width * 0.5]
                right_text = " ".join(w[4] for w in right)
                if right_text and not right_text.startswith(SKIP_RIGHT_PREFIXES):
                    header["partner_address"] = right_text
                    break

    # --- invoice table -------------------------------------------------
    header_row = None
    for r in first:
        if any(w[4].startswith("品名") for w in r.words):
            header_row = r
            break
    if header_row is None:
        raise ValueError(f"{path}: could not locate the line-item header row")

    columns: dict[str, tuple[float, float]] = {}
    for w in header_row.words:
        t = w[4]
        for key, labels in {
            "qty": ("数量",), "unit": ("単位",), "price": ("単価",),
            "rate": ("税率",), "amount": ("金額",),
        }.items():
            if t in labels:
                columns[key] = (w[0], w[2])

    if "amount" not in columns:
        raise ValueError(f"{path}: no 金額 column found in header row {header_row.text!r}")

    def col_center(key: str) -> float:
        x0, x1 = columns[key]
        return (x0 + x1) / 2

    desc_limit = (columns["qty"][0] - 3) if "qty" in columns else 300.0

    # --- line items, one pass per page: a continuation page repeats the header
    lines: list[dict] = []
    for pi, rows in enumerate(page_rows, start=1):
        page_header = next((r for r in rows
                            if any(w[4].startswith("品名") for w in r.words)), None)
        if page_header is None:
            continue
        page_end = next((r.y for r in rows
                         if r.words and r.words[0][4] in ("小計", "消費税")
                         and r.y > page_header.y), float("inf"))
        for r in rows:
            if r.y <= page_header.y + 1 or r.y >= page_end:
                continue
            buckets: dict[str, list] = {k: [] for k in ("desc", "qty", "unit", "price", "rate", "amount")}
            for w in r.words:
                if w[0] < desc_limit:
                    buckets["desc"].append(w)
                    continue
                centre = (w[0] + w[2]) / 2
                key = min(columns, key=lambda k: abs(centre - col_center(k)))
                buckets[key].append(w)

            amount = parse_money("".join(w[4] for w in buckets["amount"]))
            if amount is None:
                continue
            qty = parse_money("".join(w[4] for w in buckets["qty"])) if buckets["qty"] else None
            price = parse_money("".join(w[4] for w in buckets["price"])) if buckets["price"] else None
            rate = parse_rate("".join(w[4] for w in buckets["rate"])) if buckets["rate"] else None
            description = " ".join(w[4] for w in buckets["desc"]).strip()
            if not description:
                continue
            lines.append({
                "description": description,
                "quantity": qty,
                "unit": "".join(w[4] for w in buckets["unit"]) or None,
                "unit_price": price,
                "amount": amount,
                "rate_percent": rate,
                "tax_code": tax_code_for_rate(rate),
                "page": pi,
                "evidence_bbox": _bbox(r.words),
            })

    # --- totals and tax -------------------------------------------------
    def rightmost_money(row: Row | None) -> int | None:
        if not row:
            return None
        mw = _money_words(row)
        return parse_money(mw[-1][4]) if mw else None

    subtotal_row = next((r for r in all_rows
                         if r.words and r.words[0][4] == "小計"), None)
    subtotal = rightmost_money(subtotal_row)

    tax_rows = [r for r in all_rows if any(w[4].startswith("消費税") for w in r.words) and r.y > (subtotal_row.y if subtotal_row else 0)]
    tax_breakdown = []
    for r in tax_rows:
        joined = "".join(w[4] for w in r.words)
        rate = parse_rate(joined)
        base_m = re.search(r"対象\s*([\d,]+)", joined)
        base = parse_money(base_m.group(1)) if base_m else None
        tax = rightmost_money(r)
        tax_breakdown.append({"code": tax_code_for_rate(rate), "rate_percent": rate,
                              "base": base, "tax": tax})

    total_row = None
    for r in all_rows:
        if any(w[4] == "合計" for w in r.words) and (subtotal_row is None or r.y > subtotal_row.y):
            total_row = r
            break
    total = rightmost_money(total_row)

    box_row = _row_after_label(first, "御請求金額")
    total_box = None
    if box_row:
        # the amount box sits slightly below the label, on the left half of the page
        for r in first:
            if box_row.y < r.y <= box_row.y + 40 and r.x0 < page_width * 0.45:
                value = rightmost_money(r)
                if value is not None:
                    total_box = value
                    break

    # --- consistency checks on identity ---------------------------------
    if header.get("invoice_number"):
        seen = {m.group(0) for r in all_rows for w in r.words for m in [INVOICE_NO_RE.search(w[4])] if m}
        if len(seen) > 1:
            header["warnings"].append(f"multiple invoice numbers seen on page: {sorted(seen)}")

    # default tax code when there is no rate column and exactly one tax line
    if not any(l["tax_code"] for l in lines):
        codes = {t["code"] for t in tax_breakdown if t["code"]}
        if len(codes) == 1:
            code = codes.pop()
            for l in lines:
                l["tax_code"] = code
        else:
            header["warnings"].append("could not assign a tax code to the lines")

    if header.get("issue_date") and header.get("due_date"):
        if header["due_date"] < header["issue_date"]:
            header["warnings"].append("due date precedes issue date")

    if total is not None and total_box is not None and total != total_box:
        header["warnings"].append(f"total {total} does not equal 御請求金額 box {total_box}")

    return {
        "source": str(path),
        "page_count": len(pages),
        "extraction_method": "text_layer",
        "currency": "JPY",
        "partner": {
            "printed_name": header.get("partner_name"),
            "registration_no": header.get("registration_no"),
            "address": header.get("partner_address"),
        },
        "invoice_number": header.get("invoice_number"),
        "issue_date": header.get("issue_date"),
        "due_date": header.get("due_date"),
        "lines": lines,
        "subtotal": subtotal,
        "tax_breakdown": tax_breakdown,
        "tax_amount": sum(t["tax"] for t in tax_breakdown if t["tax"] is not None),
        "total_amount": total,
        "total_box": total_box,
        "handwritten_annotations": [],
        "notes": [],
        "evidence": header["evidence"],
        "confidence": {k: 1.0 for k in ("invoice_number", "issue_date", "due_date",
                                        "partner_name", "registration_no")},
        "warnings": header["warnings"],
        "_page_texts": page_texts,
    }
