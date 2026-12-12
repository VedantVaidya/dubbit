"""Character library: each character keeps the same voice in every video.

library/groups/<group>/characters.json (each project group has its own cast)
  {"Franklin": {"voice_id": "...", "voice_name": "...", "embeddings": [[...], ...]}}

A speaker found in a new video is compared against the voice fingerprints
(embeddings) saved for each character. A close enough match is assigned
automatically; anything else waits for you to pick a character and voice.
"""
from __future__ import annotations

import json
from functools import lru_cache

import numpy as np

from . import groups
from .config import settings

MAX_EMBEDDINGS = 8


def load(group: str) -> dict:
    p = groups.chars_path(group)
    return json.loads(p.read_text()) if p.exists() else {}


def save(group: str, lib: dict) -> None:
    groups.chars_path(group).write_text(json.dumps(lib, ensure_ascii=False, indent=1))


def upsert(group: str, name: str, voice_id: str | None = None, voice_name: str | None = None,
           embedding: list[float] | None = None) -> None:
    lib = load(group)
    c = lib.setdefault(name, {"voice_id": None, "voice_name": None, "embeddings": []})
    if voice_id:
        c["voice_id"] = voice_id
        c["voice_name"] = voice_name or voice_id
    if embedding is not None:
        c["embeddings"] = (c["embeddings"] + [embedding])[-MAX_EMBEDDINGS:]
    save(group, lib)


def voice_for(group: str, name: str) -> str | None:
    return load(group).get(name, {}).get("voice_id")


def used_voices(group: str) -> dict[str, list[str]]:
    """voice_id -> characters in this group that use it."""
    out: dict[str, list[str]] = {}
    for name, c in load(group).items():
        if c.get("voice_id"):
            out.setdefault(c["voice_id"], []).append(name)
    return out


# ------------------------------------------------------------------ fingerprints
@lru_cache(maxsize=1)
def _encoder():
    try:
        from resemblyzer import VoiceEncoder
    except Exception:  # pragma: no cover - optional dependency
        return None
    return VoiceEncoder(device="cpu", verbose=False)


def embed(wav_16k: np.ndarray) -> list[float] | None:
    """Voice fingerprint for a 16 kHz mono clip (None if unavailable / too short)."""
    enc = _encoder()
    if enc is None or len(wav_16k) < 16000 * 1.5:
        return None
    from resemblyzer import preprocess_wav
    wav = preprocess_wav(wav_16k, source_sr=16000)
    if len(wav) < 16000:
        return None
    return enc.embed_utterance(wav).astype(float).tolist()


def best_match(group: str, embedding: list[float] | None) -> tuple[str | None, float]:
    if embedding is None:
        return None, 0.0
    e = np.asarray(embedding)
    best, score = None, 0.0
    for name, c in load(group).items():
        if not c.get("embeddings"):
            continue
        centroid = np.mean(np.asarray(c["embeddings"]), axis=0)
        s = float(np.dot(e, centroid) / (np.linalg.norm(e) * np.linalg.norm(centroid) + 1e-9))
        if s > score:
            best, score = name, s
    return best, score


# ------------------------------------------------------------------ speaking rate
# How many Hindi characters per second each voice actually speaks (per model),
# learned from every line generated. The translator uses it to size phrases.
RATES = settings.library_dir / "voice_rates.json"


def voice_rate(voice_id: str | None) -> float:
    if not voice_id or not RATES.exists():
        return settings.hindi_chars_per_sec
    r = json.loads(RATES.read_text()).get(f"{settings.tts_model}:{voice_id}")
    if not r or r[1] < 15:  # need ~15 s of speech before trusting it
        return settings.hindi_chars_per_sec
    return max(7.0, min(18.0, r[0] / r[1]))


def record_rate(voice_id: str, chars: int, seconds: float) -> None:
    if seconds <= 0.3 or voice_id.startswith("say:"):
        return
    data = json.loads(RATES.read_text()) if RATES.exists() else {}
    k = f"{settings.tts_model}:{voice_id}"
    c, s = data.get(k, [0, 0.0])
    data[k] = [c + chars, round(s + seconds, 3)]
    RATES.write_text(json.dumps(data, indent=1))
