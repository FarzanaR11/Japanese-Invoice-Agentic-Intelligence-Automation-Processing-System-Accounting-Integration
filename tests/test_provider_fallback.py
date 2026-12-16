"""Offline provider tests: Gemini primary, one controlled OpenRouter fallback."""
from __future__ import annotations

import dataclasses
import json

import httpx
import pytest
from PIL import Image

from app import extract_vision as ev
from app import pipeline
from app.providers import (DEFAULT_OPENROUTER_MODEL, OPENROUTER_ENDPOINT,
                           ExtractionFailed, valid_free_openrouter_model)

RAW = {
    "invoice_number": "TST-2026-0001",
    "issue_date": "2026-01-01",
    "due_date": "2026-01-31",
    "partner_name": "テスト商事株式会社",
    "registration_no": "T1234567890123",
    "partner_address": "東京都千代田区1-1",
    "lines": [{
        "description": "事務用品", "quantity": "1", "unit": "個",
        "unit_price": "1,000", "rate_percent": "10", "amount": "1,000",
        "tax_code": "T10",
    }],
    "subtotal": "1,000",
    "tax_amount": "100",
    "total_amount": "1,100",
    "tax_breakdown": [{"rate_percent": "10", "base": "1,000", "tax": "100"}],
    "handwritten_annotations": [],
    "notes": [],
    "suspicious_notes": [],
    "confidence": {
        "invoice_number": 0.99, "issue_date": 0.99, "due_date": 0.99,
        "partner_name": 0.99, "registration_no": 0.99,
    },
    "evidence": {
        "invoice_number": "TST-2026-0001", "issue_date": "2026-01-01",
        "due_date": "2026-01-31", "partner_name": "テスト商事株式会社",
        "registration_no": "T1234567890123",
    },
}


class FakeResponse:
    def __init__(self, status_code: int, body):
        self.status_code = status_code
        self._body = body
        self.text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)

    def json(self):
        if isinstance(self._body, BaseException):
            raise self._body
        return self._body


def gemini_ok(payload=None, status=200):
    if status != 200:
        return FakeResponse(status, {"error": {"code": status, "message": "provider error"}})
    return FakeResponse(200, {
        "candidates": [{
            "content": {"parts": [{"text": json.dumps(payload or RAW, ensure_ascii=False)}]},
            "finishReason": "STOP",
        }],
        "usageMetadata": {
            "promptTokenCount": 100, "candidatesTokenCount": 40,
            "totalTokenCount": 140,
        },
    })


def openrouter_ok(payload=None, *, text: str | None = None, status=200):
    if status != 200:
        return FakeResponse(status, {"error": {"code": status, "message": "provider error"}})
    content = text if text is not None else json.dumps(payload or RAW, ensure_ascii=False)
    return FakeResponse(200, {
        "choices": [{
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
    })


def http_error(cls):
    return cls("simulated network failure",
               request=httpx.Request("POST", "https://example.invalid"))


class FakeHTTP:
    def __init__(self, gemini=None, openrouter=None):
        self.handlers = {"gemini": gemini, "openrouter": openrouter}
        self.calls: list[dict] = []

    def __call__(self, url, headers=None, json=None, timeout=None):
        provider = "openrouter" if url == OPENROUTER_ENDPOINT else "gemini"
        self.calls.append({"provider": provider, "url": url, "headers": headers,
                           "json": json, "timeout": timeout})
        handler = self.handlers[provider]
        if handler is None:
            raise AssertionError(f"unexpected {provider} API call")
        if isinstance(handler, BaseException):
            raise handler
        if callable(handler):
            return handler(url, headers, json)
        return handler


def configure(monkeypatch, tmp_path, *, gemini=None, openrouter=None, **changes):
    monkeypatch.setattr(ev, "CACHE_DIR", tmp_path / "llm_cache")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    s = dataclasses.replace(
        ev.settings, llm_mode="live", max_model_calls=10,
        gemini_model="gemini-3.5-flash-lite",
        openrouter_model=DEFAULT_OPENROUTER_MODEL,
    )
    for key, value in changes.items():
        s = dataclasses.replace(s, **{key: value})
    monkeypatch.setattr(ev, "settings", s)
    fake = FakeHTTP(gemini, openrouter)
    monkeypatch.setattr(ev.httpx, "post", fake)
    return fake


@pytest.fixture(autouse=True)
def _reset_stats():
    ev.reset_stats()
    yield
    ev.reset_stats()


def test_gemini_success_does_not_call_openrouter(monkeypatch, tmp_path):
    fake = configure(monkeypatch, tmp_path, gemini=gemini_ok(),
                     openrouter=AssertionError("OpenRouter must not be called"))
    entry = ev.extract_page(b"png-bytes", "image/png", "sha-success", 1)
    assert entry["provider"] == "gemini"
    assert entry["model"] == "gemini-3.5-flash-lite"
    assert entry["response"]["invoice_number"] == "TST-2026-0001"
    assert [c["provider"] for c in fake.calls] == ["gemini"]
    assert ev.STATS["calls"] == 1 and ev.STATS["misses"] == 1
    assert ev.STATS["errors"] == []


def test_gemini_429_falls_back_to_free_openrouter_vision(monkeypatch, tmp_path):
    fake = configure(monkeypatch, tmp_path, gemini=gemini_ok(status=429),
                     openrouter=openrouter_ok())
    entry = ev.extract_page(b"png-bytes", "image/png", "sha-429", 1)
    assert entry["provider"] == "openrouter"
    assert entry["model"] == DEFAULT_OPENROUTER_MODEL
    assert entry["model"].endswith(":free")
    assert entry["fallback_from"] == "gemini"
    assert entry["response"]["total_amount"] == "1,100"
    assert [c["provider"] for c in fake.calls] == ["gemini", "openrouter"]
    assert ev.STATS["calls"] == 2
    assert ev.STATS["errors"][0]["status"] == 429
    sent = fake.calls[1]["json"]
    assert sent["model"] == DEFAULT_OPENROUTER_MODEL
    content = sent["messages"][0]["content"]
    assert content[0]["type"] == "text" and "responseSchema" not in str(sent)
    assert "schema" in content[0]["text"].lower()
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert fake.calls[1]["headers"]["Authorization"] == "Bearer test-openrouter-key"


@pytest.mark.parametrize("gemini_response", [
    500, 502, 503,
    "timeout", "connect",
])
def test_gemini_5xx_and_network_failures_fall_back_once(monkeypatch, tmp_path,
                                                        gemini_response):
    if gemini_response == "timeout":
        handler = http_error(httpx.ReadTimeout)
    elif gemini_response == "connect":
        handler = http_error(httpx.ConnectError)
    else:
        handler = gemini_ok(status=gemini_response)
    fake = configure(monkeypatch, tmp_path, gemini=handler,
                     openrouter=openrouter_ok())
    entry = ev.extract_page(b"png-bytes", "image/png",
                            f"sha-{gemini_response}", 1)
    assert entry["provider"] == "openrouter"
    assert [c["provider"] for c in fake.calls] == ["gemini", "openrouter"]
    assert ev.STATS["calls"] == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_gemini_non_transient_4xx_never_falls_back(monkeypatch, tmp_path, status):
    fake = configure(monkeypatch, tmp_path, gemini=gemini_ok(status=status),
                     openrouter=AssertionError("OpenRouter must not be called"))
    with pytest.raises(ExtractionFailed):
        ev.extract_page(b"png-bytes", "image/png", f"sha-{status}", 1)
    assert [c["provider"] for c in fake.calls] == ["gemini"]
    assert ev.STATS["calls"] == 1
    assert not any((tmp_path / "llm_cache").glob("*.json"))


def test_both_providers_fail_holds_invoice_for_review(monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path, gemini=gemini_ok(status=429),
              openrouter=openrouter_ok(status=503))
    image_path = tmp_path / "scan.jpg"
    Image.new("RGB", (8, 8), "white").save(image_path)
    result = pipeline.analyse_file(image_path)
    assert result["decision"]["state"] == "needs_review"
    assert result["decision"]["auto_post"] is False
    assert result["decision"]["reasons"] == ["extraction_failed"]
    assert result["extraction"]["extraction_method"] == "unavailable"
    assert result["extraction"]["total_amount"] is None
    assert result["decision"]["detail"]["extraction_error"].startswith(
        "gemini failed")


def test_text_pdf_uses_deterministic_parser_without_provider_calls(monkeypatch, tmp_path):
    fake = configure(monkeypatch, tmp_path,
                     gemini=AssertionError("text PDF must not call Gemini"),
                     openrouter=AssertionError("text PDF must not call OpenRouter"))
    doc = pipeline.extract_document(
        ev.ROOT / "take-home" / "invoices" / "invoice_01.pdf")
    assert doc["extraction_method"] == "text_layer"
    assert fake.calls == [] and ev.STATS["calls"] == 0


def test_image_extraction_records_fallback_provider_model_and_replays_from_cache(
        monkeypatch, tmp_path):
    fake = configure(monkeypatch, tmp_path, gemini=gemini_ok(status=429),
                     openrouter=openrouter_ok())
    image_path = tmp_path / "scan.jpg"
    Image.new("RGB", (8, 8), "white").save(image_path)
    doc = pipeline.extract_document(image_path)
    assert doc["extraction_method"] == "vision"
    assert doc["provider"] == "openrouter"
    assert doc["model"] == DEFAULT_OPENROUTER_MODEL
    assert doc["pages"] == [{"page": 1, "provider": "openrouter",
                             "model": DEFAULT_OPENROUTER_MODEL}]
    assert doc["invoice_number"] == "TST-2026-0001"
    assert len(fake.calls) == 2

    # Replay mode reuses the cached fallback response without network or keys.
    ev.reset_stats()
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(ev, "settings", dataclasses.replace(
        ev.settings, llm_mode="replay"))
    monkeypatch.setattr(ev.httpx, "post",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("network")))
    replayed = pipeline.extract_document(image_path)
    assert replayed["provider"] == "openrouter"
    assert replayed["model"] == DEFAULT_OPENROUTER_MODEL
    assert ev.STATS["calls"] == 0
    cache_files = list((tmp_path / "llm_cache").glob("*.json"))
    assert len(cache_files) == 1
    cached = json.loads(cache_files[0].read_text(encoding="utf-8"))
    assert cached["provider"] == "openrouter"
    assert cached["model"] == DEFAULT_OPENROUTER_MODEL


def test_invalid_fallback_json_hold_without_posting(monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path, gemini=gemini_ok(status=429),
              openrouter=openrouter_ok(text="not valid json"))
    image_path = tmp_path / "scan.jpg"
    Image.new("RGB", (8, 8), "white").save(image_path)
    result = pipeline.analyse_file(image_path)
    assert result["decision"]["state"] == "needs_review"
    assert result["decision"]["state"] != "approved"
    assert result["decision"]["auto_post"] is False
    assert ev.STATS["calls"] == 2


def test_invalid_fallback_invoice_data_fails_validation_gate(monkeypatch, tmp_path):
    bad = {
        "invoice_number": "NOT AN INVOICE NUMBER",
        "issue_date": "not-a-date",
        "due_date": "",
        "partner_name": "",
        "registration_no": "",
        "partner_address": "",
        "lines": [],
        "subtotal": "0",
        "tax_amount": "0",
        "total_amount": "999999",
        "tax_breakdown": [],
        "handwritten_annotations": [],
        "notes": [],
        "suspicious_notes": [],
        "confidence": {},
        "evidence": {},
    }
    configure(monkeypatch, tmp_path, gemini=gemini_ok(status=429),
              openrouter=openrouter_ok(payload=bad))
    image_path = tmp_path / "scan.jpg"
    Image.new("RGB", (8, 8), "white").save(image_path)
    monkeypatch.setattr(pipeline, "fetch_partners", lambda: [])
    monkeypatch.setattr(pipeline, "fetch_rates", lambda: [])
    monkeypatch.setattr(pipeline, "registered_invoices", lambda: [])
    result = pipeline.analyse_file(image_path)
    assert result["decision"]["state"] in ("needs_review", "blocked")
    assert result["decision"]["auto_post"] is False


def test_paid_or_invalid_openrouter_model_is_never_selected(monkeypatch, tmp_path):
    assert valid_free_openrouter_model(DEFAULT_OPENROUTER_MODEL) is True
    paid = DEFAULT_OPENROUTER_MODEL.removesuffix(":free")
    assert valid_free_openrouter_model(paid) is False
    fake = configure(monkeypatch, tmp_path, gemini=gemini_ok(status=429),
                     openrouter=AssertionError("paid model must never be called"),
                     openrouter_model=paid)
    with pytest.raises(ExtractionFailed) as excinfo:
        ev.extract_page(b"png-bytes", "image/png", "sha-paid", 1)
    assert "non-free" in str(excinfo.value)
    assert [c["provider"] for c in fake.calls] == ["gemini"]
    assert not any((tmp_path / "llm_cache").glob("*.json"))
