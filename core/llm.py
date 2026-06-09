"""
LLM provider abstraction.

Single point of provider config for the whole bot. Currently backed by
xAI (Grok). Earlier versions used Google Gemini; swapping providers again
should remain a one-file change.

Why a wrapper:
  - Every caller can express intent (JSON mode, temperature, max tokens)
    instead of formatting provider request bodies.
  - Provider parsing lives in one place.
  - Most callers keep soft failure behavior by default. Strict callers such
    as Re-filter can request the actual xAI error with raise_on_error=True.

Models used:
  - DEFAULT_MODEL = "grok-4.3", the current xAI text model used in their
    Responses API examples.
  - REASONING_MODEL is kept as an alias for future tasks. Grok 4.3 supports
    configurable reasoning through the Responses API.
"""
from __future__ import annotations

import json
import re
from typing import Any

import requests


ENDPOINT = "https://api.x.ai/v1/responses"

# Fast classifier / generator. Used by every caller in this codebase.
DEFAULT_MODEL = "grok-4.3"

# Grok 4.3 supports configurable reasoning; callers can pass
# reasoning_effort="low" / "medium" / "high" when they actually need it.
REASONING_MODEL = "grok-4.3"

# Grok occasionally appends a self-rated `\confidence{NN}` tag to outputs.
# We strip it before returning text because callers should not parse around it.
_CONFIDENCE_TAG = re.compile(r"\\confidence\{\d+\}")


def complete(
    prompt: str,
    *,
    api_key: str = None,
    model: str = None,
    temperature: float = 0.7,
    max_tokens: int = None,
    json_mode: bool = False,
    reasoning_effort: str = None,
    timeout: int = 30,
    raise_on_error: bool = False,
) -> str:
    """Send a single-turn prompt, return the response text.

    Args:
        prompt:      user message (system prompt is folded in via "input")
        api_key:     Grok API key; reads config.LLM_API_KEY if None
        model:       defaults to DEFAULT_MODEL
        temperature: 0.0-2.0. Low for classification, ~1.0 for creative.
        max_tokens:  optional cap on response length (maps to xAI's
                     `max_output_tokens`). None = provider default.
        json_mode:   if True, request JSON through xAI Responses
                     `text.format`.
        reasoning_effort:
                     optional xAI Responses reasoning effort, e.g. "none",
                     "low", "medium", "high".
        timeout:     request timeout in seconds.
        raise_on_error:
                     if True, raise RuntimeError with a redacted provider
                     or network error instead of returning "".

    Returns:
        Cleaned response text, or "" on error unless raise_on_error=True.
    """
    if not prompt:
        return ""

    if api_key is None:
        try:
            from config import LLM_API_KEY
            api_key = LLM_API_KEY
        except Exception:
            api_key = ""

    if not api_key:
        return _fail("Grok API key is missing.", raise_on_error)

    payload: dict[str, Any] = {
        "model": model or DEFAULT_MODEL,
        "input": [{"role": "user", "content": prompt}],
        "store": False,
    }
    if temperature is not None:
        payload["temperature"] = float(temperature)
    if max_tokens:
        payload["max_output_tokens"] = int(max_tokens)
    if json_mode:
        # xAI Responses API uses text.format for structured output.
        # response_format is only valid on /v1/chat/completions.
        payload["text"] = {"format": {"type": "json_object"}}
    if reasoning_effort:
        payload["reasoning"] = {"effort": str(reasoning_effort)}

    try:
        resp = requests.post(
            ENDPOINT,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=timeout,
        )
        resp.raise_for_status()
    except requests.HTTPError as e:
        status = getattr(e.response, "status_code", None) or resp.status_code
        detail = _response_error_detail(e.response or resp)
        return _fail(f"xAI API error {status}: {detail}", raise_on_error)
    except requests.RequestException as e:
        return _fail(f"xAI request failed: {e}", raise_on_error)

    try:
        data = resp.json()
    except ValueError as e:
        return _fail(f"xAI returned non-JSON response: {e}", raise_on_error)

    text = _extract_text(data)
    if not text and raise_on_error:
        raise RuntimeError(
            "xAI returned no text in response. "
            f"Top-level keys: {_top_level_keys(data)}"
        )
    return text


def _fail(message: str, raise_on_error: bool) -> str:
    if raise_on_error:
        raise RuntimeError(message)
    return ""


def _response_error_detail(resp: requests.Response) -> str:
    if resp is None:
        return "no response body"

    try:
        data = resp.json()
    except ValueError:
        return _shorten(resp.text)

    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            parts = []
            for key in ("message", "type", "code"):
                val = err.get(key)
                if val:
                    parts.append(f"{key}={val}")
            if parts:
                return _shorten("; ".join(parts))
        if isinstance(err, str) and err:
            return _shorten(err)
        for key in ("message", "detail", "type", "code"):
            val = data.get(key)
            if val:
                return _shorten(str(val))

    return _shorten(json.dumps(data, ensure_ascii=False))


def _shorten(text: str, limit: int = 500) -> str:
    text = (text or "").strip()
    if not text:
        return "empty response body"
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def _top_level_keys(data: Any) -> str:
    if isinstance(data, dict):
        return ", ".join(str(k) for k in data.keys()) or "(none)"
    return type(data).__name__


def _clean_text(text: str) -> str:
    return _CONFIDENCE_TAG.sub("", text or "").strip()


def _extract_text(data: dict) -> str:
    """Extract text from xAI Responses API or chat-completion shaped data."""
    if not isinstance(data, dict):
        return ""

    direct = _clean_text(data.get("output_text", ""))
    if direct:
        return direct

    for item in data.get("output", []):
        if item.get("type") != "message":
            continue
        for c in item.get("content", []):
            text = c.get("text")
            if text:
                cleaned = _clean_text(text)
                if cleaned:
                    return cleaned

    # Defensive fallback for OpenAI-compatible chat-completion shaped
    # responses. We do not call that endpoint here, but this keeps the parser
    # useful if a compatibility layer returns the legacy shape.
    try:
        choices = data.get("choices") or []
        for choice in choices:
            msg = choice.get("message") or {}
            content = msg.get("content")
            if isinstance(content, str):
                cleaned = _clean_text(content)
                if cleaned:
                    return cleaned
            if isinstance(content, list):
                for part in content:
                    cleaned = _clean_text(part.get("text", ""))
                    if cleaned:
                        return cleaned
    except Exception:
        pass
    return ""
