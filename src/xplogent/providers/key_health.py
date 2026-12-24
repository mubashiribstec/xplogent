"""Keys a provider has refused since this server started, so the checks don't call them fine.

Only a hash of the refused key is kept, in memory: a new key is a new chance, and any success
clears the mark.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any

KEY_ENV = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "gemini": "GEMINI_API_KEY",
           "openrouter": "OPENROUTER_API_KEY", "vercel": "AI_GATEWAY_API_KEY"}
_refused: dict[str, str] = {}


def _mark(key: str) -> str:
    return hashlib.sha256(key.strip().encode()).hexdigest()


def note_failure(exc: BaseException, spec: str) -> None:
    """A request to ``spec`` (provider:model) failed: remember it when the key was refused."""
    from xplogent.providers.diagnose import diagnose

    env = KEY_ENV.get(spec.partition(":")[0], "")
    key = os.environ.get(env, "") if env else ""
    if key and diagnose(exc, spec)["code"] == "bad_key":
        _refused[env] = _mark(key)


def note_success(spec: str) -> None:
    _refused.pop(KEY_ENV.get(spec.partition(":")[0], ""), None)


def refused(env_name: str, env: dict[str, Any] | None = None) -> bool:
    """True when the key now saved under ``env_name`` is the one the provider refused."""
    key = str((os.environ if env is None else env).get(env_name) or "")
    return bool(key) and _refused.get(env_name) == _mark(key)
