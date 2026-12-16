"""LLM provider transport for vision extraction.

Configuration and network calls live here; invoice validation, reconciliation
and posting rules stay in the pipeline/state modules. Gemini is primary and
OpenRouter is a single, controlled fallback only for transient failures.

Verified free vision model (checked against OpenRouter's public model listings,
15 Dec 2026): ``google/gemma-4-31b-it:free`` accepts image + text input and has
zero prompt/output token price. Only model IDs ending in ``:free`` are accepted
so a paid model can never be selected silently.
"""
from __future__ import annotations

import base64
import json
import os

import httpx

GEMINI_ENDPOINT = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)
OPENROUTER_ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_OPENROUTER_MODEL = "google/gemma-4-31b-it:free"


class ProviderError(RuntimeError):
    """A provider request failed. ``fallback_eligible`` is true only for 429,
    5xx, connection failures, timeouts and temporary unavailability."""

    def __init__(self, message: str, *, provider: str, model: str | None = None,
                 status: int | None = None, fallback_eligible: bool = False,
                 body: str | None = None) -> None:
        super().__init__(message)
        self.provider = provider
        self.model = model
        self.status = status
        self.fallback_eligible = fallback_eligible
        self.body = body


class ExtractionFailed(ProviderError):
    """Extraction could not produce a validated document; hold for review."""


def valid_free_openrouter_model(model: str | None) -> bool:
    """Only explicitly free OpenRouter routes are allowed (ID ends in :free)."""
    return (isinstance(model, str) and model.strip() == model and bool(model)
            and model.endswith(":free") and len(model) > len(":free"))


def _strip_json_text(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.removeprefix("```json").removeprefix("```")
        text = text.removesuffix("```")
    return text.strip()


def _parse_json_response(text, *, provider: str, model: str) -> dict:
    if not isinstance(text, str):
        raise ProviderError(f"{provider} returned no text content", provider=provider,
                            model=model)
    try:
        parsed = json.loads(_strip_json_text(text))
    except (TypeError, ValueError) as exc:
        raise ProviderError(f"{provider} returned invalid JSON: {exc}",
                            provider=provider, model=model) from exc
    if not isinstance(parsed, dict):
        raise ProviderError(f"{provider} returned non-object JSON", provider=provider,
                            model=model)
    return parsed


def _http_post(url: str, *, headers: dict, json_body: dict, provider: str,
               model: str) -> httpx.Response:
    try:
        return httpx.post(url, headers=headers, json=json_body, timeout=120)
    except (httpx.TimeoutException, httpx.RequestError) as exc:
        raise ProviderError(
            f"{provider} request failed or timed out: {type(exc).__name__}: {exc}",
            provider=provider, model=model, fallback_eligible=True,
        ) from exc


def _raise_for_status(response: httpx.Response, *, provider: str, model: str) -> None:
    status = response.status_code
    if status == 200:
        return
    body = response.text[:400]
    # Only transient provider conditions are fallback-eligible. 400/401/403/404
    # and other deterministic client errors are not.
    transient = status == 429 or 500 <= status <= 599
    raise ProviderError(
        f"{provider} returned HTTP {status}: {body}",
        provider=provider, model=model, status=status,
        fallback_eligible=transient, body=body,
    )


def call_gemini(model: str, prompt: str, schema: dict, image_bytes: bytes,
                mime: str) -> dict:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise ProviderError("GEMINI_API_KEY is not configured", provider="gemini",
                            model=model)
    body = {
        "contents": [{"parts": [
            {"text": prompt},
            {"inline_data": {
                "mime_type": mime,
                "data": base64.b64encode(image_bytes).decode(),
            }},
        ]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": schema,
        },
    }
    r = _http_post(GEMINI_ENDPOINT.format(model=model),
                   headers={"x-goog-api-key": api_key}, json_body=body,
                   provider="gemini", model=model)
    _raise_for_status(r, provider="gemini", model=model)
    try:
        payload = r.json()
        text = payload["candidates"][0]["content"]["parts"][0]["text"]
        finish_reason = payload["candidates"][0].get("finishReason")
        usage = payload.get("usageMetadata", {}) or {}
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ProviderError(f"gemini returned a malformed response: {exc}",
                            provider="gemini", model=model) from exc
    response = _parse_json_response(text, provider="gemini", model=model)
    return {
        "provider": "gemini", "model": model, "response": response,
        "finish_reason": finish_reason,
        "usage": {
            "prompt_tokens": usage.get("promptTokenCount"),
            "output_tokens": usage.get("candidatesTokenCount"),
            "thought_tokens": usage.get("thoughtsTokenCount", 0),
            "image_tokens": next(
                (d.get("tokenCount") for d in usage.get("promptTokensDetails", [])
                 if d.get("modality") == "IMAGE"), None),
            "total_tokens": usage.get("totalTokenCount"),
        },
    }


def call_openrouter(model: str, prompt: str, schema: dict, image_bytes: bytes,
                    mime: str) -> dict:
    if not valid_free_openrouter_model(model):
        raise ProviderError(
            f"refusing non-free or invalid OpenRouter model {model!r}; "
            f"model id must end in ':free'",
            provider="openrouter", model=model,
        )
    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        raise ProviderError("OPENROUTER_API_KEY is not configured",
                            provider="openrouter", model=model)
    schema_text = json.dumps(schema, ensure_ascii=False)
    body = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": (
                f"{prompt}\n\nReturn ONLY one JSON object matching this schema "
                f"(no markdown, no commentary):\n{schema_text}"
            )},
            {"type": "image_url", "image_url": {
                "url": f"data:{mime};base64,{base64.b64encode(image_bytes).decode()}",
            }},
        ]}],
        "temperature": 0,
    }
    r = _http_post(OPENROUTER_ENDPOINT,
                   headers={"Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/json"},
                   json_body=body, provider="openrouter", model=model)
    _raise_for_status(r, provider="openrouter", model=model)
    try:
        payload = r.json()
        choice = payload["choices"][0]
        message = choice["message"]
        text = message["content"]
        if isinstance(text, list):
            text = "".join(p.get("text", "") if isinstance(p, dict) else str(p)
                           for p in text)
        finish_reason = choice.get("finish_reason")
        usage = payload.get("usage", {}) or {}
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ProviderError(f"openrouter returned a malformed response: {exc}",
                            provider="openrouter", model=model) from exc
    response = _parse_json_response(text, provider="openrouter", model=model)
    return {
        "provider": "openrouter", "model": model, "response": response,
        "finish_reason": finish_reason,
        "usage": {
            "prompt_tokens": usage.get("prompt_tokens"),
            "output_tokens": usage.get("completion_tokens"),
            "thought_tokens": usage.get("reasoning_tokens", 0) or 0,
            "image_tokens": None,
            "total_tokens": usage.get("total_tokens"),
        },
    }
