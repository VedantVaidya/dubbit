"""The dubbing pipeline. Each step is idempotent: re-running skips finished work,
and every paid result (transcript, translation, voice line) is cached.

How a line is made to look real:
  1. Lines are split into phrases at the actor's pauses (mouth stops).
  2. Claude writes each Hindi phrase to the length of its mouth window and picks
     an emotion from the words and from how loud/high/fast the actor spoke.
  3. ElevenLabs speaks the whole line in one take (natural flow), with
     character timestamps, and the take is cut back into phrases.
  4. Each phrase is placed where the mouth opens and stretched to end where it
     closes; its loudness is matched to the original phrase.
  5. Grunts, laughs and sighs keep the original actor's audio.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Callable

import numpy as np
import soundfile as sf

from . import audio, characters, claude, elevenlabs as el, translate
from .audio import SR
from .config import settings
from .job import KEEP_ORIGINAL, STEPS, Job, Segment

Log = Callable[[str], None]

INTERJECTIONS = {"ugh", "hmm", "hm", "mm", "mmm", "mhm", "oh", "ah", "ahh", "aah", "uh", "um", "umm",
                 "huh", "whoa", "woah", "argh", "ow", "ouch", "heh", "ha", "haha", "hah", "eh", "ohh",
                 "oof", "phew", "pfft", "tsk", "gah", "agh", "aw", "aww", "uh-huh", "mm-hmm"}


class NeedsReview(Exception):
    """The Hindi script is ready; you check it before voices are recorded."""


class Paused(Exception):
    """The pipeline needs you (voices to pick or credits to approve)."""


def _db(x: np.ndarray) -> float:
    return float(20 * np.log10(np.sqrt(np.mean(x ** 2)) + 1e-9)) if len(x) else -120.0


# ============================================================ 1. extract audio
def step_extract(job: Job, log: Log) -> None:
    log("Extracting audio from the video")
    video = Path(job.state.video)
    audio.extract_audio(video, job.audio_wav)
    job.state.duration = round(audio.duration(job.audio_wav), 2)
    try:
        audio.ffmpeg("-ss", str(min(10.0, job.state.duration / 3)), "-i", video, "-frames:v", "1",
                     "-vf", "scale=480:-2", job.thumbnail)
    except RuntimeError:
        pass
    job.save()


# ============================================================ 2. separate voices
def step_separate(job: Job, log: Log) -> None:
    stems = job.vocals_wav.parent
    stems.mkdir(exist_ok=True)
    if settings.separation == "none":
        log("SEPARATION=none: using the full mix as 'vocals' and no background")
        shutil.copy(job.audio_wav, job.vocals_wav)
        audio.write_wav(job.background_wav, np.zeros_like(audio.read_stereo(job.audio_wav)))
    else:
        log("Separating voices from music and sound effects (a few minutes for long videos)")
        with tempfile.TemporaryDirectory() as tmp:
            for device in dict.fromkeys([settings.demucs_device, "cpu"]):
                cmd = [sys.executable, "-m", "demucs", "--two-stems", "vocals",
                       "-n", settings.demucs_model, "-d", device, "-o", tmp, str(job.audio_wav)]
                env = {**os.environ, "PYTORCH_ENABLE_MPS_FALLBACK": "1"}
                p = subprocess.run(cmd, capture_output=True, text=True, env=env)
                if p.returncode == 0:
                    break
                log(f"Demucs failed on {device}: {p.stderr[-300:]}")
            else:
                raise RuntimeError("Demucs failed on every device")
            out = Path(tmp) / settings.demucs_model / job.audio_wav.stem
            shutil.move(out / "vocals.wav", job.vocals_wav)
            shutil.move(out / "no_vocals.wav", job.background_wav)
    audio.ffmpeg("-i", job.vocals_wav, "-ac", "1", "-ar", "16000", job.vocals16k)


# ============================================================ 3. transcribe
def _clean(t: str) -> str:
    return " ".join(t.split())


def _is_effort(text: str) -> bool:
    words = [w for w in re.split(r"[^\w'-]+", text.lower()) if w]
    return bool(words) and all(w in INTERJECTIONS for w in words)


def words_to_segments(words: list[dict], gap: float | None = None) -> list[Segment]:
    """Word timestamps -> lines made of phrases (split where the actor pauses)."""
    gap = settings.phrase_gap if gap is None else gap
    phrases, events, cur = [], [], None

    def flush():
        if cur and cur["text"].strip():
            phrases.append({**cur, "text": _clean(cur["text"])})

    for w in words:
        t = w.get("type")
        if t == "spacing":
            if cur:
                cur["text"] += w["text"]
            continue
        start, end = float(w.get("start") or 0.0), float(w.get("end") or 0.0)
        spk = w.get("speaker_id") or "speaker_0"
        if t == "audio_event":
            events.append({"speaker": spk, "start": start, "end": end, "text": w["text"]})
            continue
        if cur is None or spk != cur["speaker"] or start - cur["end"] > gap:
            flush()
            cur = {"speaker": spk, "start": start, "end": end, "text": w["text"]}
        else:
            cur["text"] += w["text"]
            cur["end"] = end
    flush()

    lines: list[list[dict]] = []
    for p in phrases:
        last = lines[-1] if lines else None
        if (last and p["speaker"] == last[-1]["speaker"] and p["start"] - last[-1]["end"] <= 1.0
                and not (p["end"] - last[0]["start"] > 12 and last[-1]["text"].endswith((".", "?", "!")))
                and p["end"] - last[0]["start"] <= 16):
            last.append(p)
        else:
            lines.append([p])

    segs: list[Segment] = []
    for ph in lines:
        text = _clean(" ".join(p["text"] for p in ph))
        segs.append(Segment(
            id=0, speaker=ph[0]["speaker"], start=round(ph[0]["start"], 3), end=round(ph[-1]["end"], 3),
            text=text, kind="effort" if _is_effort(text) else "speech",
            phrases=[{"start": round(p["start"], 3), "end": round(p["end"], 3), "text": p["text"],
                      "hindi": ""} for p in ph]))
    for e in events:
        segs.append(Segment(id=0, speaker=e["speaker"], start=round(e["start"], 3), end=round(e["end"], 3),
                            text=e["text"], kind="effort",
                            phrases=[{"start": e["start"], "end": e["end"], "text": e["text"], "hindi": ""}]))
    segs.sort(key=lambda s: s.start)
    for i, s in enumerate(segs):
        s.id = i
    return segs


def mock_segments(job: Job) -> list[Segment]:
    """Free stand-in for speech-to-text. Uses <video>.transcript.json if present
    ([{speaker, start, end, text}]), else finds speech by silence detection."""
    sidecar = Path(job.state.video + ".transcript.json")
    if sidecar.exists():
        rows = json.loads(sidecar.read_text())
    else:
        rows = [{"speaker": f"speaker_{i % 2}", "start": s, "end": e,
                 "text": f"This is test line number {i + 1}."}
                for i, (s, e) in enumerate(audio.detect_speech_regions(job.vocals_wav))]
    return [Segment(id=i, speaker=r["speaker"], start=round(r["start"], 3), end=round(r["end"], 3),
                    text=r["text"], kind="effort" if _is_effort(r["text"]) else "speech",
                    phrases=[{"start": r["start"], "end": r["end"], "text": r["text"], "hindi": ""}])
            for i, r in enumerate(rows)]


def _describe(f: dict) -> str:
    parts = []
    loud, pitch, rate = f.get("loud_db", 0), f.get("pitch_st", 0), f.get("rate", 1)
    if loud >= 8: parts.append("much louder than their normal voice (yelling)")
    elif loud >= 4: parts.append("louder than normal")
    elif loud <= -8: parts.append("much quieter than normal (whisper/mutter)")
    elif loud <= -4: parts.append("quieter than normal")
    if pitch >= 5: parts.append("much higher pitch (strained/agitated)")
    elif pitch >= 2.5: parts.append("raised pitch")
    elif pitch <= -2.5: parts.append("lower pitch")
    if rate >= 1.3: parts.append("fast")
    elif rate <= 0.75: parts.append("slow")
    return ", ".join(parts) or "normal for this character"


def analyse_delivery(job: Job, segs: list[Segment]) -> None:
    """How loud / high / fast each line was spoken, relative to that speaker's norm."""
    import librosa
    y, sr = sf.read(str(job.vocals16k), dtype="float32")
    for s in segs:
        for p in s.phrases:
            p["rms"] = round(_db(y[int(p["start"] * sr):int(p["end"] * sr)]), 2)
        clip = y[int(s.start * sr):int(s.end * sr)]
        f0 = np.array([])
        if len(clip) > 2048:
            f0 = librosa.yin(clip, fmin=65, fmax=450, sr=sr, frame_length=2048)
            rms = librosa.feature.rms(y=clip, frame_length=2048, hop_length=512)[0][: len(f0)]
            f0 = f0[: len(rms)][rms > (rms.max() * 0.25 if len(rms) else 0)]
        dur = sum(p["end"] - p["start"] for p in s.phrases) or 1e-3
        s.features = {"rms": round(_db(clip), 2),
                      "f0": round(float(np.median(f0)), 1) if len(f0) else 0.0,
                      "cps": round(len(re.sub(r"[^A-Za-z]", "", s.text)) / dur, 2)}
    by_spk: dict[str, list[Segment]] = {}
    for s in segs:
        if s.kind == "speech":
            by_spk.setdefault(s.speaker, []).append(s)
    for spk, ss in by_spk.items():
        med_rms = float(np.median([s.features["rms"] for s in ss]))
        f0s = [s.features["f0"] for s in ss if s.features["f0"] > 0]
        med_f0 = float(np.median(f0s)) if f0s else 0.0
        med_cps = float(np.median([s.features["cps"] for s in ss])) or 1.0
        for s in ss:
            f = s.features
            f["loud_db"] = round(f["rms"] - med_rms, 1)
            f["pitch_st"] = round(float(12 * np.log2(f["f0"] / med_f0)), 1) if f["f0"] > 0 and med_f0 else 0.0
            f["rate"] = round(f["cps"] / med_cps, 2)
            f["sounds"] = _describe(f)


def step_transcribe(job: Job, log: Log) -> None:
    if settings.mock_elevenlabs:
        log("MOCK: making a fake transcript (no ElevenLabs call)")
        segs = mock_segments(job)
    else:
        speech = job.dir / "speech.mp3"
        audio.to_speech_mp3(job.vocals_wav, speech)
        log("Transcribing the dialogue (ElevenLabs Scribe)")
        result = el.speech_to_text(speech)
        (job.dir / "transcript.json").write_text(json.dumps(result, ensure_ascii=False, indent=1))
        segs = words_to_segments(result.get("words", []))
    if not segs:
        raise RuntimeError("No speech found in this video.")
    log("Analysing how each line is delivered (loudness, pitch, pace)")
    analyse_delivery(job, segs)
    job.save_segments(segs)
    n_speech = sum(s.kind == "speech" for s in segs)
    log(f"Found {n_speech} lines and {len(segs) - n_speech} sounds from "
        f"{len({s.speaker for s in segs})} speakers")


# ============================================================ 4. speakers -> characters
def _speaker_audio(job: Job, segs: list[Segment], max_seconds: float = 25.0) -> np.ndarray:
    data, sr = sf.read(str(job.vocals16k), dtype="float32")
    parts, total = [], 0.0
    for s in sorted(segs, key=lambda s: s.end - s.start, reverse=True):
        parts.append(data[int(s.start * sr):int(s.end * sr)])
        total += s.end - s.start
        if total >= max_seconds:
            break
    return np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)


def apply_speaker_map(job: Job) -> None:
    segs = job.load_segments()
    for s in segs:
        ch = job.state.speakers.get(s.speaker, {}).get("character")
        if "manual-character" in s.note and ch and s.character == ch:
            s.note = s.note.replace("manual-character", "").strip()  # now the same as its speaker
        if "manual-character" not in s.note:
            s.character = ch
    job.save_segments(segs)


def _manual(s: Segment) -> bool:
    return "manual-character" in s.note


def speaker_lines(job: Job) -> dict[str, int]:
    """Dialogue lines per speaker, not counting lines you moved to another character."""
    out: dict[str, int] = {}
    for s in job.load_segments():
        if s.kind == "speech" and not _manual(s):
            out[s.speaker] = out.get(s.speaker, 0) + 1
    return out


def missing_voices(job: Job) -> list[str]:
    """Characters you picked for single lines in the script that have no voice yet."""
    names = []
    for s in job.load_segments():
        if (_manual(s) and s.kind == "speech" and s.character and s.character != KEEP_ORIGINAL
                and s.character not in names and not characters.voice_for(job.state.group, s.character)):
            names.append(s.character)
    return names


def unresolved_speakers(job: Job) -> list[str]:
    out = []
    counts = speaker_lines(job)
    for spk, info in job.state.speakers.items():
        if not info.get("lines") or not counts.get(spk):
            continue  # only sounds, or every line moved to another character
        ch = info.get("character")
        if not ch or (ch != KEEP_ORIGINAL and not characters.voice_for(job.state.group, ch)):
            out.append(spk)
    return out


def step_speakers(job: Job, log: Log) -> None:
    segs = job.load_segments()
    job.speakers_dir.mkdir(exist_ok=True)
    emb_file = job.speakers_dir / "embeddings.json"
    embeddings = json.loads(emb_file.read_text()) if emb_file.exists() else {}

    by_speaker: dict[str, list[Segment]] = {}
    for s in segs:
        by_speaker.setdefault(s.speaker, []).append(s)

    for spk, allss in by_speaker.items():
        ss = [s for s in allss if s.kind == "speech"] or allss
        sample = job.speakers_dir / f"{spk}.mp3"
        if spk not in embeddings or not sample.exists():
            wav = _speaker_audio(job, ss)
            tmp = job.speakers_dir / f"{spk}.wav"
            sf.write(str(tmp), wav, 16000)
            audio.ffmpeg("-i", tmp, "-b:a", "96k", sample)
            tmp.unlink()
            embeddings[spk] = characters.embed(wav)
        info = job.state.speakers.setdefault(spk, {"character": None, "score": 0.0, "auto": False})
        speech = [s for s in allss if s.kind == "speech"]
        info["lines"] = len(speech)
        info["seconds"] = round(sum(s.end - s.start for s in speech), 1)
        info["example"] = max(ss, key=lambda s: s.end - s.start).text[:140]
        if not info.get("character") and speech:
            name, score = characters.best_match(job.state.group, embeddings[spk])
            info["suggestion"], info["score"] = name, round(score, 3)
            if name and score >= settings.speaker_match_threshold:
                info.update(character=name, auto=True)
                log(f"Recognised {spk} as {name} ({score:.0%} voice match)")
    emb_file.write_text(json.dumps(embeddings))
    job.save()
    apply_speaker_map(job)

    pending = unresolved_speakers(job)
    if pending:
        raise Paused(f"{len(pending)} new {'speaker needs' if len(pending) == 1 else 'speakers need'} "
                     f"a character and voice")
    novoice = missing_voices(job)
    if novoice:
        raise Paused(f"Choose a voice for {', '.join(novoice)}")


def assign_speaker(job: Job, speaker: str, character: str, voice: str | None = None) -> None:
    """Map a speaker in this video to a character (and optionally set that
    character's voice). Teaches the library this speaker's voice fingerprint."""
    if speaker not in job.state.speakers:
        raise KeyError(f"No speaker '{speaker}' in job {job.id}")
    character = character.strip()
    if not character:
        raise ValueError("Character name is empty")
    job.state.speakers[speaker].update(character=character, auto=False)
    job.save()
    if character != KEEP_ORIGINAL:
        emb_file = job.speakers_dir / "embeddings.json"
        emb = json.loads(emb_file.read_text()).get(speaker) if emb_file.exists() else None
        voice_id = el.resolve_voice(voice) if voice else None
        characters.upsert(job.state.group, character, voice_id=voice_id,
                          voice_name=el.voice_name(voice_id) if voice_id else None, embedding=emb)
    apply_speaker_map(job)
    if "estimate" in job.state.done_steps:
        job.invalidate_from("estimate")


# ============================================================ 5. translate
def _to_dub(s: Segment) -> bool:
    return s.kind == "speech" and s.character != KEEP_ORIGINAL


def step_translate(job: Job, log: Log) -> None:
    segs = job.load_segments()
    todo = [i for i, s in enumerate(segs) if _to_dub(s) and not s.translated]
    if not todo:
        return
    log(f"Writing the Hindi script for {len(todo)} lines (Claude)")
    size = settings.translate_chunk
    for start in range(0, len(todo), size):
        idxs = todo[start:start + size]
        lines = []
        for i in idxs:
            s = segs[i]
            lines.append({"id": s.id, "character": s.character,
                          "sounds": s.features.get("sounds", ""),
                          "phrases": [{"sec": round(p["end"] - p["start"], 2), "en": p["text"],
                                       "target_chars": t}
                                      for p, t in zip(s.phrases, _phrase_targets(job.state.group, s))]})
        prev = [{"character": s.character, "en": s.text, "hi": s.hindi}
                for s in segs[:idxs[0]] if s.translated][-6:]
        result = translate.translate_batch(lines, job.state.context, prev)
        for i in idxs:
            r = result[segs[i].id]
            segs[i].emotion = r["emotion"]
            for p, h in zip(segs[i].phrases, r["phrases"]):
                p["hindi"] = h
        job.save_segments(segs)
        job.state.progress = min(1.0, (start + size) / len(todo))
        log(f"  script {min(start + size, len(todo))}/{len(todo)} lines")
    _fit_script(job, segs, todo, log)


def _phrase_targets(group: str, s: Segment) -> list[int]:
    rate = characters.voice_rate(characters.voice_for(group, s.character) if s.character else None)
    return [max(3, round((p["end"] - p["start"]) * rate)) for p in s.phrases]


def _fit_script(job: Job, segs: list[Segment], idxs: list[int], log: Log, rounds: int = 2) -> None:
    """Check every Hindi phrase against its mouth window and send the ones that are
    off back to Claude with exact numbers. Free: nothing has been recorded yet."""
    for rnd in range(rounds):
        bad = []
        for i in idxs:
            s = segs[i]
            t = _phrase_targets(job.state.group, s)
            if any(not (0.85 <= len(p["hindi"]) / tt <= 1.18) and abs(len(p["hindi"]) - tt) > 3
                   for p, tt in zip(s.phrases, t)):
                bad.append({"id": s.id, "character": s.character,
                            "phrases": [{"en": p["text"], "hindi": p["hindi"], "chars": len(p["hindi"]),
                                         "target_chars": tt} for p, tt in zip(s.phrases, t)]})
        if not bad:
            return
        log(f"  fitting {len(bad)} lines to the lip timing (round {rnd + 1})")
        by_id = {s.id: s for s in segs}
        for start in range(0, len(bad), settings.translate_chunk):
            result = translate.fit_batch(bad[start:start + settings.translate_chunk], job.state.context)
            for sid, phrases in result.items():
                for p, h in zip(by_id[sid].phrases, phrases):
                    p["hindi"] = h
        job.save_segments(segs)


# ============================================================ 6. estimate credits
def _line_text(s: Segment) -> str:
    tags = "".join(f"[{e}] " for e in s.emotion) if (el.is_expressive() and settings.emotions) else ""
    return tags + " ".join(p["hindi"] for p in s.phrases)


def _tts_work(group: str, segs: list[Segment]) -> list[tuple[Segment, str]]:
    out = []
    for s in segs:
        if not _to_dub(s) or not s.translated:
            continue
        voice = characters.voice_for(group, s.character) if s.character else None
        if not voice:
            raise Paused(f"Line {s.id} has no voice (character: {s.character}).")
        out.append((s, voice))
    return out


def estimate(job: Job) -> dict:
    segs = job.load_segments()
    work = _tts_work(job.state.group, segs)
    new = [(s, v) for s, v in work if not el.is_cached(_line_text(s), v)]
    chars = sum(len(_line_text(s)) for s, _ in new)
    credits = sum(el.estimate_credits(_line_text(s)) for s, v in new)
    est = {"lines": len(work), "cached_lines": len(work) - len(new), "new_lines": len(new),
           "characters": chars, "credits": credits, "model": settings.tts_model}
    if credits and not settings.mock_elevenlabs:
        try:
            est["remaining_on_plan"] = el.credits_remaining()
        except Exception as e:  # noqa: BLE001 - informational only
            est["remaining_on_plan"] = f"unknown ({e})"
    return est


def step_estimate(job: Job, log: Log) -> None:
    est = estimate(job)
    job.state.estimate = est
    job.save()
    log(f"Voices: {est['new_lines']} lines to record, {est['cached_lines']} already recorded, "
        f"up to ~{est['credits']} credits")
    if getattr(job, "approve", False) or job.state.output:
        job.state.script_approved = True  # approved now, or reviewed before the first video
        job.save()
    if settings.review_script and not job.state.script_approved and est["new_lines"]:
        raise NeedsReview(f"The Hindi script is ready. Check it, then record the voices "
                          f"(about {est['credits']:,} credits).")
    remaining = est.get("remaining_on_plan")
    if isinstance(remaining, int) and est["credits"] > remaining:
        raise Paused(f"Needs ~{est['credits']} credits but your plan has {remaining} left.")
    if getattr(job, "approve", False) and est["credits"]:
        # headroom for lines that get rewritten to fit the mouth and re-recorded
        job.state.approved_credits = int(est["credits"] * 1.3) + 50
        job.save()
        log(f"Approved up to {job.state.approved_credits} credits for this video")
    allowed = max(settings.max_credits_per_run, job.state.approved_credits)
    if est["credits"] > allowed:
        raise Paused(f"Recording the voices needs up to ~{est['credits']:,} credits, "
                     f"above your limit of {allowed:,}.")


# ============================================================ 7. record + fit to the mouth
def _decode(mp3: Path) -> np.ndarray:
    fd, name = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    wav = Path(name)
    audio.ffmpeg("-i", mp3, "-ac", "1", "-ar", SR, wav)
    y = audio.read_mono(wav)
    wav.unlink()
    return y


def _trim(y: np.ndarray, pad: float = 0.02) -> np.ndarray:
    if not len(y):
        return y
    hop = int(0.01 * SR)
    frames = np.array([np.sqrt(np.mean(y[i:i + hop] ** 2)) for i in range(0, len(y), hop)])
    thr = max(frames.max() * 0.03, 1e-4)
    on = np.where(frames > thr)[0]
    if not len(on):
        return y
    a = max(0, on[0] * hop - int(pad * SR))
    b = min(len(y), (on[-1] + 1) * hop + int(pad * SR))
    return y[a:b]


def _split(y: np.ndarray, align: dict | None, prefix_len: int, texts: list[str]) -> list[np.ndarray]:
    """Cut one recorded line back into its phrases using character timestamps."""
    if len(texts) == 1:
        return [_trim(y)]
    bounds = []
    chars = (align or {}).get("characters") or []
    starts = (align or {}).get("character_start_times_seconds") or []
    ends = (align or {}).get("character_end_times_seconds") or []
    expected_len = prefix_len + sum(len(t) for t in texts) + len(texts) - 1
    if chars and len(chars) == expected_len:
        off = prefix_len
        for i, t in enumerate(texts):
            if i:
                prev_end = ends[off - 2]          # last char of the previous phrase (before the space)
                bounds.append((prev_end + starts[off]) / 2)
            off += len(t) + 1
    else:  # no timing (mock voices): split proportionally to text length
        y = _trim(y)
        total = len(y) / SR
        n = sum(len(t) for t in texts) or 1
        acc = 0
        for t in texts[:-1]:
            acc += len(t)
            bounds.append(total * acc / n)
    cuts = [0] + [int(b * SR) for b in bounds] + [len(y)]
    return [_trim(y[cuts[i]:cuts[i + 1]]) for i in range(len(texts))]


def _stretch(y: np.ndarray, speed: float, out: Path) -> np.ndarray:
    tmp = out.with_suffix(".in.wav")
    audio.write_wav(tmp, y)
    if abs(speed - 1) > 0.01:
        audio.ffmpeg("-i", tmp, "-af", f"atempo={speed:.4f}", "-ac", "1", "-ar", SR, out)
        tmp.unlink()
    else:
        tmp.replace(out)
    return audio.read_mono(out)


def _groups(s: Segment, next_start: float) -> list[dict]:
    """Phrases placed as units. Tiny phrases (a lone "Hey," or "No.") are merged
    with their neighbour: no Hindi word fits in 0.2 s. Each group may run a little
    into the silence after it ("spill") before anything is sped up."""
    groups: list[dict] = []
    for k, p in enumerate(s.phrases):
        dur = p["end"] - p["start"]
        if groups and p["start"] - groups[-1]["end"] < 0.6 and (
                dur < 0.45 or groups[-1]["end"] - groups[-1]["start"] < 0.45):
            groups[-1]["idx"].append(k)
            groups[-1]["end"] = p["end"]
        else:
            groups.append({"idx": [k], "start": p["start"], "end": p["end"]})
    for gi, g in enumerate(groups):
        nxt = groups[gi + 1]["start"] if gi + 1 < len(groups) else next_start
        g["window"] = max(0.15, g["end"] - g["start"])
        g["spill"] = max(0.0, min(0.35, nxt - g["end"] - 0.08))
        ps = [s.phrases[k] for k in g["idx"]]
        g["text"] = " ".join(p["hindi"] for p in ps)
        w = np.array([max(0.05, p["end"] - p["start"]) for p in ps])
        r = np.array([p.get("rms", -30.0) for p in ps])
        g["rms"] = float(10 * np.log10(np.sum(w * 10 ** (r / 10)) / np.sum(w)))
    return groups


def _record(s: Segment, voice: str, budget: el.CreditBudget, prev_t: str, next_t: str,
            groups: list[dict]):
    text = _line_text(s)
    clip, align = el.text_to_speech(text, voice, budget, prev_t, next_t)
    prefix = len(text) - len(" ".join(p["hindi"] for p in s.phrases))
    pieces = _split(_decode(clip), align, prefix, [g["text"] for g in groups])
    return clip, pieces


def _plan(length: float, g: dict) -> tuple[float, str]:
    """Speed for one group and how well it fits the mouth."""
    w, spill = g["window"], g["spill"]
    if length > w:
        speed = 1.0 if length <= w + spill else min(length / (w + spill), settings.max_speedup)
        # nudge long phrases a little toward the mouth window even when spill allows it
        speed = max(speed, min(length / w, 1.06))
    else:
        speed = max(length / w, settings.min_speed)
    final = length / speed
    if final > w + spill + 0.05:
        fit = "long"
    elif final < 0.8 * w and w - final > 0.25:
        fit = "short"
    elif speed > 1.12:
        fit = "fast"
    elif speed < 0.9:
        fit = "slow"
    else:
        fit = "ok"
    return speed, fit


SYNC_ORDER = ["ok", "slow", "fast", "short", "long"]


def step_synthesize(job: Job, log: Log) -> None:
    segs = job.load_segments()
    budget = el.CreditBudget(max(settings.max_credits_per_run, job.state.approved_credits))
    work = {s.id: v for s, v in _tts_work(job.state.group, segs)}
    log(f"Recording {len(work)} Hindi lines (already-recorded lines are free)")
    job.clips_dir.mkdir(exist_ok=True)
    by_id = {s.id: i for i, s in enumerate(segs)}
    starts = [s.start for s in segs]
    used_before = None
    if not settings.mock_elevenlabs:
        try:
            used_before = int(el.subscription().get("character_count", 0))
        except Exception:  # noqa: BLE001
            pass
    raw_spent = 0
    done = 0
    try:
        for s in segs:
            if s.id not in work:
                s.tts_file, s.pieces, s.sync = None, [], ""
                continue
            i, voice = by_id[s.id], work[s.id]
            cached = str(el.tts_cache_path(_line_text(s), voice))
            if s.tts_file == cached and s.pieces and all(Path(p["file"]).exists() for p in s.pieces):
                done += 1
                continue
            next_start = next((t for t in starts[i + 1:] if t > s.end), job.state.duration or s.end + 2)
            prev_t = next((p.hindi for p in reversed(segs[:i]) if p.translated), "")
            next_t = next((n.hindi for n in segs[i + 1:] if n.translated), "")
            groups = _groups(s, next_start)
            was_cached = el.is_cached(_line_text(s), voice)
            clip, pieces = _record(s, voice, budget, prev_t, next_t, groups)
            raw_spent += 0 if was_cached else el.raw_credits(_line_text(s))
            plans = [_plan(len(y) / SR, g) for y, g in zip(pieces, groups)]

            bad = any(f in ("long", "short") for _, f in plans)
            if bad and settings.shorten_retry and "refit" not in s.note and "edited" not in s.note:
                targets = []
                for k, p in enumerate(s.phrases):
                    gi = next(n for n, g in enumerate(groups) if k in g["idx"])
                    g, y = groups[gi], pieces[gi]
                    ideal = g["window"] + g["spill"] * 0.5
                    targets.append(max(2, round(len(p["hindi"]) * ideal / max(len(y) / SR, 0.1))))
                new = translate.refit([p["text"] for p in s.phrases], [p["hindi"] for p in s.phrases],
                                      targets, s.character, job.state.context)
                if new != [p["hindi"] for p in s.phrases]:
                    log(f"  line {s.id}: rewrote to fit the lips")
                    for p, h in zip(s.phrases, new):
                        p["hindi"] = h
                    s.note = (s.note + " refit").strip()
                    groups = _groups(s, next_start)
                    was_cached = el.is_cached(_line_text(s), voice)
                    clip, pieces = _record(s, voice, budget, prev_t, next_t, groups)
                    raw_spent += 0 if was_cached else el.raw_credits(_line_text(s))
                    plans = [_plan(len(y) / SR, g) for y, g in zip(pieces, groups)]

            characters.record_rate(voice, len(s.hindi), sum(len(y) for y in pieces) / SR)

            s.pieces = []
            for k, (g, y, (speed, fit)) in enumerate(zip(groups, pieces, plans)):
                out = job.clips_dir / f"{s.id:05d}_{k}.wav"
                y2 = _stretch(y, speed, out)
                gain = float(np.clip(g["rms"] - _db(_trim(y2)), -15, 12)) if (
                    settings.match_loudness and len(y2)) else 0.0
                s.pieces.append({"file": str(out), "start": g["start"], "dur": round(len(y2) / SR, 3),
                                 "speed": round(speed, 3), "gain_db": round(gain, 1), "fit": fit})
            s.sync = max((f for _, f in plans), key=SYNC_ORDER.index)
            s.tts_file = str(el.tts_cache_path(_line_text(s), voice))
            done += 1
            job.state.progress = done / max(1, len(work))
            if done % 5 == 0:
                job.save_segments(segs)
                job.save()
                log(f"  {done}/{len(work)} lines recorded")
    finally:
        job.save_segments(segs)
        actual = None
        if used_before is not None and raw_spent:
            try:
                actual = int(el.subscription().get("character_count", 0)) - used_before
                el.record_billing(actual, raw_spent)
            except Exception:  # noqa: BLE001
                pass
        job.state.credits_spent += actual if actual is not None else budget.spent
        job.save()
    log(f"All lines recorded ({actual if actual is not None else budget.spent} credits this run)")


# ============================================================ 8. mix + mux
def _fade(y: np.ndarray, ms: float = 8) -> np.ndarray:
    n = min(len(y) // 2, int(ms / 1000 * SR))
    if n > 0:
        y = y.copy()
        ramp = np.linspace(0, 1, n, dtype=np.float32)
        y[:n] *= ramp
        y[-n:] *= ramp[::-1]
    return y


def _effort_regions(job: Job, segs: list[Segment]) -> list[tuple[float, float]]:
    """Voice sounds that aren't dialogue (breaths, grunts, laughs) outside dubbed lines."""
    y, sr = sf.read(str(job.vocals16k), dtype="float32")
    hop = int(0.02 * sr)
    env = np.array([np.sqrt(np.mean(y[i:i + hop] ** 2)) for i in range(0, len(y), hop)])
    thr = max(float(np.percentile(env, 50)) * 4, 10 ** (-40 / 20))
    active = env > thr
    for s in segs:  # never near dialogue (dubbed or kept)
        if s.kind == "speech":
            active[max(0, int((s.start - 0.3) / 0.02)):int((s.end + 0.3) / 0.02)] = False
    regions, start = [], None
    for k, a in enumerate(np.append(active, False)):
        if a and start is None:
            start = k
        elif not a and start is not None:
            a_s, b_s = start * 0.02, k * 0.02
            if 0.15 <= b_s - a_s <= 2.0:
                regions.append((a_s, b_s))
            start = None
    return regions


def step_mix(job: Job, log: Log) -> None:
    log("Mixing the Hindi voices with the original music and sound effects")
    segs = job.load_segments()
    bg = audio.read_stereo(job.background_wav)
    n = len(bg)
    dub = np.zeros(n, dtype=np.float32)
    active = np.zeros(n, dtype=np.float32)
    vocals = audio.read_mono(job.vocals_wav)

    def put(y: np.ndarray, t: float):
        a = int(t * SR)
        b = min(a + len(y), n)
        if b > a:
            dub[a:b] += y[: b - a]
            active[a:b] = 1

    keep = [(s.start - 0.05, s.end + 0.05) for s in segs
            if s.kind == "effort" or s.character == KEEP_ORIGINAL]
    if settings.keep_efforts:
        keep += _effort_regions(job, segs)
    for a, b in keep:
        a = max(0.0, a)
        put(_fade(vocals[int(a * SR):min(n, int(b * SR))], 15), a)

    for s in segs:
        for p in s.pieces:
            if Path(p["file"]).exists():
                y = audio.read_mono(Path(p["file"])) * (10 ** (p["gain_db"] / 20))
                put(_fade(y), p["start"])

    mix = bg.copy()
    if settings.duck_db > 0:
        ramp = int(0.15 * SR)
        smooth = np.convolve(active, np.ones(ramp, dtype=np.float32) / ramp, mode="same")
        mix *= (10 ** (-settings.duck_db * smooth / 20))[:, None]
    mix += dub[:, None]
    peak = float(np.abs(mix).max() or 1.0)
    if peak > 0.99:
        mix /= peak / 0.99
    mix_wav = job.dir / "mix.wav"
    audio.write_wav(mix_wav, mix)

    job.output_dir.mkdir(exist_ok=True)
    out = job.output_dir / f"{Path(job.state.video).stem}_hindi.mp4"
    log("Rendering the final video")
    audio.ffmpeg("-i", job.state.video, "-i", mix_wav, "-map", "0:v:0", "-map", "1:a:0",
                 "-c:v", "copy", "-af", f"loudnorm=I={settings.target_lufs}:TP=-1.5:LRA=11",
                 "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", out)
    job.state.output = str(out)
    job.save()
    log("Your Hindi dub is ready")


STEP_FUNCS = {"extract": step_extract, "separate": step_separate, "transcribe": step_transcribe,
              "speakers": step_speakers, "translate": step_translate, "estimate": step_estimate,
              "synthesize": step_synthesize, "mix": step_mix}


def run(job: Job, log: Log = print, approve: bool = False) -> str:
    """Run every unfinished step. Returns the final status."""
    job.approve = approve  # read by step_estimate

    def jlog(msg: str) -> None:
        job.state.message = msg.strip()
        job.state.log.append(msg)
        job.save()
        log(msg)

    job.set_status("running", "Starting")
    try:
        for step in STEPS:
            # speakers/estimate always re-check (they're cheap and gate paid steps)
            if step in job.state.done_steps and step not in ("speakers", "estimate"):
                continue
            job.state.step, job.state.progress = step, 0.0
            job.save()
            STEP_FUNCS[step](job, jlog)
            if step not in job.state.done_steps:
                job.state.done_steps.append(step)
            job.save()
    except Paused as p:
        status = "needs_approval" if "credit" in str(p) else "needs_voices"
        job.state.log.append(f"Paused: {p}")
        job.set_status(status, str(p))
        log(f"PAUSED: {p}")
        return status
    except NeedsReview as r:
        job.state.log.append(str(r))
        job.set_status("needs_review", str(r))
        log(f"REVIEW: {r}  (approve with: dubbit resume {job.id} --approve)")
        return "needs_review"
    except claude.ClaudeLimit as c:
        job.state.log.append(f"Paused: {c}")
        job.set_status("claude_limit", str(c))
        log(f"PAUSED: {c}")
        return "claude_limit"
    except el.BudgetExceeded as b:
        job.state.log.append(f"Paused: {b}")
        job.set_status("needs_approval", str(b))
        log(f"PAUSED: {b}")
        return "needs_approval"
    except Exception as e:  # noqa: BLE001
        (job.dir / "error.log").write_text(traceback.format_exc())
        job.state.log.append(f"Error: {e}")
        job.set_status("error", f"{type(e).__name__}: {e}")
        log(f"ERROR: {e} (details in {job.dir / 'error.log'})")
        return "error"
    job.state.step, job.state.progress = "done", 1.0
    job.set_status("done", "Your Hindi dub is ready")
    return "done"


# ============================================================ edits from the script editor
def _word_times(job: Job, p: dict) -> list[tuple[float, float]] | None:
    """Start/end of each word of a phrase, from the transcript (None if they don't line up)."""
    tr = job.dir / "transcript.json"
    if not tr.exists():
        return None
    ws = [w for w in json.loads(tr.read_text()).get("words", [])
          if w.get("type") == "word" and p["start"] - 0.02 <= float(w.get("start") or 0) <= p["end"] + 0.02]
    if len(ws) != len(p["text"].split()):
        return None
    return [(float(w["start"]), float(w["end"])) for w in ws]


def _split_phrase(job: Job, p: dict, word: int) -> tuple[dict, dict]:
    toks = p["text"].split()
    times = _word_times(job, p)
    if times:
        end1, start2 = times[word - 1][1], times[word][0]
    else:  # no word timings: split in proportion to the letters
        frac = len(" ".join(toks[:word])) / max(1, len(p["text"]))
        end1 = start2 = p["start"] + (p["end"] - p["start"]) * frac
    a = {**p, "end": round(end1, 3), "text": " ".join(toks[:word]), "hindi": ""}
    b = {**p, "start": round(start2, 3), "text": " ".join(toks[word:]), "hindi": ""}
    return a, b


def split_line(job: Job, seg_id: int, at: int, word: int = 0) -> int:
    """Split a line in two where the speaker changes: before word `word` of phrase
    `at` (word 0 = between phrases). Returns the new line's id. Free: nothing is
    transcribed again."""
    import dataclasses
    segs = job.load_segments()
    i = next((k for k, s in enumerate(segs) if s.id == seg_id), None)
    if i is None:
        raise KeyError(f"No line {seg_id}")
    s = segs[i]
    if not 0 <= at < len(s.phrases) or not 0 <= word < len(s.phrases[at]["text"].split()):
        raise ValueError("Pick a word to start the new line")
    if word:
        a, b = _split_phrase(job, s.phrases[at], word)
        s.phrases[at:at + 1] = [a, b]
        at += 1
    if at == 0:
        raise ValueError("Pick a word after the first one")
    first, second = s.phrases[:at], s.phrases[at:]
    b = dataclasses.replace(s, id=max(x.id for x in segs) + 1, start=second[0]["start"], end=s.end,
                            text=" ".join(p["text"] for p in second), phrases=[dict(p) for p in second],
                            emotion=list(s.emotion), features={}, tts_file=None, pieces=[], sync="")
    s.phrases, s.end = first, first[-1]["end"]
    s.text = " ".join(p["text"] for p in first)
    s.tts_file, s.pieces, s.sync = None, [], ""
    segs.insert(i + 1, b)
    analyse_delivery(job, segs)  # loudness/pitch/pace for the two new lines
    job.save_segments(segs)
    if "estimate" in job.state.done_steps:
        job.invalidate_from("estimate")
    return b.id


def edit_line(job: Job, seg_id: int, phrases: list[str] | None = None,
              emotion: list[str] | None = None, character: str | None = None,
              keep_original: bool | None = None) -> None:
    segs = job.load_segments()
    for s in segs:
        if s.id != seg_id:
            continue
        if phrases is not None and len(phrases) == len(s.phrases):
            if [p["hindi"] for p in s.phrases] != [h.strip() for h in phrases]:
                for p, h in zip(s.phrases, phrases):
                    p["hindi"] = h.strip()
                s.note = (s.note.replace("refit", "") + " edited").strip()
        if emotion is not None:
            s.emotion = translate._clean_emotions(emotion)
        if character is not None:
            character = character.strip()
            if not character:  # back to whoever the speaker is
                new = job.state.speakers.get(s.speaker, {}).get("character")
                note = s.note.replace("manual-character", "").strip()
            else:
                new, note = character, s.note if _manual(s) else (s.note + " manual-character").strip()
            if new != s.character and "edited" not in s.note:
                for p in s.phrases:  # rewrite the Hindi for the new character (verbs change with gender)
                    p["hindi"] = ""
            s.character, s.note = new, note
        if keep_original is not None:
            s.kind = "effort" if keep_original else "speech"
        s.pieces = []
    job.save_segments(segs)
    # Only the changed line is re-recorded; everything else comes from cache.
    if any(_to_dub(s) and not s.translated for s in segs):
        job.invalidate_from("translate")
    elif "estimate" in job.state.done_steps:
        job.invalidate_from("estimate")
