#!/usr/bin/env python3
"""
BYOK (Bring Your Own Key) API provider adapters using Python stdlib urllib only.

Supports:
  - OpenAI-compatible TTS (/v1/audio/speech)
  - OpenAI-compatible STT (/v1/audio/transcriptions)
  - Groq-compatible fast Whisper STT (via base_url + GROQ_API_KEY)

Security guarantees:
  - Keys read strictly from environment variables (LRW_API_KEY, OPENAI_API_KEY,
    GROQ_API_KEY) or an optional user-owned 0600 file (~/.config/linux-reader-writer/api_key
    or LRW_API_KEY_FILE). Never hardcoded, never logged, never passed as CLI args.
  - Refuses plaintext http:// for non-loopback endpoints so keys are never sent unencrypted.
  - Enforces strict timeouts and response size caps.
"""

import json
import os
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

LIB_DIR = os.path.dirname(os.path.abspath(__file__))
if LIB_DIR not in sys.path:
    sys.path.insert(0, LIB_DIR)

import mode_manager  # noqa: E402

DEFAULT_OPENAI_BASE = "https://api.openai.com/v1"
DEFAULT_GROQ_BASE = "https://api.groq.com/openai/v1"
DEFAULT_TIMEOUT = 15
MAX_AUDIO_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MB
MAX_JSON_RESPONSE_BYTES = 2 * 1024 * 1024    # 2 MB
DEFAULT_KEY_FILE = os.path.join(mode_manager.CONFIG_DIR, "api_key")


def _is_loopback_host(hostname: str) -> bool:
    host = (hostname or "").strip().lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _validate_base_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https" and parsed.netloc:
        return url
    if parsed.scheme == "http" and _is_loopback_host(parsed.hostname):
        return url
    raise ValueError("API base_url must use https:// (http:// allowed only for loopback).")


def _read_key_file(path: str):
    """Read an API key from a user-owned file strictly restricted to 0600 (or stricter)."""
    if not path or not os.path.isfile(path) or os.path.islink(path):
        return ""
    st = os.lstat(path)
    if st.st_uid != os.getuid():
        return ""
    # Refuse group/world-readable key files
    if stat.S_IMODE(st.st_mode) & 0o077:
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def get_api_key(kind: str = "tts") -> str:
    """
    Resolve BYOK API key without ever logging or storing it:
      1. LRW_API_KEY
      2. GROQ_API_KEY (for STT if configured/preferred) or OPENAI_API_KEY
      3. Optional 0600 file at $LRW_API_KEY_FILE or ~/.config/linux-reader-writer/api_key
    """
    key = os.environ.get("LRW_API_KEY", "").strip()
    if key:
        return key
    if kind == "stt":
        for var in ("GROQ_API_KEY", "OPENAI_API_KEY"):
            val = os.environ.get(var, "").strip()
            if val:
                return val
    else:
        val = os.environ.get("OPENAI_API_KEY", "").strip()
        if val:
            return val
    key_file = os.environ.get("LRW_API_KEY_FILE", "").strip() or DEFAULT_KEY_FILE
    return _read_key_file(key_file)


def _api_cfg() -> dict:
    return mode_manager.load_config().get("api", {}) or {}


def get_tts_settings() -> dict:
    cfg = _api_cfg()
    base = os.environ.get("LRW_TTS_BASE_URL", "").strip() or cfg.get("tts_base_url") or DEFAULT_OPENAI_BASE
    return {
        "base_url": _validate_base_url(base),
        "model": os.environ.get("LRW_TTS_MODEL", "").strip() or cfg.get("tts_model") or "tts-1",
        "voice": os.environ.get("LRW_TTS_VOICE", "").strip() or cfg.get("tts_voice") or "alloy",
        "timeout": int(cfg.get("timeout_sec") or DEFAULT_TIMEOUT),
    }


def get_stt_settings() -> dict:
    cfg = _api_cfg()
    env_base = os.environ.get("LRW_STT_BASE_URL", "").strip()
    if env_base:
        base = env_base
    elif cfg.get("stt_base_url"):
        base = cfg["stt_base_url"]
    elif os.environ.get("GROQ_API_KEY") and not os.environ.get("LRW_API_KEY"):
        base = DEFAULT_GROQ_BASE
    else:
        base = DEFAULT_OPENAI_BASE

    default_model = "whisper-large-v3-turbo" if "groq.com" in base else "whisper-1"
    return {
        "base_url": _validate_base_url(base),
        "model": os.environ.get("LRW_STT_MODEL", "").strip() or cfg.get("stt_model") or default_model,
        "timeout": int(cfg.get("timeout_sec") or DEFAULT_TIMEOUT),
    }


def synthesize_tts(text: str, out_path: str, rate_pct: int = 0) -> tuple:
    """
    Synthesize speech via OpenAI-compatible POST /audio/speech.
    Returns (ok: bool, info: str). Never leaks the API key in error strings.
    """
    key = get_api_key("tts")
    if not key:
        return False, "missing_key"

    try:
        s = get_tts_settings()
    except ValueError as e:
        return False, str(e)

    speed = round(max(0.25, min(4.0, 1.0 + (rate_pct / 100.0))), 2)
    payload = json.dumps({
        "model": s["model"],
        "voice": s["voice"],
        "input": text,
        "speed": speed,
        "response_format": "mp3",
    }).encode("utf-8")

    endpoint = f"{s['base_url']}/audio/speech"
    req = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=s["timeout"]) as resp:
            audio = resp.read(MAX_AUDIO_RESPONSE_BYTES + 1)
        if len(audio) > MAX_AUDIO_RESPONSE_BYTES:
            return False, "response_too_large"
        if not audio:
            return False, "empty_audio"
        fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(audio)
        return True, f"api ({s['model']})"
    except urllib.error.HTTPError as e:
        return False, f"http_{e.code}"
    except Exception:
        return False, "network_error"


def _encode_multipart(fields: dict, file_field: str, filename: str, content: bytes, content_type: str):
    boundary = f"----LRW{uuid.uuid4().hex}"
    parts = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
            f"{v}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
        + content
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def transcribe_stt(wav_bytes: bytes, language: str = "en") -> tuple:
    """
    Transcribe WAV audio bytes via OpenAI/Groq-compatible POST /audio/transcriptions.
    Returns (text: str | None, info: str). Never leaks the API key.
    """
    key = get_api_key("stt")
    if not key:
        return None, "missing_key"

    try:
        s = get_stt_settings()
    except ValueError as e:
        return None, str(e)

    fields = {"model": s["model"], "language": language}
    body, ctype = _encode_multipart(fields, "file", "audio.wav", wav_bytes, "audio/wav")

    endpoint = f"{s['base_url']}/audio/transcriptions"
    req = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": ctype,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=s["timeout"]) as resp:
            raw = resp.read(MAX_JSON_RESPONSE_BYTES + 1)
        if len(raw) > MAX_JSON_RESPONSE_BYTES:
            return None, "response_too_large"
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return (data.get("text") or "").strip(), f"api ({s['model']})"
    except urllib.error.HTTPError as e:
        return None, f"http_{e.code}"
    except Exception:
        return None, "network_error"
