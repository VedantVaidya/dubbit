"""Settings, read from .env (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _float(name: str, default: float) -> float:
    v = os.getenv(name)
    return float(v) if v not in (None, "") else default


def _int(name: str, default: int) -> int:
    v = os.getenv(name)
    return int(v) if v not in (None, "") else default


@dataclass
class Settings:
    # --- keys -------------------------------------------------------------
    elevenlabs_api_key: str = os.getenv("ELEVENLABS_API_KEY", "")

    # --- mock switches (test the whole pipeline for free) ------------------
    # MOCK_ELEVENLABS=1 -> no ElevenLabs calls: transcript is faked from
    #   silence detection (or read from <video>.transcript.json) and voices
    #   come from the macOS `say` command.
    # MOCK_CLAUDE=1 -> no Claude calls: "translation" copies the original text.
    mock_elevenlabs: bool = _bool("MOCK_ELEVENLABS", False)
    mock_claude: bool = _bool("MOCK_CLAUDE", False)

    # --- credit guard -----------------------------------------------------
    # Hard cap on ElevenLabs TTS credits a single run may spend. The run stops
    # *before* generating if the estimate is higher, and asks for --approve.
    max_credits_per_run: int = _int("MAX_CREDITS_PER_RUN", 3000)

    # --- ElevenLabs -------------------------------------------------------
    stt_model: str = os.getenv("STT_MODEL", "scribe_v2")
    tts_model: str = os.getenv("TTS_MODEL", "eleven_v4")
    tts_output_format: str = os.getenv("TTS_OUTPUT_FORMAT", "mp3_44100_128")
    # Lower = more emotional range (expressive models need this low).
    tts_stability: float = _float("TTS_STABILITY", 0.35)
    tts_similarity: float = _float("TTS_SIMILARITY", 0.75)
    tts_style: float = _float("TTS_STYLE", 0.2)
    # previous_text/next_text improve delivery between lines. Set to 0 if you
    # find they cost credits on your plan.
    tts_send_context: bool = _bool("TTS_SEND_CONTEXT", True)
    source_language: str = os.getenv("SOURCE_LANGUAGE", "")  # "" = auto-detect
    target_language: str = os.getenv("TARGET_LANGUAGE", "hi")

    # --- Claude (translation) ---------------------------------------------
    # cli = the `claude` terminal command on your Claude plan (no API cost); api = ANTHROPIC_API_KEY
    # stop after the Hindi script is written so you can check it before any voice is recorded
    review_script: bool = _bool("REVIEW_SCRIPT", True)
    claude_backend: str = os.getenv("CLAUDE_BACKEND", "cli").strip().lower()
    claude_model: str = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")
    claude_effort: str = os.getenv("CLAUDE_EFFORT", "medium")
    translate_chunk: int = _int("TRANSLATE_CHUNK", 40)
    # Rough speaking rate of Hindi TTS, in Devanagari characters per second.
    # Used to tell the translator how long each line may be.
    hindi_chars_per_sec: float = _float("HINDI_CHARS_PER_SEC", 11.5)
    # Ask the translator to add emotion directions ([angry], [whispering]...).
    emotions: bool = _bool("EMOTIONS", True)

    # --- audio --------------------------------------------------------------
    separation: str = os.getenv("SEPARATION", "demucs")  # demucs | none
    demucs_model: str = os.getenv("DEMUCS_MODEL", "htdemucs")
    demucs_device: str = os.getenv("DEMUCS_DEVICE", "mps")  # mps | cpu
    # Each Hindi phrase is time-stretched to cover exactly the time the actor's
    # mouth moves, within these limits (beyond them it starts to sound unnatural).
    max_speedup: float = _float("MAX_SPEEDUP", 1.25)
    min_speed: float = _float("MIN_SPEED", 0.82)
    # Pauses longer than this inside a line split it into separately placed phrases.
    phrase_gap: float = _float("PHRASE_GAP", 0.3)
    # Rewrite a line (and regenerate it) once when it can't be stretched to fit.
    # Costs extra credits for those lines only.
    shorten_retry: bool = _bool("SHORTEN_RETRY", True)
    # Match each dubbed phrase's loudness to the original actor's.
    match_loudness: bool = _bool("MATCH_LOUDNESS", True)
    # Keep the actors' original grunts/laughs/sighs that aren't words.
    keep_efforts: bool = _bool("KEEP_EFFORTS", True)
    duck_db: float = _float("DUCK_DB", 0.0)
    target_lufs: float = _float("TARGET_LUFS", -14.0)

    # --- Studio (record your own voice, then change it with ElevenLabs) -------
    sts_model: str = os.getenv("STS_MODEL", "eleven_voice_changer_v2")
    # ElevenLabs bills the voice changer per minute of audio sent (pricing page: 1,000 / min).
    sts_credits_per_min: float = _float("STS_CREDITS_PER_MIN", 1000)

    # --- speakers -----------------------------------------------------------
    speaker_match_threshold: float = _float("SPEAKER_MATCH_THRESHOLD", 0.80)

    # --- YouTube --------------------------------------------------------------
    youtube_privacy: str = os.getenv("YOUTUBE_PRIVACY", "private")
    youtube_category: str = os.getenv("YOUTUBE_CATEGORY", "20")  # 20 = Gaming

    # --- paths ------------------------------------------------------------------
    root: Path = ROOT
    jobs_dir: Path = ROOT / "jobs"
    cache_dir: Path = ROOT / "cache"
    library_dir: Path = ROOT / "library"
    inbox_dir: Path = ROOT / "inbox"
    # Studio projects (your own voice) live next to the other projects, one folder each:
    # their recordings, split audio, changed voices and exports
    studio_dir: Path = ROOT / "jobs"
    secrets_dir: Path = ROOT / "secrets"


settings = Settings()
for _d in (settings.jobs_dir, settings.cache_dir, settings.library_dir, settings.inbox_dir,
           settings.studio_dir):
    _d.mkdir(parents=True, exist_ok=True)
