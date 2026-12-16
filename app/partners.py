"""Supplier master: fetch from the accounting API and match printed identities."""
from __future__ import annotations

from dataclasses import dataclass

import httpx
from rapidfuzz import fuzz

from .config import settings
from .normalize import normalize_name


@dataclass
class PartnerMatch:
    partner: dict | None
    method: str            # registration_no+name | registration_no_only | exact_name | alias | normalized | fuzzy | none
    confirmed: bool        # both 登録番号 and name agree with the master
    detail: str


def fetch_partners() -> list[dict]:
    r = httpx.get(
        f"{settings.api_base_url}/partners",
        headers={"X-API-Key": settings.api_key},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["data"]["partners"]


def match_partner(
    printed_name: str | None,
    registration_no: str | None,
    partners: list[dict],
) -> PartnerMatch:
    """Match order: 登録番号, exact name, alias, normalised name, fuzzy (candidate only)."""
    reg = (registration_no or "").strip()
    name = (printed_name or "").strip()
    norm = normalize_name(name)

    by_reg = {p["registration_no"]: p for p in partners}

    if reg and reg in by_reg:
        p = by_reg[reg]
        names = [p["name"], *p.get("aliases", [])]
        if name and name in names:
            return PartnerMatch(p, "registration_no+name", True,
                                f"{reg} matches {p['partner_code']}; name exact ({name})")
        if norm and norm in [normalize_name(n) for n in names]:
            return PartnerMatch(p, "registration_no+name", True,
                                f"{reg} matches {p['partner_code']}; name matches after normalisation")
        return PartnerMatch(p, "registration_no_only", False,
                            f"{reg} matches {p['partner_code']} but printed name {name!r} "
                            f"does not match {names}")

    for p in partners:
        if name and name == p["name"]:
            return PartnerMatch(p, "exact_name", False,
                                f"name exact but 登録番号 {reg!r} did not match {p['registration_no']}")
        if name and name in p.get("aliases", []):
            return PartnerMatch(p, "alias", False,
                                f"alias match {name!r}; 登録番号 {reg!r} unverified")
        if norm and norm == normalize_name(p["name"]):
            return PartnerMatch(p, "normalized", False,
                                f"normalised name match; 登録番号 {reg!r} unverified")

    scored = sorted(
        ((fuzz.ratio(norm, normalize_name(p["name"])), p) for p in partners),
        key=lambda x: x[0],
        reverse=True,
    )
    if scored and scored[0][0] >= 90:
        score, p = scored[0]
        return PartnerMatch(p, "fuzzy", False,
                            f"fuzzy candidate {score}/100 -> {p['partner_code']}; not authoritative")

    return PartnerMatch(None, "none", False,
                        f"no partner matched name={name!r} registration_no={reg!r}")
