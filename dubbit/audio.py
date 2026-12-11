"""ffmpeg / numpy audio helpers."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

import numpy as np
import soundfile as sf

SR = 44100


def run(cmd: list[str]) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(map(str, cmd))}\n{p.stderr[-2000:]}")
    return p.stderr + p.stdout


def ffmpeg(*args: str | Path) -> str:
    return run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *map(str, args)])


def duration(path: Path) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "json", str(path)])
    return float(json.loads(out)["format"]["duration"])


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def text_hash(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def extract_audio(video: Path, out_wav: Path) -> None:
    ffmpeg("-i", video, "-vn", "-ac", "2", "-ar", SR, "-c:a", "pcm_s16le", out_wav)


def to_speech_mp3(wav: Path, out: Path) -> None:
    """Small mono file for uploading to speech-to-text."""
    ffmpeg("-i", wav, "-ac", "1", "-ar", "16000", "-b:a", "48k", out)


def clip_to_wav(src: Path, out: Path, speed: float = 1.0) -> None:
    """Decode a TTS clip, trim leading/trailing silence, optionally speed it up."""
    trim = ("silenceremove=start_periods=1:start_threshold=-45dB,areverse,"
            "silenceremove=start_periods=1:start_threshold=-45dB,areverse")
    tempo = []
    s = speed
    while s > 2.0:  # atempo accepts 0.5..2.0 per instance
        tempo.append("atempo=2.0")
        s /= 2.0
    if abs(s - 1.0) > 1e-3:
        tempo.append(f"atempo={s:.4f}")
    ffmpeg("-i", src, "-af", ",".join([trim] + tempo), "-ac", "1", "-ar", SR, out)
    if wav_seconds(out) < 0.05:  # all "silence" -> keep the clip untrimmed
        ffmpeg("-i", src, *(["-af", ",".join(tempo)] if tempo else []), "-ac", "1", "-ar", SR, out)


def wav_seconds(path: Path) -> float:
    return sf.info(str(path)).frames / sf.info(str(path)).samplerate


def read_mono(path: Path) -> np.ndarray:
    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    assert sr == SR, f"{path} has sample rate {sr}, expected {SR}"
    return data.mean(axis=1)


def read_stereo(path: Path) -> np.ndarray:
    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    assert sr == SR, f"{path} has sample rate {sr}, expected {SR}"
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    return data[:, :2]


def write_wav(path: Path, data: np.ndarray) -> None:
    sf.write(str(path), data, SR, subtype="PCM_16")


def detect_speech_regions(wav: Path, noise_db: int = -35, min_silence: float = 0.6) -> list[tuple[float, float]]:
    """Speech regions from ffmpeg silencedetect (used by the free mock transcriber)."""
    out = run(["ffmpeg", "-hide_banner", "-i", str(wav), "-af",
               f"silencedetect=noise={noise_db}dB:d={min_silence}", "-f", "null", "-"])
    total = duration(wav)
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", out)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", out)]
    regions, cur = [], 0.0
    for s, e in zip(starts, ends + [total] * (len(starts) - len(ends))):
        if s - cur > 0.3:
            regions.append((cur, s))
        cur = e
    if total - cur > 0.3:
        regions.append((cur, total))
    return regions
