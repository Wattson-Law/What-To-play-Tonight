"""Tiny OpenAI-compatible chat client shared by the KOOK intent parser and the snapshot builder.

Provider selection:
* ``LLM_API_KEY`` + ``LLM_BASE_URL`` -> that provider (``LLM_MODEL`` optional).
* otherwise ``GITHUB_TOKEN`` -> GitHub Models (free inside Actions with ``permissions: models: read``).
* otherwise a bare ``LLM_API_KEY`` is tried against GitHub Models (e.g. a PAT).

Empty secrets arrive in Actions as empty strings, so every variable is stripped
before use. Failures return None and leave a one-line reason in ``last_error``.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None

GITHUB_MODELS_URL = "https://models.github.ai/inference"
GITHUB_DEFAULT_MODEL = "openai/gpt-4o-mini"
last_error: str = ""


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def config() -> dict[str, Any] | None:
    key, base, model = _env("LLM_API_KEY"), _env("LLM_BASE_URL").rstrip("/"), _env("LLM_MODEL")
    if key and base:
        github = "models.github.ai" in base
        default = GITHUB_DEFAULT_MODEL if github else "gpt-4o-mini"
        return {"api_key": key, "base_url": base, "model": model or default, "github": github}
    token = _env("GITHUB_TOKEN") or key
    if not token:
        return None
    # GitHub Models wants publisher-qualified ids ("openai/gpt-4o-mini").
    gh_model = model if "/" in model else GITHUB_DEFAULT_MODEL
    return {"api_key": token, "base_url": GITHUB_MODELS_URL, "model": gh_model, "github": True}


def _extract_json(content: str) -> Any:
    text = content.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise
        return json.loads(m.group(0))


def chat_json(system: str, user: str, *, max_tokens: int = 400, timeout: float = 20.0, temperature: float = 0.0) -> Any:
    """Send one chat turn and parse the reply as JSON. Returns None on any failure."""
    global last_error
    cfg = config()
    if cfg is None or httpx is None:
        last_error = "no LLM credentials configured"
        return None
    headers = {"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"}
    if cfg["github"]:
        headers.update({"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
    body = {
        "model": cfg["model"],
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(f"{cfg['base_url']}/chat/completions", headers=headers, json=body)
        if resp.status_code != 200:
            last_error = f"HTTP {resp.status_code} from {cfg['base_url']} ({cfg['model']}): {resp.text[:200]}"
            return None
        choice = resp.json()["choices"][0]
        content = choice["message"]["content"] or ""
        try:
            return _extract_json(content)
        except ValueError:
            reason = choice.get("finish_reason")
            last_error = f"unparseable JSON (finish_reason={reason}): {content[:120]!r}"
            return None
    except Exception as exc:
        last_error = f"{type(exc).__name__}: {exc}"
        return None
