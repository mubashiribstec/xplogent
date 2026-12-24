"""Phone-agent readiness: what is still missing before calls can work.

Pure functions over the ``voip`` config + environment, so the Calls view can show a
checklist (and tests can cover every case) without touching the network.
"""

from __future__ import annotations

import ipaddress
import os
from typing import Any
from urllib.parse import urlparse

from xplogent.providers import key_health

LOCAL_TTS_HINTS = ("kokoro", "localhost", "127.0.0.1")
_PROVIDER_KEYS = key_health.KEY_ENV


def public_url_problem(url: str) -> str:
    """Why Telnyx can't reach ``url`` ("" when it looks reachable)."""
    if not url:
        return "not set: enter the public https:// address of this server"
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return ("Telnyx needs https://: set up HTTPS with a domain "
                "(xplogent-docker https your.domain.com)")
    host = parsed.hostname or ""
    if host in ("localhost",) or host.endswith(".local"):
        return "this is a local name; Telnyx needs a public domain"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return ""  # a domain name: fine
    if ip.is_private or ip.is_loopback or ip.is_link_local:
        return "this is a private IP; Telnyx needs a public domain with HTTPS"
    return "use a domain name: HTTPS certificates are issued for domains, not IPs"


_LOCAL_OLLAMA = ("localhost", "127.0.0.1", "::1", "ollama", "host.docker.internal")


def has_gpu() -> bool:
    """An NVIDIA GPU visible to this server (device node or driver tool)."""
    import shutil

    return os.path.exists("/dev/nvidia0") or shutil.which("nvidia-smi") is not None


def slow_model_problem(call_model: str, *, gpu: bool | None = None, ollama_host: str | None = None) -> str:
    """Why the call model will likely answer too slowly ("" when it looks fine): an
    Ollama model on this very server when it has no GPU (a 4-core CPU needs several
    seconds per reply; callers hang up)."""
    provider, _, model = call_model.partition(":")
    if provider != "ollama":
        return ""                                        # a hosted model
    if provider == "ollama":
        if ollama_host is None:
            from xplogent.providers.ollama import ollama_server, split_server

            try:                                         # a named server can still be this machine
                ollama_host = ollama_server(split_server(model)[1])[0]
            except Exception:  # noqa: BLE001
                ollama_host = "http://remote.invalid"
        if (urlparse(ollama_host or "http://localhost").hostname or "") not in _LOCAL_OLLAMA:
            return ""                                    # Ollama on another machine
    if has_gpu() if gpu is None else gpu:
        return ""
    cores = os.cpu_count() or 0
    return (f"{call_model} runs on this server's CPU{f' ({cores} cores)' if cores else ''} with no GPU: "
            "replies will be slow on calls. Pick a free OpenRouter model or your GPU Ollama server "
            "under Calls → Model for calls (and set a backup model in Settings)")


# Models the provider has shut down: every request 404s.
_RETIRED = (("gemini:gemini-1.", "Gemini 1.x"), ("gemini:gemini-2.0", "Gemini 2.0"), ("gemini:gemini-pro", "Gemini Pro 1.0"))


def retired_model(spec: str) -> str:
    """Why ``spec`` can't work any more ("" when it may): Google shut down Gemini 1.x
    and 2.0 (2.0 on 1 June 2026); 2.5 still answers only keys that used it before."""
    for prefix, name in _RETIRED:
        if spec.startswith(prefix):
            return (f"{spec}: Google has shut down {name}, so every request fails (404). "
                    "Pick gemini:gemini-3.6-flash or another model")
    return ""


def _key(env: dict[str, str], name: str) -> bool:
    return bool(env.get(name, "").strip())


def speech_status(v: dict[str, Any], env: dict[str, str]) -> tuple[bool, str]:
    stt = v.get("stt") or {}
    tts = v.get("tts") or {}
    problems = []
    stt_kind = str(stt.get("provider", "whisper-local"))
    if stt_kind == "whisper-local":
        import importlib.util

        if importlib.util.find_spec("faster_whisper") is None:
            problems.append("built-in speech-to-text needs faster-whisper: pip install 'xplogent[voip]'")
    elif stt_kind in ("deepgram", "cartesia"):
        env_name = f"{stt_kind.upper()}_API_KEY"
        if not _key(env, env_name):
            problems.append(f"speech-to-text uses {stt_kind.title()} but {env_name} is not set (Speech card)")
    else:
        if not stt.get("base_url") and not _key(env, str(stt.get("api_key_env", "OPENAI_API_KEY"))):
            problems.append("speech-to-text needs a URL or an OpenAI key")
        elif not stt.get("base_url") and key_health.refused(str(stt.get("api_key_env", "OPENAI_API_KEY")), env):
            problems.append("speech-to-text uses OpenAI, which refused the key: paste a new one in Settings")
    tts_kind = str(tts.get("provider") or "openai")
    base = str(tts.get("base_url") or "https://api.openai.com/v1")
    if tts_kind in ("elevenlabs", "cartesia", "deepgram"):
        env_name = f"{tts_kind.upper()}_API_KEY"
        if not _key(env, env_name):
            problems.append(f"text-to-speech uses {tts_kind.title()} but {env_name} is not set (Speech card)")
        if tts_kind != "deepgram" and not str(tts.get("voice") or "").strip():   # Deepgram has a default
            problems.append(f"pick a {tts_kind.title()} voice in the Speech card")
    elif "api.openai.com" in base and not _key(env, str(tts.get("api_key_env", "OPENAI_API_KEY"))):
        problems.append("text-to-speech uses OpenAI but no OpenAI key is set: "
                        "choose 'Local on this server' in Speech")
    elif "api.openai.com" in base and key_health.refused(str(tts.get("api_key_env", "OPENAI_API_KEY")), env):
        problems.append("text-to-speech uses OpenAI, which refused the key: paste a new one in Settings, "
                        "or choose 'Local on this server' in Speech")
    detail = (tts_kind if tts_kind in ("elevenlabs", "cartesia", "deepgram")
              else "local" if any(h in base for h in LOCAL_TTS_HINTS) else base)
    if stt_kind in ("deepgram", "cartesia"):
        name = stt_kind.title()
        detail += f" · {name} streaming" if stt.get("streaming", True) else f" · {name}"
    return (not problems), "; ".join(problems) or detail


def _capacity(add, id_: str, label: str, st: dict[str, Any]) -> None:
    """Warn before a SIP line fills up (the next caller gets "busy"), and when it did."""
    if not st.get("running") or not st.get("max_calls"):
        return
    calls, cap, busy = int(st.get("calls") or 0), int(st["max_calls"]), int(st.get("busy_24h") or 0)
    if busy:
        add(id_, label, False,
            f"{busy} caller{'s' if busy != 1 else ''} got busy in the last 24 h (line full at "
            f"{cap} calls): raise max_calls or give the extension a busy fallback in FreePBX",
            required=False)
    elif calls >= max(1, cap - 1):
        add(id_, label, False, f"{calls} of {cap} calls in use: the next callers may get busy",
            required=False)
    else:
        add(id_, label, True, f"{calls} of {cap} calls in use", required=False)


def checklist(v: dict[str, Any], model: str, env: dict[str, str] | None = None,
              sip_status: dict[str, Any] | None = None,
              sip_extension_status: dict[str, Any] | None = None, *,
              gpu: bool | None = None, ollama_host: str | None = None) -> list[dict]:
    """Ordered readiness items: ``{id, label, ok, detail, required}``.

    Which telephony items appear depends on ``voip.telephony``: ``telnyx`` (Voice API,
    needs a public HTTPS address), ``sip`` (built-in SIP trunk client), ``both``, or
    ``extension`` (only the PBX extension: internal calls and testing, no carrier).
    """
    env = dict(os.environ) if env is None else env
    items: list[dict] = []
    mode = str(v.get("telephony") or "telnyx")

    def add(id_: str, label: str, ok: bool, detail: str = "", required: bool = True) -> None:
        items.append({"id": id_, "label": label, "ok": bool(ok), "detail": detail,
                      "required": required})

    if mode in ("telnyx", "both"):
        url_problem = public_url_problem(str(v.get("public_url", "")))
        add("public_url", "Public HTTPS address", not url_problem, url_problem or str(v.get("public_url")))
        secret = str(v.get("webhook_secret") or "")
        add("webhook_secret", "Webhook secret", len(secret) >= 16,
            "" if len(secret) >= 16 else ("click 'Generate webhook secret'" if not secret else
                                          "too short to be safe: click 'Regenerate webhook secret'"))
        add("telnyx_signature", "Telnyx webhook signature check", bool(v.get("telnyx_public_key")),
            "on" if v.get("telnyx_public_key") else
            "paste your Telnyx public key in the Telnyx card: until then Telnyx webhooks are refused")
        key_env = str(v.get("api_key_env", "TELNYX_API_KEY"))
        add("telnyx_key", "Telnyx API key", _key(env, key_env),
            "" if _key(env, key_env) else "paste your Telnyx API v2 key")
        add("connection_id", "Telnyx Voice API application ID", bool(v.get("connection_id")),
            "" if v.get("connection_id") else "needed for outbound calls and the Telnyx test",
            required=False)
    if mode in ("sip", "both"):
        sip = v.get("sip") or {}
        configured = bool(sip.get("server") and sip.get("username"))
        add("sip_account", "SIP trunk account", configured and _key(env, "SIP_PASSWORD"),
            "" if configured and _key(env, "SIP_PASSWORD") else
            "enter the SIP server, username and password under Telephony")
        st = sip_status or {}
        if sip.get("register", True):
            add("sip_registered", "SIP registration", bool(st.get("registered")),
                "registered" if st.get("registered") else (st.get("error") or "not registered yet"))
        _capacity(add, "sip_capacity", "SIP trunk capacity", st)
    ext = v.get("sip_extension") or {}
    if mode == "extension" and not ext.get("enabled"):
        # Extension-only mode: the extension IS the phone line, so it must be on.
        add("sip_extension_account", "PBX extension account", False,
            "this mode uses only the PBX extension: switch it on in the PBX extension card and fill it in")
    if ext.get("enabled"):
        configured = bool(ext.get("server") and ext.get("username"))
        add("sip_extension_account", "PBX extension account",
            configured and _key(env, "SIP_EXTENSION_PASSWORD"),
            "" if configured and _key(env, "SIP_EXTENSION_PASSWORD") else
            "enter the PBX address, extension number and password in the PBX extension card")
        if ext.get("register", True):
            st = sip_extension_status or {}
            add("sip_extension_registered", "PBX extension registration", bool(st.get("registered")),
                "registered" if st.get("registered") else (st.get("error") or "not registered yet"))
        _capacity(add, "sip_extension_capacity", "PBX extension capacity", sip_extension_status or {})
    if str(v.get("mode") or "cascaded") == "voice_agent":
        va = v.get("voice_agent") or {}
        ok = _key(env, "DEEPGRAM_API_KEY")
        from xplogent.voip.voice_agent import (
            chosen_voice,
            voice_key_env,
            voice_label,
            voice_provider_of,
        )

        problem = ("Voice Agent mode needs a Deepgram key (Speech card); calls fall back to the "
                   "standard mode without it") if not ok else ""
        need = voice_key_env(va)
        if ok and need and not (_key(env, need) and chosen_voice(va).strip()):
            ok, problem = False, (f"the Voice Agent's {voice_provider_of(va)} voice needs {need} and a "
                                  "voice (Speech card)")
        think = va.get("think") or {}
        add("voice_agent", "Deepgram Voice Agent", ok, problem or
            f"{think.get('provider') or 'open_ai'}:{think.get('model') or 'gpt-4o-mini'} · {voice_label(va)}")
    if str(v.get("mode") or "cascaded") == "realtime":
        ok = _key(env, "OPENAI_API_KEY")
        add("realtime", "Realtime voice (OpenAI)", ok,
            str((v.get("realtime") or {}).get("model") or "gpt-realtime") if ok
            else "realtime mode needs an OpenAI key (Settings); calls fall back to the normal mode without it")
    call_model = str(v.get("model") or model)
    provider = call_model.split(":", 1)[0]
    needs = _PROVIDER_KEYS.get(provider)
    model_ok = not needs or _key(env, needs)
    retired = retired_model(call_model)
    bad_key = bool(needs) and key_health.refused(needs, env)
    add("model", "Model for calls", model_ok and not retired and not bad_key,
        retired or (f"{provider} refused {needs}: paste a new key in Settings, then press Test" if bad_key else "")
        or (call_model if model_ok else f"{call_model} needs {needs}: add it in Settings or pick an Ollama model"))
    company = str(v.get("company") or "").strip()
    placeholder = company.lower() in ("", "our company")
    add("company", "Company name", not placeholder,
        "still the placeholder: callers hear \"our company\"; set it in Calls → Setup or Branding"
        if placeholder else company, required=False)
    if slow := slow_model_problem(call_model, gpu=gpu, ollama_host=ollama_host):
        add("model_speed", "Call model speed", False, slow, required=False)
    ok, detail = speech_status(v, env)
    add("speech", "Speech (listen + speak)", ok, detail)
    rec_on = bool((v.get("recording") or {}).get("enabled", True))
    claims = "record" in str(v.get("greeting", "")).lower()
    if claims and not rec_on:
        add("greeting", "Greeting is truthful", False,
            "the greeting says calls are recorded but recording is off: change one of them",
            required=False)
    crm = v.get("crm") or {}
    if crm.get("enabled") and str(crm.get("base_url") or "").strip():
        from xplogent.voip.crm import base_url_problem

        problem = base_url_problem(str(crm["base_url"]), bool(crm.get("allow_http")))
        plain = str(crm["base_url"]).strip().lower().startswith("http://")
        add("crm_https", "CRM address is safe (https, or your local network)", not problem,
            problem or (f"{crm['base_url']}: plain http on your local network (fine while the CRM and "
                        "Xplogent share a private network)" if plain else str(crm["base_url"])),
            required=False)
        from xplogent.voip.crm import callback_address, loopback_problem

        if loop := loopback_problem(str(crm["base_url"])):
            add("crm_address", "CRM address works from here", False, f"{loop[0]} {loop[1]}", required=False)
        back = callback_address(v)
        add("crm_callback", "The CRM can reach Xplogent (Call with AI from the CRM)", not back["warning"],
            f"{back['warning']} {back['note']}" if back["warning"]
            else f"give the CRM XPLOGENT_BASE_URL={back['url']}", required=False)
    from xplogent.voip.config_check import check_voip

    bad = check_voip(v)
    add("settings", "Settings are valid", not bad,
        "; ".join(bad[:3]) + (f" (+{len(bad) - 3} more)" if len(bad) > 3 else ""), required=False)
    add("enabled", "Phone agent switched on", bool(v.get("enabled")),
        "" if v.get("enabled") else "switch 'Phone agent' to on")
    return items
