"""Studio: dub a video with your own voice, then change it into each character's voice.

A studio project lives in studio/<id>/:
    project.json   the timeline (videos, tracks, recordings) and settings
    stems/         dialogue / music+effects of the parts you split
    rec/           your recordings (44.1 kHz mono wav)
    conv/          the same recordings in the character's voice
    orig/          original audio of parts that are not split (made when exporting)
    out/           the exported video

The timeline:
  * clips     videos one after another (a clip is a source video between `in` and `out`)
  * dialogue  the actors' voices of split clips                     } one setting each:
  * bgm       music & effects of split clips, original audio of others } vol / mute / solo
  * tracks    one per character: your recordings ("regions") and the voice to change them to

Recordings are pinned to the video under them: cutting, moving or putting a video in
front moves them along, so a line stays on its mouth movements.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import soundfile as sf
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from . import audio, characters, elevenlabs as el, groups
from .audio import SR
from .config import settings

ROOT = settings.studio_dir


def _move_old_projects() -> None:
    """Studio projects used to live in studio/; they now sit in jobs/ with the other projects."""
    old = settings.root / "studio"
    if not old.is_dir() or old.resolve() == ROOT.resolve():
        return
    for d in old.iterdir():
        if (d / "project.json").exists():
            dest, n = ROOT / d.name, 2
            while dest.exists():
                dest, n = ROOT / f"{d.name}-{n}", n + 1
            shutil.move(str(d), str(dest))
            if dest.name != d.name:
                p = json.loads((dest / "project.json").read_text())
                p["id"] = dest.name
                (dest / "project.json").write_text(json.dumps(p, ensure_ascii=False, indent=1))
    (old / ".DS_Store").unlink(missing_ok=True)  # Finder's own file
    try:
        old.rmdir()  # only if nothing else is in it
    except OSError:
        pass


_move_old_projects()
PEAKS_PER_SEC = 50
COLORS = ["#e8590c", "#1d4ed8", "#15803d", "#9333ea", "#c2410c", "#0e7490", "#be185d", "#4d7c0f"]
_locks: dict[str, threading.RLock] = {}
_tasks: dict[str, threading.Thread] = {}


# =================================================================== storage
def _lock(pid: str) -> threading.RLock:
    return _locks.setdefault(pid, threading.RLock())


def _dir(pid: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", pid or ""):
        raise HTTPException(404, "No such studio project")
    return ROOT / pid


def load(pid: str) -> dict:
    f = _dir(pid) / "project.json"
    if not f.exists():
        raise HTTPException(404, "No such studio project")
    return json.loads(f.read_text())


def save(p: dict) -> None:
    p["updated"] = time.time()
    d = _dir(p["id"])
    tmp = d / "project.json.tmp"
    tmp.write_text(json.dumps(p, ensure_ascii=False, indent=1))
    tmp.replace(d / "project.json")


class edit:
    """with edit(pid) as p: change p; it is saved at the end (one writer at a time)."""

    def __init__(self, pid: str):
        self.pid = pid

    def __enter__(self) -> dict:
        _lock(self.pid).acquire()
        try:
            self.p = load(self.pid)
        except Exception:
            _lock(self.pid).release()
            raise
        return self.p

    def __exit__(self, exc_type, *_):
        try:
            if exc_type is None:
                save(self.p)
        finally:
            _lock(self.pid).release()


def _new_id(p: dict, prefix: str) -> str:
    p["next"] = p.get("next", 1) + 1
    return f"{prefix}{p['next']}"


def create(title: str, group: str = "") -> dict:
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", title).strip("-")[:40] or "studio"
    pid, n = base, 2
    while (ROOT / pid).exists() or (settings.jobs_dir / pid).exists():
        pid, n = f"{base}-{n}", n + 1
    (ROOT / pid).mkdir(parents=True)
    now = time.time()
    p = {"id": pid, "title": title.strip() or pid, "group": group if group and groups.exists(group) else groups.default_id(),
         "created": now, "updated": now, "next": 1, "sources": {}, "clips": [], "stems": [],
         "base": {"dialogue": {"vol": 1.0, "mute": False, "solo": False},
                  "bgm": {"vol": 1.0, "mute": False, "solo": False}},
         "tracks": [], "regions": [], "denoise": False, "output": "", "task": None}
    save(p)
    return p


def is_studio(pid: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_-]+", pid or "")) and (ROOT / pid / "project.json").exists()


def make_thumb(pid: str, p: dict) -> None:
    """Picture for the project list: a frame of the first video."""
    if not p["clips"]:
        return
    c = p["clips"][0]
    sig = f"{c['src']}:{c['in']}"
    f = _dir(pid) / "thumb.jpg"
    if p.get("thumb_of") == sig and f.exists():
        return
    try:
        at = c["in"] + min(10.0, clip_len(c) / 3)
        audio.ffmpeg("-ss", f"{at:.2f}", "-i", p["sources"][c["src"]]["path"], "-frames:v", "1", "-vf", "scale=480:-2", f)
        p["thumb_of"] = sig
    except RuntimeError:
        pass


def summary(p: dict) -> dict:
    """The project as the project list shows it (next to text-to-speech projects)."""
    t = p.get("task") or {}
    running = busy(p["id"])
    if p["clips"] and not (_dir(p["id"]) / "thumb.jpg").exists():
        make_thumb(p["id"], dict(p))  # projects made before pictures existed
    if running:
        status = "running"
    elif t.get("error") and t.get("done"):
        status = "studio_error"
    else:
        status = "studio"
    return {"id": p["id"], "kind": "studio", "name": p["title"], "status": status,
            "message": (t.get("error") or t.get("message") or "") if (running or t.get("error")) else "",
            "progress": t.get("progress", 0) if running else 0, "step": t.get("kind", ""),
            "duration": round(total(p), 2), "created": p.get("created", 0), "updated": p.get("updated", 0),
            "has_thumb": (_dir(p["id"]) / "thumb.jpg").exists(), "group": p.get("group"), "order": p.get("order"),
            "recordings": len(p["regions"]), "characters": len(p["tracks"]),
            "has_output": bool(p.get("output")), "youtube_id": (p.get("youtube") or {}).get("id", ""), "pending_changes": False}


def all_projects() -> list[dict]:
    out = []
    for d in ROOT.iterdir() if ROOT.exists() else []:
        if (d / "project.json").exists():
            try:
                out.append(json.loads((d / "project.json").read_text()))
            except ValueError:
                pass
    return sorted(out, key=lambda p: -p.get("updated", 0))


# =================================================================== timeline
def clip_len(c: dict) -> float:
    return c["out"] - c["in"]


def starts(p: dict) -> list[float]:
    t, out = 0.0, []
    for c in p["clips"]:
        out.append(t)
        t += clip_len(c)
    return out


def total(p: dict) -> float:
    return sum(clip_len(c) for c in p["clips"])


def stem_for(p: dict, src: str, a: float, b: float) -> dict | None:
    for s in p["stems"]:
        if s["src"] == src and s["a"] <= a + 1e-3 and s["b"] >= b - 1e-3:
            return s
    return None


def is_split(p: dict, c: dict) -> bool:
    return not c.get("original") and stem_for(p, c["src"], c["in"], c["out"]) is not None


def _anchors(p: dict) -> dict:
    """Where each recording sits in the source videos (to keep it there when clips change)."""
    out = {}
    st = starts(p)
    for r in p["regions"]:
        for c, s in zip(p["clips"], st):
            if s - 1e-6 <= r["start"] < s + clip_len(c):
                out[r["id"]] = (c["id"], c["src"], c["in"] + r["start"] - s)
                break
    return out


def _reanchor(p: dict, anchors: dict) -> None:
    st = starts(p)
    for r in p["regions"]:
        a = anchors.get(r["id"])
        if not a:
            continue
        cid, src, t = a
        best = None
        for c, s in zip(p["clips"], st):
            if c["src"] == src and c["in"] - 1e-6 <= t < c["out"]:
                if best is None or c["id"] == cid:
                    best = (c, s)
        if best:
            r["start"] = round(best[1] + t - best[0]["in"], 4)
            r.pop("orphan", None)
        else:
            r["orphan"] = True  # its video was cut away


class clip_edit(edit):
    """Like edit(), and recordings follow their video."""

    def __enter__(self) -> dict:
        p = super().__enter__()
        self.anchors = _anchors(p)
        return p

    def __exit__(self, exc_type, *rest):
        if exc_type is None:
            p = self.p
            p["clips"] = [c for c in p["clips"] if clip_len(c) > 0.05]
            _reanchor(p, self.anchors)
            gc(p["id"], p)
            make_thumb(p["id"], p)
        return super().__exit__(exc_type, *rest)


def probe(path: Path) -> dict:
    out = audio.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)])
    d = json.loads(out)
    v = next((s for s in d.get("streams", []) if s.get("codec_type") == "video"), None)
    a = next((s for s in d.get("streams", []) if s.get("codec_type") == "audio"), None)
    if not v:
        raise ValueError("This file has no video")
    fps = 30.0
    try:
        n, m = (v.get("avg_frame_rate") or v.get("r_frame_rate") or "30/1").split("/")
        fps = float(n) / float(m) if float(m) else 30.0
    except (ValueError, ZeroDivisionError):
        pass
    return {"duration": float(d["format"].get("duration") or v.get("duration") or 0),
            "width": int(v.get("width") or 0), "height": int(v.get("height") or 0),
            "fps": round(fps, 3), "vcodec": v.get("codec_name"), "has_audio": bool(a),
            "container": Path(path).suffix.lower().lstrip(".")}


def add_source(p: dict, path: str) -> str:
    src = Path(path).expanduser()
    if not src.exists():
        raise HTTPException(400, f"File not found: {src}")
    src = src.resolve()
    for sid, s in p["sources"].items():
        if s["path"] == str(src):
            return sid
    try:
        info = probe(src)
    except (RuntimeError, ValueError) as e:
        raise HTTPException(400, f"Can’t read this video: {e}")
    sid = _new_id(p, "s")
    p["sources"][sid] = {"path": str(src), "name": src.stem, **info}
    return sid


# =================================================================== audio files
def _peaks_file(wav: Path) -> Path:
    return wav.with_suffix(".peaks")


def peaks(wav: Path) -> bytes:
    """Loudness outline (0-255, 50 per second) for drawing a waveform."""
    pf = _peaks_file(wav)
    if pf.exists() and pf.stat().st_mtime >= wav.stat().st_mtime:
        return pf.read_bytes()
    hop = SR // PEAKS_PER_SEC
    out = []
    with sf.SoundFile(str(wav)) as f:
        while True:
            x = f.read(hop * PEAKS_PER_SEC * 60, dtype="float32", always_2d=True)
            if not len(x):
                break
            m = np.abs(x).max(axis=1)
            n = len(m) // hop * hop
            blocks = m[:n].reshape(-1, hop).max(axis=1) if n else np.zeros(0, np.float32)
            if len(m) > n:
                blocks = np.append(blocks, m[n:].max())
            out.append(blocks)
    v = np.concatenate(out) if out else np.zeros(0, np.float32)
    b = (np.sqrt(np.clip(v, 0, 1)) * 255).astype(np.uint8).tobytes()
    pf.write_bytes(b)
    return b


def read_part(wav: Path, start: float, dur: float, channels: int) -> np.ndarray:
    """`dur` seconds of `wav` from `start` (zeros past its end), as float32 [n, channels]."""
    n = max(0, int(round(dur * SR)))
    out = np.zeros((n, channels), np.float32)
    if n == 0 or not wav.exists():
        return out
    with sf.SoundFile(str(wav)) as f:
        a = int(round(start * SR))
        if a >= f.frames:
            return out
        f.seek(max(0, a))
        x = f.read(min(n, f.frames - a), dtype="float32", always_2d=True)
    if channels == 2 and x.shape[1] == 1:
        x = np.repeat(x, 2, axis=1)
    elif channels == 1 and x.shape[1] > 1:
        x = x.mean(axis=1, keepdims=True)
    out[: len(x)] = x[:, :channels]
    return out


_peak_jobs: set[str] = set()


def src_peaks_path(pid: str, sid: str) -> Path:
    return _dir(pid) / "peaks" / f"{sid}.peaks"


def make_src_peaks(pid: str, sid: str, path: str) -> None:
    """Waveform of a whole video's sound, written as it goes (an 11-hour video takes a few minutes)."""
    key = f"{pid}/{sid}"
    out = src_peaks_path(pid, sid)
    if key in _peak_jobs or out.exists():
        return
    _peak_jobs.add(key)

    def work():
        try:
            out.parent.mkdir(exist_ok=True)
            part = out.with_suffix(".part")
            rate = 4000
            hop = rate // PEAKS_PER_SEC
            proc = subprocess.Popen(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", str(rate),
                                     "-f", "s16le", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            buf = b""
            with open(part, "wb") as f:
                while True:
                    chunk = proc.stdout.read(hop * 2 * PEAKS_PER_SEC * 60)
                    if not chunk:
                        break
                    buf += chunk
                    n = len(buf) // (hop * 2) * (hop * 2)
                    x = np.frombuffer(buf[:n], np.int16).reshape(-1, hop).astype(np.int32)
                    buf = buf[n:]
                    m = np.abs(x).max(axis=1) / 32768.0
                    f.write((np.sqrt(np.clip(m, 0, 1)) * 255).astype(np.uint8).tobytes())
                    f.flush()
            if proc.wait() == 0 and _dir(pid).exists():
                part.replace(out)
        except Exception:  # noqa: BLE001
            pass
        finally:
            _peak_jobs.discard(key)

    threading.Thread(target=work, daemon=True).start()


# =================================================================== tasks
def busy(pid: str) -> bool:
    t = _tasks.get(pid)
    return bool(t and t.is_alive())


def _set_task(pid: str, **kw) -> None:
    with edit(pid) as p:
        t = p.get("task") or {}
        t.update(kw)
        p["task"] = t


def start_task(pid: str, kind: str, fn) -> None:
    if busy(pid):
        raise HTTPException(409, "Something is already running in this project. Wait for it to finish.")
    with edit(pid) as p:
        p["task"] = {"kind": kind, "progress": 0.0, "message": "Starting…", "error": "", "done": False,
                     "started": time.time()}

    def run():
        try:
            msg = fn(lambda frac, m=None: _set_task(pid, progress=round(float(frac), 4),
                                                    **({"message": m} if m else {})))
            _set_task(pid, progress=1.0, done=True, message=msg or "Done")
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            _set_task(pid, done=True, error=str(e) or e.__class__.__name__, message="Failed")

    t = threading.Thread(target=run, daemon=True)
    _tasks[pid] = t
    t.start()


# ----------------------------------------------------------------- separation
def _separate(pid: str, report) -> str:
    p = load(pid)
    todo = []
    for c in p["clips"]:
        if c.get("original") or stem_for(p, c["src"], c["in"], c["out"]):
            continue
        if any(x[0] == c["src"] and abs(x[1] - c["in"]) < 1e-3 and abs(x[2] - c["out"]) < 1e-3 for x in todo):
            continue
        todo.append((c["src"], c["in"], c["out"]))
    if not todo:
        return "Everything is already split"
    length = sum(b - a for _, a, b in todo)
    done = 0.0
    stems = _dir(pid) / "stems"
    stems.mkdir(exist_ok=True)
    for i, (sid, a, b) in enumerate(todo):
        src = p["sources"][sid]
        name = f"{sid}_{a:.2f}_{b:.2f}".replace(".", "-")
        dia, bgm = stems / f"{name}_dialogue.wav", stems / f"{name}_bgm.wav"
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "in.wav"
            report(done / length, f"Reading part {i + 1} of {len(todo)}…")
            if src.get("has_audio", True):
                audio.ffmpeg("-ss", f"{a:.3f}", "-i", src["path"], "-t", f"{b - a:.3f}", "-vn",
                             "-ac", "2", "-ar", SR, "-c:a", "pcm_s16le", wav)
            else:
                audio.ffmpeg("-f", "lavfi", "-i", f"anullsrc=r={SR}:cl=stereo", "-t", f"{b - a:.3f}",
                             "-c:a", "pcm_s16le", wav)
            ok = False
            for device in dict.fromkeys([settings.demucs_device, "cpu"]):
                cmd = [sys.executable, "-m", "dubbit.separate_worker", str(wav), str(dia) + ".part.wav",
                       str(bgm) + ".part.wav", "--model", settings.demucs_model, "--device", device]
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                        env={**os.environ, "PYTORCH_ENABLE_MPS_FALLBACK": "1"},
                                        cwd=str(settings.root))
                err: list[str] = []
                threading.Thread(target=lambda: err.extend(proc.stderr), daemon=True).start()
                for line in proc.stdout:
                    if line.startswith("PROGRESS"):
                        f = float(line.split()[1])
                        left = ""
                        el_ = time.time() - (load(pid).get("task") or {}).get("started", time.time())
                        frac = (done + f * (b - a)) / length
                        if frac > 0.02:
                            left = f" · about {_fmt_dur(el_ / frac - el_)} left"
                        report(frac, f"Splitting part {i + 1} of {len(todo)}{left}")
                if proc.wait() == 0:
                    ok = True
                    break
                report(done / length, f"Splitting on {device} failed, trying the CPU…")
            if not ok:
                raise RuntimeError("Demucs failed: " + "".join(err)[-400:])
        Path(str(dia) + ".part.wav").replace(dia)
        Path(str(bgm) + ".part.wav").replace(bgm)
        peaks(dia)
        peaks(bgm)
        with edit(pid) as q:
            q["stems"].append({"src": sid, "a": a, "b": b, "dialogue": str(dia.relative_to(_dir(pid))),
                               "bgm": str(bgm.relative_to(_dir(pid)))})
        done += b - a
    return f"Split {len(todo)} part{'s' if len(todo) > 1 else ''} into dialogue and music"


def _fmt_dur(s: float) -> str:
    s = max(0, int(s))
    if s >= 3600:
        return f"{s // 3600} h {s % 3600 // 60} min"
    if s >= 60:
        return f"{s // 60} min"
    return f"{s} s"


# ----------------------------------------------------------------- voice change
FRAME = 0.02
GAP = 0.25        # silence put between pieces of speech in one request
PACK_MAX = 270.0  # seconds per request (ElevenLabs takes up to 5 minutes)


def speech_parts(x: np.ndarray) -> list[tuple[int, int]]:
    """Sample ranges where you are speaking (the silence around them is not sent)."""
    hop = int(FRAME * SR)
    n = len(x) // hop
    if n == 0:
        return []
    rms = np.sqrt((x[: n * hop].reshape(n, hop) ** 2).mean(axis=1) + 1e-12)
    db = 20 * np.log10(rms)
    floor = np.percentile(db, 10)
    peak = db.max()
    if peak < -55:
        return []
    thr = max(-55.0, min(floor + 10, peak - 32))
    on = db > thr
    parts, i = [], 0
    while i < n:
        if on[i]:
            j = i
            while j < n and on[j]:
                j += 1
            parts.append([i, j])
            i = j
        else:
            i += 1
    merged: list[list[int]] = []
    for a, b in parts:  # join pieces with short pauses between them (keeps words whole)
        if merged and a - merged[-1][1] <= int(0.5 / FRAME):
            merged[-1][1] = b
        else:
            merged.append([a, b])
    pad = int(0.15 / FRAME)
    out = []
    for a, b in merged:
        if (b - a) * FRAME < 0.12:  # a click, not a word
            continue
        out.append((max(0, (a - pad) * hop), min(len(x), (b + pad) * hop)))
    joined: list[list[int]] = []
    for a, b in out:
        if joined and a <= joined[-1][1]:
            joined[-1][1] = max(joined[-1][1], b)
        else:
            joined.append([a, b])
    return [(a, b) for a, b in joined]


def _region_audio(pid: str, r: dict) -> np.ndarray:
    return read_part(_dir(pid) / r["file"], r.get("off", 0.0), r["dur"], 1)[:, 0]


def ready(p: dict, r: dict) -> bool:
    """The recording has been changed into its track's current voice.

    The changed file covers a stretch of your take (conv.off, conv.dur), so cutting or
    trimming a recording inside that stretch keeps it changed: nothing is paid again.
    """
    conv = r.get("conv") or {}
    if not conv or "off" not in conv:
        return False
    tr = next((t for t in p["tracks"] if t["id"] == r["track"]), {})
    off = r.get("off", 0.0)
    return (tr.get("voice_id") == conv.get("voice_id") and bool(conv.get("denoise")) == bool(p.get("denoise"))
            and conv["off"] <= off + 1e-3 and conv["off"] + conv["dur"] >= off + r["dur"] - 1e-3)


def _plan(pid: str, track_id: str, region_ids: list[str] | None = None) -> dict:
    """What converting a track would send: only the speech, packed into requests."""
    p = load(pid)
    tr = next((t for t in p["tracks"] if t["id"] == track_id), None)
    if tr is None:
        raise HTTPException(404, "No such track")
    if not tr.get("voice_id"):
        raise HTTPException(400, f"Choose a voice for {tr['name']} first")
    regs = [r for r in p["regions"] if r["track"] == track_id and (region_ids is None or r["id"] in region_ids)]
    todo, recorded, speech = [], 0.0, 0.0
    for r in regs:
        if ready(p, r) and (_dir(pid) / r["conv"]["file"]).exists():
            continue
        x = _region_audio(pid, r)
        parts = speech_parts(x)
        recorded += r["dur"]
        speech += sum(b - a for a, b in parts) / SR
        todo.append({"region": r["id"], "parts": parts})
    packs, cur, cur_len = [], [], 0.0
    for t in todo:
        for a, b in t["parts"]:
            ln = (b - a) / SR + GAP
            if cur and cur_len + ln > PACK_MAX:
                packs.append(cur)
                cur, cur_len = [], 0.0
            cur.append((t["region"], a, b))
            cur_len += ln
    if cur:
        packs.append(cur)
    sent = sum(sum((b - a) / SR for _, a, b in pk) + GAP * (len(pk) - 1) for pk in packs)
    credits = 0
    for pk in packs:
        sec = sum((b - a) / SR for _, a, b in pk) + GAP * (len(pk) - 1)
        credits += el.sts_credits(sec)
    return {"track": tr, "todo": todo, "packs": packs, "recorded": round(recorded, 2),
            "speech": round(speech, 2), "sent": round(sent, 2), "credits": credits,
            "voice_id": tr["voice_id"], "denoise": bool(p.get("denoise")), "regions": len(todo)}


def _fade(x: np.ndarray, ms: float = 6) -> np.ndarray:
    n = min(len(x) // 2, int(SR * ms / 1000))
    if n > 0:
        r = np.linspace(0, 1, n, dtype=np.float32)
        x[:n] *= r
        x[-n:] *= r[::-1]
    return x


def _convert(pid: str, track_id: str, approved: int, region_ids, report) -> str:
    plan = _plan(pid, track_id, region_ids)
    if plan["credits"] > approved:
        raise RuntimeError(f"This needs about {plan['credits']} credits but {approved} were approved. Try again.")
    budget = el.CreditBudget(max(approved, plan["credits"]) + 5)
    before = None
    if not settings.mock_elevenlabs:
        try:
            before = el.credits_remaining()
        except Exception:  # noqa: BLE001
            before = None
    raw = {t["region"]: _region_audio(pid, load_region(pid, t["region"])) for t in plan["todo"]}
    outs = {rid: np.zeros_like(x) for rid, x in raw.items()}
    conv_dir = _dir(pid) / "conv"
    conv_dir.mkdir(exist_ok=True)
    gap = np.zeros(int(GAP * SR), np.float32)
    for i, pk in enumerate(plan["packs"]):
        report(i / max(1, len(plan["packs"])), f"Changing voice: part {i + 1} of {len(plan['packs'])}…")
        chunks = []
        for j, (rid, a, b) in enumerate(pk):
            if j:
                chunks.append(gap)
            chunks.append(raw[rid][a:b])
        packed = np.concatenate(chunks)
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "speech.wav"
            sf.write(str(wav), packed, SR, subtype="PCM_16")
            # kept in the project until the whole job worked, so a failed job is not paid twice
            mp3 = el.voice_change(wav, plan["voice_id"], budget, denoise=plan["denoise"],
                                  cache_dir=_dir(pid) / "pending")
            dec = Path(tmp) / "out.wav"
            audio.ffmpeg("-i", mp3, "-ac", "1", "-ar", SR, dec)
            y = audio.read_mono(dec)
        ratio = len(y) / max(1, len(packed))
        pos = 0
        for j, (rid, a, b) in enumerate(pk):
            if j:
                pos += len(gap)
            n = b - a
            seg = y[int(round(pos * ratio)): int(round((pos + n) * ratio))]
            if len(seg) != n and len(seg) > 1:
                seg = np.interp(np.linspace(0, len(seg) - 1, n), np.arange(len(seg)), seg).astype(np.float32)
            seg = np.pad(seg, (0, max(0, n - len(seg))))[:n]
            outs[rid][a:b] += _fade(seg.copy())
            pos += n
    for t in plan["todo"]:
        rid = t["region"]
        f = conv_dir / f"{rid}_{int(time.time() * 1000) % 10**9}.wav"
        sf.write(str(f), np.clip(outs[rid], -1, 1), SR, subtype="PCM_16")
        peaks(f)
        with edit(pid) as p:
            r = next((r for r in p["regions"] if r["id"] == rid), None)
            if r is not None:
                r["conv"] = {"file": str(f.relative_to(_dir(pid))), "voice_id": plan["voice_id"],
                             "off": r.get("off", 0.0), "dur": r["dur"], "denoise": plan["denoise"]}
    shutil.rmtree(_dir(pid) / "pending", ignore_errors=True)
    with edit(pid) as p:
        gc(pid, p, force=True)
    msg = f"Changed {len(plan['todo'])} recording{'s' if len(plan['todo']) != 1 else ''} into {plan['track']['name']}’s voice"
    if before is not None:
        try:
            after = el.credits_remaining()
            used = before - after
            if budget.spent and used >= 0:
                el.record_billing(used, budget.spent, settings.sts_model)
                msg += f" · {used:,} credits used"
        except Exception:  # noqa: BLE001
            pass
    elif budget.spent:
        msg += f" · about {budget.spent:,} credits"
    return msg


def load_region(pid: str, rid: str) -> dict:
    r = next((r for r in load(pid)["regions"] if r["id"] == rid), None)
    if r is None:
        raise KeyError(rid)
    return r


# ----------------------------------------------------------------- export
def audible(p: dict) -> dict:
    """Which tracks you hear (mute / solo), keyed 'dialogue', 'bgm' and track ids."""
    chans = {"dialogue": p["base"]["dialogue"], "bgm": p["base"]["bgm"], **{t["id"]: t for t in p["tracks"]}}
    solo = any(c.get("solo") for c in chans.values())
    return {k: (not c.get("mute")) and (c.get("solo") or not solo) for k, c in chans.items()}


def _orig_wav(pid: str, p: dict, c: dict) -> Path:
    src = p["sources"][c["src"]]
    d = _dir(pid) / "orig"
    d.mkdir(exist_ok=True)
    f = d / (f"{c['src']}_{c['in']:.3f}_{c['out']:.3f}".replace(".", "-") + ".wav")
    if not f.exists():
        if src.get("has_audio", True):
            audio.ffmpeg("-ss", f"{c['in']:.3f}", "-i", src["path"], "-t", f"{clip_len(c):.3f}", "-vn",
                         "-ac", "2", "-ar", SR, "-c:a", "pcm_s16le", f)
        else:
            audio.ffmpeg("-f", "lavfi", "-i", f"anullsrc=r={SR}:cl=stereo", "-t", f"{clip_len(c):.3f}", f)
    return f


def export_check(p: dict) -> dict:
    hear = audible(p)
    raw = [r for r in p["regions"] if hear.get(r["track"])
           and next((t for t in p["tracks"] if t["id"] == r["track"]), {}).get("play", "converted") == "converted"
           and not ready(p, r)]
    return {"length": round(total(p), 2), "not_converted": len(raw),
            "not_converted_tracks": sorted({next(t["name"] for t in p["tracks"] if t["id"] == r["track"]) for r in raw})}


def mix_sig(p: dict) -> str:
    """Fingerprint of everything that ends up in the exported video."""
    keep = {k: p.get(k) for k in ("sources", "clips", "stems", "base", "tracks", "regions")}
    keep["ready"] = [ready(p, r) for r in p["regions"]]
    return hashlib.sha1(json.dumps(keep, sort_keys=True, default=str).encode()).hexdigest()


def needs_export(p: dict) -> bool:
    out = _dir(p["id"]) / p["output"] if p.get("output") else None
    return not (out and out.exists()) or p.get("output_sig") != mix_sig(p)


def _export(pid: str, report) -> str:
    p = load(pid)
    sig = mix_sig(p)
    if not p["clips"]:
        raise RuntimeError("Add a video first")
    L = total(p)
    out_dir = _dir(pid) / "out"
    out_dir.mkdir(exist_ok=True)
    mix = out_dir / "mix.wav"
    hear = audible(p)
    st = starts(p)
    base = p["base"]
    tracks = {t["id"]: t for t in p["tracks"]}

    # where each piece of audio sits on the timeline: (start, file, file_offset, length, gain, channels)
    items = []
    for c, s in zip(p["clips"], st):
        stem = stem_for(p, c["src"], c["in"], c["out"]) if not c.get("original") else None
        if stem:
            off = c["in"] - stem["a"]
            if hear["dialogue"]:
                items.append((s, _dir(pid) / stem["dialogue"], off, clip_len(c), base["dialogue"]["vol"], 2))
            if hear["bgm"]:
                items.append((s, _dir(pid) / stem["bgm"], off, clip_len(c), base["bgm"]["vol"], 2))
        elif hear["bgm"]:
            report(0, "Reading original audio…")
            items.append((s, _orig_wav(pid, p, c), 0.0, clip_len(c), base["bgm"]["vol"], 2))
    for r in p["regions"]:
        t = tracks.get(r["track"])
        if not t or not hear.get(t["id"]):
            continue
        if t.get("play", "converted") == "converted" and ready(p, r):
            items.append((r["start"], _dir(pid) / r["conv"]["file"], r.get("off", 0.0) - r["conv"]["off"],
                          r["dur"], t.get("vol", 1.0), 1))
        else:
            items.append((r["start"], _dir(pid) / r["file"], r.get("off", 0.0), r["dur"], t.get("vol", 1.0), 1))

    block = 30.0
    with sf.SoundFile(str(mix), "w", SR, 2, "PCM_16") as fo:
        t0 = 0.0
        while t0 < L - 1e-6:
            n = int(round(min(block, L - t0) * SR))
            y = np.zeros((n, 2), np.float32)
            t1 = t0 + n / SR
            for (s, f, off, ln, gain, ch) in items:
                a, b = max(s, t0), min(s + ln, t1)
                if b <= a or gain <= 0:
                    continue
                x = read_part(f, off + (a - s), b - a, ch)
                if ch == 1:
                    x = np.repeat(x, 2, axis=1)
                i = int(round((a - t0) * SR))
                k = min(len(x), n - i)
                y[i:i + k] += x[:k] * gain
            over = np.abs(y) > 0.95  # soft limit instead of hard clipping
            if over.any():
                y[over] = np.sign(y[over]) * (0.95 + 0.05 * np.tanh((np.abs(y[over]) - 0.95) / 0.05))
            fo.write(y)
            t0 = t1
            report(0.25 * t0 / L, "Mixing audio…")

    # the video: every clip scaled to the main video's size, joined, with the mix
    main = max(p["clips"], key=clip_len)
    ms = p["sources"][main["src"]]
    W, H = ms["width"] or 1920, ms["height"] or 1080
    W, H = W - W % 2, H - H % 2
    fps = min(60.0, ms.get("fps") or 30.0)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", "-nostats"]
    filt = []
    for i, c in enumerate(p["clips"]):
        cmd += ["-ss", f"{c['in']:.3f}", "-t", f"{clip_len(c):.3f}", "-i", p["sources"][c["src"]]["path"]]
        filt.append(f"[{i}:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,"
                    f"setsar=1,fps={fps:g},format=yuv420p,setpts=PTS-STARTPTS[v{i}]")
    k = len(p["clips"])
    cmd += ["-i", str(mix)]
    filt.append("".join(f"[v{i}]" for i in range(k)) + f"concat=n={k}:v=1:a=0[v]")
    rate = 40 if H >= 2000 else 20 if H >= 1400 else 12 if H >= 1000 else 8
    enc = (["-c:v", "h264_videotoolbox", "-b:v", f"{rate}M", "-maxrate", f"{int(rate * 1.5)}M"]
           if "h264_videotoolbox" in audio.run(["ffmpeg", "-hide_banner", "-encoders"])
           else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "19"])
    name = re.sub(r"[^\w\- ]+", "", p["title"]).strip() or "video"
    out = out_dir / f"{name}.mp4"
    cmd += ["-filter_complex", ";".join(filt), "-map", "[v]", "-map", f"{k}:a", *enc,
            "-c:a", "aac", "-b:a", "256k", "-t", f"{L:.3f}", "-movflags", "+faststart", str(out)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    err: list[str] = []
    threading.Thread(target=lambda: err.extend(proc.stderr), daemon=True).start()
    t_start = time.time()
    for line in proc.stdout:
        if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
            try:
                sec = int(line.split("=")[1]) / 1e6
            except ValueError:
                continue
            frac = min(1.0, sec / L) if L else 0
            left = ""
            if frac > 0.02:
                spent = time.time() - t_start
                left = f" · about {_fmt_dur(spent / frac - spent)} left"
            report(0.25 + 0.75 * frac, f"Making the video{left}")
    if proc.wait() != 0:
        raise RuntimeError("ffmpeg failed: " + "".join(err)[-500:])
    mix.unlink(missing_ok=True)
    shutil.rmtree(_dir(pid) / "orig", ignore_errors=True)  # only needed while exporting
    for old in out_dir.glob("*.mp4"):  # keep only the newest export
        if old != out:
            old.unlink(missing_ok=True)
    with edit(pid) as q:
        q["output"] = str(out.relative_to(_dir(pid)))
        q["output_at"] = time.time()
        q["output_sig"] = sig
    return f"Exported {out.name}"


# =================================================================== API
router = APIRouter()


def _view(p: dict) -> dict:
    """The project as the page needs it."""
    st = starts(p)
    clips = []
    for c, s in zip(p["clips"], st):
        stem = stem_for(p, c["src"], c["in"], c["out"]) if not c.get("original") else None
        clips.append({**c, "start": round(s, 4), "split": bool(stem),
                      "stem": {"a": stem["a"], "dialogue": stem["dialogue"], "bgm": stem["bgm"]} if stem else None,
                      "has_stem": bool(stem_for(p, c["src"], c["in"], c["out"]))})
    regions = [{**r, "ready": ready(p, r)} for r in p["regions"]]
    task = p.get("task")
    if task and not task.get("done") and not busy(p["id"]):
        task = {**task, "done": True, "error": task.get("error") or "Stopped (the app was restarted)"}
    out = Path(_dir(p["id"]) / p["output"]) if p.get("output") else None
    return {**p, "clips": clips, "regions": regions, "length": round(total(p), 3), "folder": str(_dir(p["id"])), "busy": busy(p["id"]), "task": task,
            "output": p["output"] if out and out.exists() else "", "group_name": groups.load_all().get(p["group"], {}).get("name", ""),
            "needs_export": needs_export(p),
            "sts_model": settings.sts_model, "credits_per_min": settings.sts_credits_per_min,
            "mock": settings.mock_elevenlabs}


def _check_idle(pid: str) -> None:
    if busy(pid):
        raise HTTPException(409, "Wait until the current job (splitting, converting or exporting) finishes")


@router.get("/api/studio")
def api_list():
    return [{"id": p["id"], "title": p["title"], "updated": p.get("updated"), "length": round(total(p), 1),
             "clips": len(p["clips"]), "tracks": len(p["tracks"]), "regions": len(p["regions"]),
             "group": p.get("group"), "busy": busy(p["id"])} for p in all_projects()]


class NewReq(BaseModel):
    title: str
    group: str = ""


@router.post("/api/studio")
def api_create(req: NewReq):
    if not req.title.strip():
        raise HTTPException(400, "Give it a name")
    return _view(create(req.title, req.group))


@router.get("/api/studio/{pid}")
def api_get(pid: str):
    return _view(load(pid))


class ProjReq(BaseModel):
    title: str | None = None
    group: str | None = None
    denoise: bool | None = None


@router.patch("/api/studio/{pid}")
def api_patch(pid: str, req: ProjReq):
    with edit(pid) as p:
        if req.title is not None and req.title.strip():
            p["title"] = req.title.strip()[:120]
        if req.group is not None and groups.exists(req.group):
            p["group"] = req.group
        if req.denoise is not None:
            p["denoise"] = req.denoise
    return _view(load(pid))


@router.delete("/api/studio/{pid}")
def api_delete(pid: str):
    _check_idle(pid)
    load(pid)
    shutil.rmtree(_dir(pid))
    return {"ok": True}


@router.post("/api/studio-pick")
def api_pick():
    """The Mac's own Open dialog, so a big video is used where it is (nothing is copied)."""
    script = ('tell application (path to frontmost application as text)\n'
              'POSIX path of (choose file with prompt "Choose a video" of type {"public.movie"})\n'
              'end tell')
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if r.returncode != 0:
        return {"path": ""}
    return {"path": r.stdout.strip()}


@router.get("/api/studio-recent")
def api_recent():
    """Videos used in any studio project (e.g. your intro), newest first."""
    seen, out = set(), []
    for p in all_projects():
        for s in p["sources"].values():
            if s["path"] not in seen and Path(s["path"]).exists():
                seen.add(s["path"])
                out.append({"path": s["path"], "name": s["name"], "duration": s["duration"]})
    return out


class ClipAdd(BaseModel):
    path: str
    where: str = "end"   # start | end


@router.post("/api/studio/{pid}/clips")
def api_add_clip(pid: str, req: ClipAdd):
    _check_idle(pid)
    with clip_edit(pid) as p:
        sid = add_source(p, req.path)
        s = p["sources"][sid]
        c = {"id": _new_id(p, "c"), "src": sid, "in": 0.0, "out": round(s["duration"], 3)}
        if req.where == "start":
            p["clips"].insert(0, c)
        else:
            p["clips"].append(c)
    make_src_peaks(pid, sid, s["path"])
    with edit(pid) as p:
        make_thumb(pid, p)
    return _view(load(pid))


class ClipReq(BaseModel):
    action: str             # split | delete | range | move | duplicate | original
    at: float | None = None       # split: timeline seconds
    a: float | None = None        # range: source seconds
    b: float | None = None
    dir: int = 0
    original: bool | None = None


@router.post("/api/studio/{pid}/clips/{cid}")
def api_clip(pid: str, cid: str, req: ClipReq):
    _check_idle(pid)
    with clip_edit(pid) as p:
        idx = next((i for i, c in enumerate(p["clips"]) if c["id"] == cid), None)
        if idx is None:
            raise HTTPException(404, "No such clip")
        c = p["clips"][idx]
        s0 = starts(p)[idx]
        src_len = p["sources"][c["src"]]["duration"]
        if req.action == "split":
            t = c["in"] + (req.at or 0) - s0
            if not (c["in"] + 0.05 < t < c["out"] - 0.05):
                raise HTTPException(400, "Put the playhead inside the clip to cut it")
            c2 = {**c, "id": _new_id(p, "c"), "in": round(t, 3)}
            c["out"] = round(t, 3)
            p["clips"].insert(idx + 1, c2)
        elif req.action == "delete":
            p["clips"].pop(idx)
        elif req.action == "range":  # in / out in source seconds
            a = c["in"] if req.a is None else max(0.0, min(req.a, src_len))
            b = c["out"] if req.b is None else max(0.0, min(req.b, src_len))
            if b - a < 0.1:
                raise HTTPException(400, "The end must be after the start")
            c["in"], c["out"] = round(a, 3), round(b, 3)
        elif req.action == "move":
            j = idx + (1 if req.dir > 0 else -1)
            if 0 <= j < len(p["clips"]):
                p["clips"][idx], p["clips"][j] = p["clips"][j], p["clips"][idx]
        elif req.action == "duplicate":
            p["clips"].insert(idx + 1, {**c, "id": _new_id(p, "c")})
        elif req.action == "original":
            c["original"] = bool(req.original)
        else:
            raise HTTPException(400, "Unknown action")
    return _view(load(pid))


class BaseReq(BaseModel):
    vol: float | None = None
    mute: bool | None = None
    solo: bool | None = None


@router.patch("/api/studio/{pid}/base/{which}")
def api_base(pid: str, which: str, req: BaseReq):
    if which not in ("dialogue", "bgm"):
        raise HTTPException(404)
    with edit(pid) as p:
        b = p["base"][which]
        for k in ("vol", "mute", "solo"):
            v = getattr(req, k)
            if v is not None:
                b[k] = max(0.0, min(2.0, v)) if k == "vol" else v
    return _view(load(pid))


@router.post("/api/studio/{pid}/separate")
def api_separate(pid: str):
    p = load(pid)
    if not p["clips"]:
        raise HTTPException(400, "Add a video first")
    start_task(pid, "separate", lambda report: _separate(pid, report))
    return _view(load(pid))


class TrackReq(BaseModel):
    name: str | None = None
    voice_id: str | None = None
    vol: float | None = None
    mute: bool | None = None
    solo: bool | None = None
    play: str | None = None   # converted | raw
    save_cast: bool = True    # also remember name -> voice in the group's cast


class TrackOrder(BaseModel):
    ids: list[str]


@router.put("/api/studio/{pid}/tracks-order")
def api_track_order(pid: str, req: TrackOrder):
    with edit(pid) as p:
        pos = {tid: i for i, tid in enumerate(req.ids)}
        p["tracks"].sort(key=lambda t: pos.get(t["id"], len(pos)))
    return _view(load(pid))


@router.post("/api/studio/{pid}/tracks")
def api_add_track(pid: str, req: TrackReq):
    name = (req.name or "").strip()
    if not name:
        raise HTTPException(400, "Give the character a name")
    with edit(pid) as p:
        if any(t["name"].lower() == name.lower() for t in p["tracks"]):
            raise HTTPException(400, f"There is already a track for {name}")
        vid = req.voice_id or (characters.voice_for(p["group"], name) or "")
        tid = _new_id(p, "t")
        p["tracks"].append({"id": tid, "name": name, "voice_id": vid,
                            "voice_name": el.voice_name(vid) if vid else "", "vol": 1.0, "mute": False,
                            "solo": False, "play": "converted", "color": COLORS[len(p["tracks"]) % len(COLORS)]})
        if vid and req.save_cast:
            characters.upsert(p["group"], name, voice_id=vid, voice_name=el.voice_name(vid))
    return _view(load(pid))


@router.patch("/api/studio/{pid}/tracks/{tid}")
def api_track(pid: str, tid: str, req: TrackReq):
    with edit(pid) as p:
        t = next((t for t in p["tracks"] if t["id"] == tid), None)
        if t is None:
            raise HTTPException(404, "No such track")
        if req.name is not None and req.name.strip():
            t["name"] = req.name.strip()
        if req.voice_id is not None:
            t["voice_id"] = req.voice_id
            t["voice_name"] = el.voice_name(req.voice_id) if req.voice_id else ""
            if req.voice_id and req.save_cast:
                characters.upsert(p["group"], t["name"], voice_id=req.voice_id, voice_name=t["voice_name"])
        for k in ("vol", "mute", "solo", "play"):
            v = getattr(req, k)
            if v is not None:
                t[k] = max(0.0, min(2.0, v)) if k == "vol" else v
    return _view(load(pid))


def gc(pid: str, p: dict, force: bool = False) -> int:
    """Delete files no recording or clip uses any more (old takes, old changed voices,
    split audio of video you cut away). Returns the bytes freed."""
    if busy(pid) and not force:
        return 0
    d = _dir(pid)
    used = {r["file"] for r in p["regions"]} | {(r.get("conv") or {}).get("file") for r in p["regions"]}
    for s in p["stems"]:
        if any(c["src"] == s["src"] and c["in"] < s["b"] and c["out"] > s["a"] for c in p["clips"]):
            used |= {s["dialogue"], s["bgm"]}
    p["stems"] = [s for s in p["stems"] if s["dialogue"] in used]
    in_use = {c["src"] for c in p["clips"]}
    for sid in [s for s in p["sources"] if s not in in_use]:
        p["sources"].pop(sid)
        src_peaks_path(pid, sid).unlink(missing_ok=True)
    freed, now = 0, time.time()
    for sub in ("rec", "conv", "stems"):
        for f in (d / sub).glob("*") if (d / sub).exists() else []:
            if f.suffix == ".peaks":
                continue
            if f"{sub}/{f.name}" not in used and now - f.stat().st_mtime > 20:
                freed += f.stat().st_size
                f.unlink(missing_ok=True)
                _peaks_file(f).unlink(missing_ok=True)
    return freed


def _drop_files(pid: str, p: dict, regs: list[dict]) -> None:
    """Delete the files of recordings you deleted (and anything else left over)."""
    keep = {r["file"] for r in p["regions"]} | {(r.get("conv") or {}).get("file") for r in p["regions"]}
    for r in regs:
        for f in (r["file"], (r.get("conv") or {}).get("file")):
            if f and f not in keep:
                (_dir(pid) / f).unlink(missing_ok=True)
                _peaks_file(_dir(pid) / f).unlink(missing_ok=True)
    gc(pid, p)


@router.delete("/api/studio/{pid}/tracks/{tid}")
def api_del_track(pid: str, tid: str):
    _check_idle(pid)
    with edit(pid) as p:
        gone = [r for r in p["regions"] if r["track"] == tid]
        p["tracks"] = [t for t in p["tracks"] if t["id"] != tid]
        p["regions"] = [r for r in p["regions"] if r["track"] != tid]
        _drop_files(pid, p, gone)
    return _view(load(pid))


@router.post("/api/studio/{pid}/tracks/{tid}/record")
async def api_record(pid: str, tid: str, start: float = Form(...), file: UploadFile = File(...)):
    p = load(pid)
    if not any(t["id"] == tid for t in p["tracks"]):
        raise HTTPException(404, "No such track")
    d = _dir(pid) / "rec"
    d.mkdir(exist_ok=True)
    with edit(pid) as q:
        rid = _new_id(q, "r")
    raw = d / f"{rid}.upload"
    with open(raw, "wb") as f:
        shutil.copyfileobj(file.file, f, length=4 << 20)
    wav = d / f"{rid}.wav"
    try:
        audio.ffmpeg("-i", raw, "-ac", "1", "-ar", SR, "-c:a", "pcm_s16le", wav)
    finally:
        raw.unlink(missing_ok=True)
    dur = audio.wav_seconds(wav)
    if dur < 0.2:
        wav.unlink(missing_ok=True)
        raise HTTPException(400, "The recording was empty")
    peaks(wav)
    with edit(pid) as q:
        q["regions"].append({"id": rid, "track": tid, "start": round(max(0.0, start), 4), "file": f"rec/{rid}.wav",
                             "off": 0.0, "dur": round(dur, 4), "src_dur": round(dur, 4), "conv": None,
                             "created": time.time()})
    return _view(load(pid))


class RegionReq(BaseModel):
    start: float | None = None
    off: float | None = None
    dur: float | None = None
    track: str | None = None
    split_at: float | None = None   # timeline seconds


@router.patch("/api/studio/{pid}/regions/{rid}")
def api_region(pid: str, rid: str, req: RegionReq):
    with edit(pid) as p:
        r = next((r for r in p["regions"] if r["id"] == rid), None)
        if r is None:
            raise HTTPException(404, "No such recording")
        if req.split_at is not None:
            cut = req.split_at - r["start"]
            if not 0.05 < cut < r["dur"] - 0.05:
                raise HTTPException(400, "Put the playhead inside the recording to cut it")
            r2 = {**r, "id": _new_id(p, "r"), "start": round(r["start"] + cut, 4),
                  "off": round(r.get("off", 0) + cut, 4), "dur": round(r["dur"] - cut, 4)}
            r["dur"] = round(cut, 4)
            p["regions"].append(r2)
        else:
            full = r.get("src_dur") or (r.get("off", 0) + r["dur"])
            if req.off is not None or req.dur is not None:
                off = r.get("off", 0.0) if req.off is None else max(0.0, req.off)
                dur = r["dur"] if req.dur is None else req.dur
                dur = max(0.1, min(dur, full - off))
                if (off, dur) != (r.get("off", 0.0), r["dur"]):
                    r["off"], r["dur"] = round(off, 4), round(dur, 4)
            if req.start is not None:
                r["start"] = round(max(0.0, req.start), 4)
                r.pop("orphan", None)
            if req.track is not None and any(t["id"] == req.track for t in p["tracks"]):
                r["track"] = req.track
        gc(pid, p)
    return _view(load(pid))


@router.delete("/api/studio/{pid}/regions/{rid}")
def api_del_region(pid: str, rid: str):
    with edit(pid) as p:
        gone = [r for r in p["regions"] if r["id"] == rid]
        p["regions"] = [r for r in p["regions"] if r["id"] != rid]
        _drop_files(pid, p, gone)
    return _view(load(pid))


@router.get("/api/studio/{pid}/tracks/{tid}/convert")
def api_convert_plan(pid: str, tid: str, regions: str = ""):
    plan = _plan(pid, tid, regions.split(",") if regions else None)
    left = None
    if not settings.mock_elevenlabs:
        try:
            left = el.credits_remaining()
        except Exception:  # noqa: BLE001
            left = None
    return {k: plan[k] for k in ("recorded", "speech", "sent", "credits", "regions", "voice_id")} | {
        "requests": len(plan["packs"]), "credits_left": left, "mock": settings.mock_elevenlabs,
        "voice_name": plan["track"].get("voice_name", ""), "name": plan["track"]["name"]}


class ConvertReq(BaseModel):
    approve: int
    regions: list[str] | None = None


@router.post("/api/studio/{pid}/tracks/{tid}/convert")
def api_convert(pid: str, tid: str, req: ConvertReq):
    _plan(pid, tid, req.regions)  # validates voice / track
    start_task(pid, "convert", lambda report: _convert(pid, tid, req.approve, req.regions, report))
    _set_task(pid, track=tid)
    return _view(load(pid))


@router.get("/api/studio/{pid}/export")
def api_export_check(pid: str):
    return export_check(load(pid))


@router.post("/api/studio/{pid}/export")
def api_export(pid: str):
    if not load(pid)["clips"]:
        raise HTTPException(400, "Add a video first")
    start_task(pid, "export", lambda report: _export(pid, report))
    return _view(load(pid))


# ------------------------------------------------------------------ YouTube
PRIVACY = ("private", "unlisted", "public")


def _yt_meta(p: dict) -> dict:
    gname = groups.load_all().get(p["group"], {}).get("name", "")
    return p.get("youtube_meta") or {
        "title": f"{p['title']} | Hindi Dub" + (f" | {gname}" if gname else ""),
        "description": "", "tags": ["hindi dub", "hindi", "gaming"] + ([gname] if gname else []),
        "privacy": "private"}


@router.get("/api/studio/{pid}/youtube")
def api_youtube_info(pid: str):
    from . import youtube as yt
    p = load(pid)
    out = {"configured": yt.configured(), "connected": False, "channel": None, "meta": _yt_meta(p),
           "uploaded": p.get("youtube"), "needs_export": needs_export(p), "check": export_check(p),
           "can_playlist": False, "playlists": [], "playlist_error": "",
           "group_playlist": groups.load_all().get(p["group"], {}).get("playlist")}
    if out["configured"] and yt.connected():
        out["connected"] = True
        out["channel"] = yt.channel()
        out["can_playlist"] = yt.can_manage_playlists()
        try:
            out["playlists"] = yt.playlists()
        except Exception as e:  # noqa: BLE001 - not fatal: you can still upload
            out["playlist_error"] = str(e)[:200]
    return out


class YTMeta(BaseModel):
    title: str
    description: str = ""
    tags: list[str] = []


@router.post("/api/studio/{pid}/youtube/write")
def api_youtube_write(pid: str):
    """Claude drafts a Hindi title, description and tags (through your Claude plan)."""
    p = load(pid)
    gname = groups.load_all().get(p["group"], {}).get("name", "")
    chars = [t["name"] for t in p["tracks"]]
    if settings.mock_claude:
        m = {"title": f"{p['title']} (हिंदी डब) | {gname}", "description": f"{p['title']} – हिंदी डब।\nFan-made Hindi dub.",
             "tags": ["hindi dub", gname, "gaming"]}
    else:
        from . import claude
        from .youtube import Metadata
        try:
            r = claude.ask(
                "You write YouTube metadata for fan-made Hindi dubs of video game cutscenes.",
                f"Write YouTube metadata for a Hindi-dubbed video game video.\n"
                f"Series / game: {gname}\nEpisode name: {p['title']}\nCharacters: {', '.join(chars) or 'unknown'}\n"
                f"Length: {round(total(p) / 60)} minutes\n"
                f"Title: catchy, Hindi + English keywords, max 90 characters, mention 'Hindi Dub'.\n"
                f"Description: 3-5 short lines in Hindi with English keywords, no false claims, "
                f"say it is a fan-made Hindi dub voiced by the channel. No < or > characters.\nTags: 10-15.",
                Metadata, effort="low", max_tokens=4000)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"Claude couldn’t write it: {e}")
        m = r.model_dump()
    return m


class YTUpload(BaseModel):
    title: str
    description: str = ""
    tags: list[str] = []
    privacy: str = "private"
    playlist_id: str = ""      # "" = none
    new_playlist: str = ""     # make a playlist with this name


def _youtube(pid: str, req: YTUpload, report) -> str:
    from . import youtube as yt
    base = 0.0
    if needs_export(load(pid)):
        _export(pid, lambda f, m=None: report(0.5 * f, f"Exporting first: {m}" if m else None))
        base = 0.5
    p = load(pid)
    path = _dir(pid) / p["output"]
    size = path.stat().st_size / 1e6
    report(base, f"Uploading {size:.0f} MB to YouTube…")
    t0 = time.time()

    def prog(f):
        left = ""
        if f > 0.03:
            spent = time.time() - t0
            left = f" · about {_fmt_dur(spent / f - spent)} left"
        report(base + (1 - base) * f, f"Uploading to YouTube{left}")

    vid = yt.upload_file(path, req.title, req.description, req.tags, req.privacy, progress=prog)
    note = ""
    pl = None
    try:
        if req.new_playlist.strip():
            pl = {"id": yt.create_playlist(req.new_playlist.strip(), "public"), "title": req.new_playlist.strip()}
        elif req.playlist_id:
            pl = {"id": req.playlist_id, "title": next((x["title"] for x in yt.playlists() if x["id"] == req.playlist_id), "")}
        if pl:
            yt.add_to_playlist(pl["id"], vid)
            groups.set_playlist(p["group"], pl)
    except Exception as e:  # noqa: BLE001 - the video is up; only the playlist step failed
        note = f" (couldn’t add it to the playlist: {str(e)[:120]})"
    with edit(pid) as q:
        q["youtube"] = {"id": vid, "at": time.time(), "privacy": req.privacy, "sig": q.get("output_sig"),
                        "title": req.title, "channel": (yt.channel() or {}).get("title", ""),
                        "playlist": pl["title"] if pl and not note else ""}
    return f"Uploaded to YouTube as {req.privacy}{note}"


@router.post("/api/studio/{pid}/youtube")
def api_youtube_upload(pid: str, req: YTUpload):
    from . import youtube as yt
    p = load(pid)
    if not p["clips"]:
        raise HTTPException(400, "Add a video first")
    if not yt.configured():
        raise HTTPException(400, "Add your Google OAuth client file at secrets/client_secret.json first (see README).")
    if not yt.connected():
        raise HTTPException(401, "Connect your YouTube account first.")
    req.title = req.title.strip()
    if not req.title:
        raise HTTPException(400, "Give the video a title")
    if len(req.title) > 100:
        raise HTTPException(400, f"YouTube titles can be at most 100 characters (this one is {len(req.title)})")
    if any(c in req.title + req.description for c in "<>"):
        raise HTTPException(400, "YouTube doesn’t allow < or > in the title or description")
    if req.privacy not in PRIVACY:
        raise HTTPException(400, "Choose private, unlisted or public")
    req.tags = [x.strip() for x in req.tags if x.strip()][:30]
    if req.playlist_id or req.new_playlist.strip():
        if not yt.can_manage_playlists():
            raise HTTPException(400, "To use playlists, reconnect YouTube once (Switch channel → pick the same one).")
    with edit(pid) as q:
        q["youtube_meta"] = {"title": req.title, "description": req.description, "tags": req.tags, "privacy": req.privacy}
    start_task(pid, "youtube", lambda report: _youtube(pid, req, report))
    return _view(load(pid))


@router.post("/api/studio/{pid}/open-folder")
def api_open_folder(pid: str):
    load(pid)
    subprocess.run(["open", str(_dir(pid))])
    return {"ok": True}


@router.post("/api/studio/{pid}/reveal")
def api_reveal(pid: str):
    p = load(pid)
    if p.get("output") and (_dir(pid) / p["output"]).exists():
        subprocess.run(["open", "-R", str(_dir(pid) / p["output"])])
    return {"ok": True}


# ------------------------------------------------------------------ media
def _send(f: Path, mt: str | None = None) -> FileResponse:
    if not f.exists():
        raise HTTPException(404, "Not found")
    return FileResponse(f, media_type=mt, headers={"Cache-Control": "no-cache"})


@router.get("/studio-media/{pid}/source/{sid}")
def media_source(pid: str, sid: str):
    s = load(pid)["sources"].get(sid)
    if not s:
        raise HTTPException(404)
    ext = Path(s["path"]).suffix.lower()
    mt = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
          ".mkv": "video/x-matroska"}.get(ext)
    return _send(Path(s["path"]), mt)


def _project_file(pid: str, rel: str) -> Path:
    f = (_dir(pid) / rel).resolve()
    if _dir(pid).resolve() not in f.parents:
        raise HTTPException(400)
    return f


@router.get("/studio-media/{pid}/file/{rel:path}")
def media_file(pid: str, rel: str):
    f = _project_file(pid, rel)
    return _send(f, "audio/wav" if f.suffix == ".wav" else "video/mp4" if f.suffix == ".mp4" else None)


@router.get("/studio-media/{pid}/srcpeaks/{sid}")
def media_src_peaks(pid: str, sid: str):
    """Waveform of a video's own sound. X-Partial: 1 while it is still being made."""
    s = load(pid)["sources"].get(sid)
    if not s:
        raise HTTPException(404)
    f = src_peaks_path(pid, sid)
    if f.exists():
        return Response(f.read_bytes(), media_type="application/octet-stream", headers={"X-Partial": "0"})
    make_src_peaks(pid, sid, s["path"])
    part = f.with_suffix(".part")
    data = part.read_bytes() if part.exists() else b""
    return Response(data, media_type="application/octet-stream", headers={"X-Partial": "1", "Cache-Control": "no-cache"})


@router.get("/studio-media/{pid}/peaks/{rel:path}")
def media_peaks(pid: str, rel: str):
    f = _project_file(pid, rel)
    if not f.exists():
        raise HTTPException(404)
    return Response(peaks(f), media_type="application/octet-stream", headers={"Cache-Control": "no-cache"})
