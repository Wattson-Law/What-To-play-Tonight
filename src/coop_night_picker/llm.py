"""Tiny OpenAI-compatible chat client shared by the KOOK intent parser and the snapshot builder.

Configure any OpenAI-compatible provider with ``LLM_API_KEY`` and ``LLM_BASE_URL`` (its
base URL, with or without the trailing ``/chat/completions``), plus ``LLM_MODEL`` for
anything that does not serve ``gpt-4o-mini``. Without a key and a base URL every call
returns None and callers fall back: the bot asks a follow-up question, the snapshot keeps
English-only descriptions.

The README recommends Zhipu's free ``glm-4.7-flash`` (``https://open.bigmodel.cn/api/paas/v4``).
GLM-4.7 and later think before answering unless the request turns it off, and thinking can
use up the bot's 150-token, 10-second budget and leave an empty reply. Neither caller needs
it, so requests to Zhipu's hosts (bigmodel.cn, z.ai) send ``"thinking": {"type": "disabled"}``.

GitHub Models used to be the zero-config default inside Actions (``GITHUB_TOKEN``). It was
retired on 2026-07-30 and its host now answers every request with a plain-text "OK", which
showed up as a JSONDecodeError in the build log, so it is no longer tried.

Empty secrets arrive in Actions as empty strings, so every variable is stripped before use.
Failures return None and leave a one-line reason in ``last_error``.
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any
from urllib.parse import urlsplit

try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None

DEFAULT_MODEL = "gpt-4o-mini"
NOT_CONFIGURED = "no LLM configured (set LLM_API_KEY and LLM_BASE_URL)"
# Hosts whose models think by default and accept {"thinking": {"type": "disabled"}}
# (docs.bigmodel.cn, 思考模式; Z.ai is Zhipu's international site).
NO_THINKING_HOSTS = ("bigmodel.cn", "z.ai")
# Worth another try: rate limits and overload (Zhipu's free model answers 429, code 1305,
# "该模型当前访问量过大" when busy) and server errors. Anything else is final.
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
last_error: str = ""


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def config() -> dict[str, Any] | None:
    """The configured provider, or None when LLM_API_KEY or LLM_BASE_URL is missing."""
    key, base, model = _env("LLM_API_KEY"), _env("LLM_BASE_URL").rstrip("/"), _env("LLM_MODEL")
    if not key or not base:
        return None
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    return {"api_key": key, "base_url": base, "model": model or DEFAULT_MODEL}


def _extra_body(base_url: str) -> dict[str, Any]:
    """Provider-specific request fields: turn thinking off where the host supports that."""
    host = (urlsplit(base_url).hostname or "").lower()
    if any(host == h or host.endswith("." + h) for h in NO_THINKING_HOSTS):
        return {"thinking": {"type": "disabled"}}
    return {}


def _extract_json(content: str) -> Any:
    # Some reasoning models inline their thinking as <think>...</think> before the answer.
    text = re.sub(r"<think>.*?</think>", "", content, flags=re.I | re.S).strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise
        return json.loads(m.group(0))


def chat_json(
    system: str,
    user: str,
    *,
    max_tokens: int = 400,
    timeout: float = 20.0,
    temperature: float = 0.0,
    retries: int = 0,
    retry_wait: float = 20.0,
) -> Any:
    """Send one chat turn and parse the reply as JSON. Returns None on any failure.

    ``retries`` extra attempts follow a retryable failure (network error, 429, 5xx), waiting
    ``retry_wait`` seconds, then twice that, and so on. The default of 0 suits the bot, which
    must answer within seconds; the snapshot build can afford to wait.
    """
    global last_error
    cfg = config()
    if cfg is None or httpx is None:
        last_error = NOT_CONFIGURED
        return None
    headers = {"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"}
    body = {
        "model": cfg["model"],
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": temperature,
        "max_tokens": max_tokens,
        **_extra_body(cfg["base_url"]),
    }
    where = f"{cfg['base_url']} ({cfg['model']})"
    for attempt in range(max(0, int(retries)) + 1):
        if attempt:
            time.sleep(retry_wait * attempt)
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.post(f"{cfg['base_url']}/chat/completions", headers=headers, json=body)
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            continue
        if resp.status_code not in RETRYABLE_STATUS:
            break
        last_error = f"HTTP {resp.status_code} from {where}: {resp.text[:200]}"
    else:
        if attempt:
            last_error = f"{last_error} (after {attempt + 1} attempts)"
        return None
    if resp.status_code != 200:
        last_error = f"HTTP {resp.status_code} from {where}: {resp.text[:200]}"
        return None
    try:
        choice = resp.json()["choices"][0]
        content = choice["message"]["content"] or ""
    except (ValueError, KeyError, IndexError, TypeError):
        # A 200 that is not a chat completion means a wrong or retired endpoint, not a bad model reply.
        kind = resp.headers.get("content-type", "?")
        last_error = f"HTTP 200 from {where} is not a chat completion ({kind}): {resp.text[:120]!r}"
        return None
    try:
        return _extract_json(content)
    except ValueError:
        reason = choice.get("finish_reason")
        last_error = f"unparseable JSON (finish_reason={reason}): {content[:120]!r}"
        return None
