"""File classification: pdf_text / pdf_scan / image."""
from __future__ import annotations

from pathlib import Path

import pymupdf

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp"}
MAX_BYTES = 25 * 1024 * 1024


def classify(path: str | Path) -> str:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(p)
    if p.stat().st_size > MAX_BYTES:
        raise ValueError(f"{p.name}: file exceeds {MAX_BYTES // 1024 // 1024} MB")
    suffix = p.suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        return "image"
    if suffix == ".pdf":
        with pymupdf.open(str(p)) as doc:
            text = "".join(page.get_text() for page in doc)
        return "pdf_text" if len(text.strip()) >= 20 else "pdf_scan"
    raise ValueError(f"{p.name}: unsupported file type {suffix!r}")
