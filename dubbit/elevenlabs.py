"""ElevenLabs client with caching, a credit budget and a free mock mode.

Every paid call goes through this module, so it is the one place that decides
whether credits get spent:
  * speech-to-text results are cached by the hash of the uploaded audio
  * every generated line is cached by (text, voice, model, settings)
  * a CreditBudget refuses any TTS call that would go over the run's cap
"""
from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import requests

from . import audio
from .config import settings

API = "https://api.elevenlabs.io"
STT_CACHE = settings.cache_dir / "stt"
TTS_CACHE = settings.cache_dir / "tts"
VOICES_CACHE = settings.cache_dir / "voices.json"
for _d in (STT_CACHE, TTS_CACHE):
    _d.mkdir(parents=True, exist_ok=True)


class BudgetExceeded(RuntimeError):
    pass


class ElevenLabsError(RuntimeError):
    pass


# ----------------------------------------------------------------- models
def is_expressive(model: str | None = None) -> bool:
    """v3/v4 models understand [angry]-style delivery tags. Older models would read them aloud."""
    m = (model or settings.tts_model).lower()
    return m.startswith(("eleven_v3", "eleven_v4"))


def credit_multiplier(model: str | None = None) -> float:
    """Credits per character (from GET /v1/models: flash/turbo models cost half)."""
    m = (model or settings.tts_model).lower()
    return 0.5 if ("flash" in m or "turbo" in m or "conversational" in m) else 1.0


BILLING = settings.library_dir / "billing.json"


def _billing_factor(model: str | None = None) -> float:
    """Real credits charged / our per-character estimate, learned from your balance."""
    m = model or settings.tts_model
    if not BILLING.exists():
        return 1.0
    actual, est = json.loads(BILLING.read_text()).get(m, [0, 0])
    return max(0.2, min(1.5, actual / est)) if est >= 300 else 1.0


def record_billing(actual: int, estimated: int, model: str | None = None) -> None:
    if estimated <= 0 or actual < 0:
        return
    m = model or settings.tts_model
    data = json.loads(BILLING.read_text()) if BILLING.exists() else {}
    a, e = data.get(m, [0, 0])
    data[m] = [a + actual, e + estimated]
    BILLING.write_text(json.dumps(data, indent=1))


def raw_credits(text: str, model: str | None = None) -> int:
    return int(round(len(text) * credit_multiplier(model)))


def estimate_credits(text: str, model: str | None = None) -> int:
    return max(1, int(round(raw_credits(text, model) * _billing_factor(model))))


class CreditBudget:
    def __init__(self, limit: int):
        self.limit = limit
        self.spent = 0

    def charge(self, credits: int) -> None:
        if self.spent + credits > self.limit:
            raise BudgetExceeded(
                f"This run would go over its credit limit ({self.spent} spent + {credits} "
                f"> {self.limit}). Approve more credits to continue."
            )
        self.spent += credits


def _headers() -> dict:
    if not settings.elevenlabs_api_key:
        raise ElevenLabsError("ELEVENLABS_API_KEY is not set in .env "
                              "(or set MOCK_ELEVENLABS=1 to test for free).")
    return {"xi-api-key": settings.elevenlabs_api_key}


def _request(method: str, path: str, **kw) -> requests.Response:
    r = None
    for attempt in range(4):
        r = requests.request(method, API + path, headers=_headers(), timeout=600, **kw)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(2 ** attempt * 2)
            continue
        if r.status_code >= 400:
            raise ElevenLabsError(f"ElevenLabs {method} {path} -> {r.status_code}: {r.text[:500]}")
        return r
    raise ElevenLabsError(f"ElevenLabs {method} {path} kept failing: {r.status_code} {r.text[:300]}")


# --------------------------------------------------------------------- account
def subscription() -> dict:
    """Free call: credits used / limit on the current plan."""
    if settings.mock_elevenlabs:
        return {"character_count": 0, "character_limit": 0, "tier": "mock"}
    return _request("GET", "/v1/user/subscription").json()


def credits_remaining() -> int:
    s = subscription()
    return int(s.get("character_limit", 0)) - int(s.get("character_count", 0))


# ---------------------------------------------------------------------- voices
def _mock_voices() -> list[dict]:
    """macOS `say` voices stand in for ElevenLabs voices in mock mode."""
    out = subprocess.run(["say", "-v", "?"], capture_output=True, text=True).stdout
    voices = []
    for line in out.splitlines():
        m = re.match(r"^(.+?)\s+([a-z]{2}_[A-Z]{2})\s+#", line)
        if m and m.group(2).startswith(("hi", "en_IN", "en_GB", "en_US")):
            name, lang = m.group(1).strip(), m.group(2)
            voices.append({"voice_id": f"say:{name}", "name": f"{name} (mock)",
                           "preview_url": None, "labels": {"language": lang}})
    return voices


def list_voices(refresh: bool = False) -> list[dict]:
    """Voices in your ElevenLabs account (free call, cached for a day)."""
    if settings.mock_elevenlabs:
        return _mock_voices()
    if not refresh and VOICES_CACHE.exists() and time.time() - VOICES_CACHE.stat().st_mtime < 86400:
        return json.loads(VOICES_CACHE.read_text())
    data = _request("GET", "/v1/voices").json().get("voices", [])
    voices = [{"voice_id": v["voice_id"], "name": v.get("name", v["voice_id"]),
               "preview_url": v.get("preview_url"), "labels": v.get("labels", {}),
               "category": v.get("category")} for v in data]
    VOICES_CACHE.write_text(json.dumps(voices, ensure_ascii=False, indent=1))
    return voices


def voice_name(voice_id: str) -> str:
    for v in list_voices():
        if v["voice_id"] == voice_id:
            return v["name"]
    return voice_id


def resolve_voice(name_or_id: str) -> str:
    """Accept a voice name (case-insensitive prefix) or id."""
    for v in list_voices():
        if name_or_id == v["voice_id"] or v["name"].lower().startswith(name_or_id.lower()):
            return v["voice_id"]
    raise ElevenLabsError(f"No voice matches '{name_or_id}'. Run `dubbit voices` to see them.")


# -------------------------------------------------------------- speech-to-text
def speech_to_text(audio_file: Path) -> dict:
    """Transcribe with speaker labels and sound events. Cached: never paid twice."""
    data = {"model_id": settings.stt_model, "diarize": "true",
            "timestamps_granularity": "word", "tag_audio_events": "true"}
    if settings.source_language:
        data["language_code"] = settings.source_language
    key = audio.text_hash(audio.file_hash(audio_file), data)
    cached = STT_CACHE / f"{key}.json"
    if cached.exists():
        return json.loads(cached.read_text())
    with open(audio_file, "rb") as f:
        r = _request("POST", "/v1/speech-to-text", data=data,
                     files={"file": (audio_file.name, f, "audio/mpeg")})
    result = r.json()
    cached.write_text(json.dumps(result, ensure_ascii=False))
    return result


# --------------------------------------------------------------- text-to-speech
def voice_settings() -> dict:
    vs = {"stability": settings.tts_stability, "similarity_boost": settings.tts_similarity}
    if settings.tts_model == "eleven_multilingual_v2":  # only model that takes these
        vs.update(style=settings.tts_style, use_speaker_boost=True)
    return vs


def tts_key(text: str, voice_id: str) -> str:
    return audio.text_hash(text, voice_id, settings.tts_model, voice_settings(),
                           settings.tts_output_format, "ts1")


def tts_cache_path(text: str, voice_id: str) -> Path:
    return TTS_CACHE / f"{tts_key(text, voice_id)}.mp3"


def is_cached(text: str, voice_id: str) -> bool:
    return voice_id.startswith("say:") or tts_cache_path(text, voice_id).exists()


def text_to_speech(text: str, voice_id: str, budget: CreditBudget,
                   previous_text: str = "", next_text: str = "") -> tuple[Path, dict | None]:
    """Generate one line (or return it from cache for free).

    Returns the mp3 and ElevenLabs' character timing ({characters,
    character_start_times_seconds, character_end_times_seconds}), used to cut
    the line at the actor's pauses. Mock voices return no timing.
    """
    path = tts_cache_path(text, voice_id)
    align_path = path.with_suffix(".json")
    if path.exists():
        return path, (json.loads(align_path.read_text()) if align_path.exists() else None)

    if settings.mock_elevenlabs or voice_id.startswith("say:"):
        spoken = re.sub(r"\[[^\]]*\]\s*", "", text)
        aiff = path.with_suffix(".aiff")
        subprocess.run(["say", "-v", voice_id.removeprefix("say:"), "-o", str(aiff), spoken], check=True)
        audio.ffmpeg("-i", aiff, "-ar", "44100", "-b:a", "128k", path)
        aiff.unlink(missing_ok=True)
        return path, None

    budget.charge(estimate_credits(text))
    body = {"text": text, "model_id": settings.tts_model, "voice_settings": voice_settings()}
    if settings.tts_model != "eleven_multilingual_v2":
        body["language_code"] = settings.target_language
    if settings.tts_send_context and not is_expressive():
        if previous_text:
            body["previous_text"] = previous_text
        if next_text:
            body["next_text"] = next_text
    r = _request("POST", f"/v1/text-to-speech/{voice_id}/with-timestamps",
                 params={"output_format": settings.tts_output_format}, json=body)
    d = r.json()
    alignment = d.get("alignment")
    tmp = path.with_suffix(".part")
    tmp.write_bytes(base64.b64decode(d["audio_base64"]))
    if alignment:
        align_path.write_text(json.dumps(alignment, ensure_ascii=False))
    shutil.move(tmp, path)
    return path, alignment


# --------------------------------------------------------------------- voice library
def search_library(search: str = "", language: str = "hi", gender: str = "", age: str = "",
                   page: int = 0) -> dict:
    """ElevenLabs' public voice library (free to browse)."""
    params = {"page_size": 30, "page": page, "sort": "trending"}
    for k, v in (("search", search), ("language", language), ("gender", gender), ("age", age)):
        if v:
            params[k] = v
    d = _request("GET", "/v1/shared-voices", params=params).json()
    mine = {v["voice_id"] for v in list_voices()}
    out = []
    for v in d.get("voices", []):
        preview = v.get("preview_url")
        for vl in v.get("verified_languages") or []:  # prefer a Hindi sample when there is one
            if vl.get("language") == (language or "hi") and vl.get("preview_url"):
                preview = vl["preview_url"]
                break
        out.append({"voice_id": v["voice_id"], "public_owner_id": v.get("public_owner_id"),
                    "name": v.get("name", ""), "gender": v.get("gender"), "age": v.get("age"),
                    "accent": v.get("accent"), "language": v.get("language"),
                    "description": (v.get("description") or "")[:240], "use_case": v.get("use_case"),
                    "preview_url": preview, "users": v.get("cloned_by_count", 0),
                    "added": v["voice_id"] in mine})
    return {"voices": out, "has_more": bool(d.get("has_more"))}


def add_library_voice(public_owner_id: str, voice_id: str, name: str) -> dict:
    """Add a library voice to your account (free; uses one of your plan's voice slots)."""
    r = _request("POST", f"/v1/voices/add/{public_owner_id}/{voice_id}", json={"new_name": name})
    new_id = r.json().get("voice_id", voice_id)
    list_voices(refresh=True)
    return next((v for v in list_voices() if v["voice_id"] == new_id), {"voice_id": new_id, "name": name})


# --------------------------------------------------------------- voice changer
def sts_credits(seconds: float) -> int:
    """Credits for sending this much audio to the voice changer (billed per minute of audio)."""
    raw = seconds / 60 * settings.sts_credits_per_min
    return max(1, int(round(raw * _billing_factor(settings.sts_model)))) if seconds > 0 else 0


def voice_change(wav: Path, voice_id: str, budget: CreditBudget, denoise: bool = False,
                 cache_dir: Path | None = None) -> Path:
    """Re-voice a recording with another voice (speech-to-speech).

    The result is kept in `cache_dir` (the caller's project), so asking again for the same
    audio is free until the caller deletes it. Send only speech (silence is billed too) and
    at most 5 minutes per call.
    """
    cache_dir = cache_dir or settings.cache_dir / "sts"
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = audio.text_hash(audio.file_hash(wav), voice_id, settings.sts_model, bool(denoise), "sts1")
    path = cache_dir / f"{key}.mp3"
    if path.exists():
        return path
    if settings.mock_elevenlabs or voice_id.startswith("say:"):
        # free stand-in: shift the pitch down so you can hear that it "changed"
        audio.ffmpeg("-i", wav, "-af", "asetrate=44100*0.84,aresample=44100,atempo=1.19048",
                     "-ac", "1", "-b:a", "128k", path)
        return path
    budget.charge(sts_credits(audio.wav_seconds(wav)))
    data = {"model_id": settings.sts_model, "remove_background_noise": "true" if denoise else "false"}
    blob = wav.read_bytes()
    r = _request("POST", f"/v1/voice-changer/{voice_id}", params={"output_format": "mp3_44100_128"},
                 data=data, files={"audio": (wav.name, blob, "audio/wav")})
    tmp = path.with_suffix(".part")
    tmp.write_bytes(r.content)
    shutil.move(tmp, path)
    return path
