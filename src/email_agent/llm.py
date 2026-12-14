"""LLM wrapper for gpt-oss-120b over an OpenAI-compatible API, with validated JSON output."""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Type, TypeVar

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ValidationError

from .config import Settings

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


def build_llm(settings: Settings) -> BaseChatModel:
    from langchain_openai import ChatOpenAI

    settings.validate_llm()
    kwargs: dict = dict(
        model=settings.llm_model,
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        temperature=0,          # deterministic decisions
        max_retries=1,          # 429s are handled by _invoke (waits as long as the provider asks)
        timeout=120,
    )
    if settings.llm_reasoning_effort:
        kwargs["reasoning_effort"] = settings.llm_reasoning_effort
    if settings.llm_json_mode:
        kwargs["model_kwargs"] = {"response_format": {"type": "json_object"}}
    return ChatOpenAI(**kwargs)


def build_text_llm(settings: Settings) -> BaseChatModel:
    """Same model without JSON mode (for free-text answers)."""
    from langchain_openai import ChatOpenAI

    settings.validate_llm()
    kwargs: dict = dict(model=settings.llm_model, base_url=settings.llm_base_url,
                        api_key=settings.llm_api_key, temperature=0, max_retries=1, timeout=120)
    if settings.llm_reasoning_effort:
        kwargs["reasoning_effort"] = settings.llm_reasoning_effort
    return ChatOpenAI(**kwargs)


# ---------------- rate-limit handling ----------------
# Free tiers (e.g. Groq: 8,000 tokens/minute) answer HTTP 429. We wait the time the provider asks for
# and retry, and pause all worker threads together so they don't keep hitting the limit.
_pause_until = 0.0
_pause_lock = threading.Lock()
MAX_RATE_LIMIT_RETRIES = 10
# callables notified with the wait in seconds whenever we pause for a rate limit (used by the web UI)
rate_limit_listeners: list = []


def _is_rate_limit(e: Exception) -> bool:
    return (getattr(e, "status_code", None) == 429 or type(e).__name__ == "RateLimitError"
            or "429" in str(e)[:200] or "rate limit" in str(e).lower())


def _retry_after_seconds(e: Exception, attempt: int) -> float:
    m = re.search(r"try again in (?:(\d+)m)?([\d.]+)(ms|s)", str(e))
    if m:
        secs = float(m.group(2)) / (1000 if m.group(3) == "ms" else 1) + 60 * int(m.group(1) or 0)
        return min(secs + 1.0, 120)
    return min(5 * 2 ** attempt, 60)


def _invoke(llm: BaseChatModel, messages):
    global _pause_until
    for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
        wait = _pause_until - time.time()
        if wait > 0:
            time.sleep(wait)
        try:
            return llm.invoke(messages)
        except Exception as e:
            if not _is_rate_limit(e) or attempt == MAX_RATE_LIMIT_RETRIES:
                raise
            delay = _retry_after_seconds(e, attempt)
            with _pause_lock:
                _pause_until = max(_pause_until, time.time() + delay)
            for listener in list(rate_limit_listeners):
                try:
                    listener(delay)
                except Exception:
                    pass
            log.info("Rate limit reached - waiting %.0fs before retrying (attempt %d/%d)",
                     delay, attempt + 1, MAX_RATE_LIMIT_RETRIES)


def _extract_json(text: str) -> str:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        return text[start:end + 1]
    return text


def _content_text(msg) -> str:
    content = msg.content
    if isinstance(content, list):  # some providers return content blocks
        return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return str(content)


def invoke_json(llm: BaseChatModel, system: str, user: str, schema: Type[T], retries: int = 2) -> T:
    """Call the model and parse/validate its JSON answer against `schema`. Retries with the error."""
    schema_json = json.dumps(schema.model_json_schema(), indent=None)
    sys_msg = SystemMessage(content=f"{system}\n\nRespond with ONLY one JSON object matching this JSON schema:\n{schema_json}")
    messages = [sys_msg, HumanMessage(content=user)]
    last_err = None
    for attempt in range(retries + 1):
        raw = _content_text(_invoke(llm, messages))
        try:
            return schema.model_validate(json.loads(_extract_json(raw)))
        except (json.JSONDecodeError, ValidationError) as e:
            last_err = e
            log.warning("Invalid JSON from model (attempt %d): %s", attempt + 1, e)
            messages = [sys_msg, HumanMessage(content=user),
                        HumanMessage(content=f"Your previous answer was invalid: {e}. Return ONLY valid JSON for the schema.")]
    raise ValueError(f"Model did not return valid JSON after {retries + 1} attempts: {last_err}")


def invoke_text(llm: BaseChatModel, system: str, user: str) -> str:
    return _content_text(_invoke(llm, [SystemMessage(content=system), HumanMessage(content=user)])).strip()
