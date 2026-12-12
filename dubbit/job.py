"""A job is one video being dubbed. Everything about it lives in jobs/<id>/."""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .config import settings

# Steps in order. Each step writes its output and is skipped when re-run.
STEPS = ["extract", "separate", "transcribe", "speakers", "translate",
         "estimate", "synthesize", "mix"]

# Character value meaning "don't dub this person, keep their original voice".
KEEP_ORIGINAL = "ORIGINAL"

# Delivery directions Claude may choose; sent to expressive ElevenLabs models as [tags].
EMOTIONS = ["angry", "shouting", "annoyed", "frustrated", "sarcastic", "mocking", "excited",
            "happy", "laughing", "amused", "sad", "crying", "scared", "nervous", "desperate",
            "whispering", "calm", "tired", "bored", "serious", "curious", "surprised",
            "confused", "disgusted", "pleading", "threatening", "sighs", "exhales", "laughs"]


@dataclass
class Segment:
    """One line of dialogue (one speaker, one breath group).

    `phrases` are the stretches where the mouth is actually moving, split at the
    actor's pauses: [{"start", "end", "text", "hindi"}]. Each Hindi phrase is
    placed exactly over its English phrase.
    """
    id: int
    speaker: str
    start: float
    end: float
    text: str
    phrases: list = field(default_factory=list)
    kind: str = "speech"              # speech | effort (grunt/laugh/sigh: original audio is kept)
    character: str | None = None
    emotion: list = field(default_factory=list)   # e.g. ["angry", "shouting"]
    features: dict = field(default_factory=dict)  # loudness/pitch/rate of the original line
    tts_file: str | None = None
    pieces: list = field(default_factory=list)    # [{"file","start","dur","speed","gain_db"}]
    sync: str = ""                    # ok | fast | slow | long | short
    note: str = ""

    @property
    def hindi(self) -> str:
        return " ".join(p.get("hindi", "") for p in self.phrases).strip()

    @property
    def translated(self) -> bool:
        return bool(self.phrases) and all(p.get("hindi") for p in self.phrases)


_SEG_FIELDS = {f.name for f in fields(Segment)}


def _segment(d: dict) -> Segment:
    d = {k: v for k, v in d.items() if k in _SEG_FIELDS}
    s = Segment(**d)
    if not s.phrases:  # jobs from older versions
        s.phrases = [{"start": s.start, "end": s.end, "text": s.text, "hindi": ""}]
    return s


@dataclass
class State:
    id: str
    video: str
    context: str = ""
    group: str = ""   # project group (shared characters and voices)
    title: str = ""   # name shown in the app (default: the video file name)
    order: float | None = None  # position in its group (you can drag to reorder)
    status: str = "new"   # new | running | needs_voices | needs_approval | done | error
    message: str = ""
    step: str = ""
    progress: float = 0.0
    done_steps: list[str] = field(default_factory=list)
    speakers: dict = field(default_factory=dict)  # speaker_id -> {character, score, auto, ...}
    estimate: dict = field(default_factory=dict)
    approved_credits: int = 0
    script_approved: bool = False
    credits_spent: int = 0
    duration: float = 0.0
    output: str = ""
    youtube_id: str = ""
    created: float = 0.0
    updated: float = 0.0
    log: list[str] = field(default_factory=list)


_STATE_FIELDS = {f.name for f in fields(State)}


class Job:
    def __init__(self, job_id: str):
        self.id = job_id
        self.dir = settings.jobs_dir / job_id
        if not (self.dir / "state.json").exists():
            raise FileNotFoundError(f"No job named '{job_id}'")
        self.reload()

    # ------------------------------------------------------------ creation
    @classmethod
    def create(cls, video: Path, context: str = "", job_id: str | None = None,
               group: str | None = None) -> "Job":
        video = video.expanduser().resolve()
        if not video.exists():
            raise FileNotFoundError(video)
        base = job_id or re.sub(r"[^A-Za-z0-9_-]+", "-", video.stem).strip("-")[:50] or "job"
        jid, n = base, 2
        while (settings.jobs_dir / jid).exists():
            jid, n = f"{base}-{n}", n + 1
        d = settings.jobs_dir / jid
        d.mkdir(parents=True)
        now = time.time()
        from . import groups
        st = State(id=jid, video=str(video), context=context, group=group or groups.default_id(),
                   created=now, updated=now)
        (d / "state.json").write_text(json.dumps(asdict(st), ensure_ascii=False, indent=2))
        return cls(jid)

    @staticmethod
    def all() -> list["Job"]:
        jobs = []
        for d in settings.jobs_dir.iterdir():
            if (d / "state.json").exists():
                jobs.append(Job(d.name))
        # dragged order first; otherwise newest first
        return sorted(jobs, key=lambda j: j.state.order if j.state.order is not None
                      else -(j.state.created or j.state.updated))

    # ------------------------------------------------------------ persistence
    def save(self) -> None:
        # A name or order changed elsewhere (the app) while this copy was busy wins.
        try:
            disk = json.loads((self.dir / "state.json").read_text())
            for k in ("title", "order"):
                if disk.get(k) != self._loaded.get(k) and getattr(self.state, k) == self._loaded.get(k):
                    setattr(self.state, k, disk.get(k))
        except (OSError, ValueError, AttributeError):
            pass
        self._loaded = {"title": self.state.title, "order": self.state.order}
        self.state.updated = time.time()
        self.state.log = self.state.log[-200:]
        tmp = self.dir / "state.json.tmp"
        tmp.write_text(json.dumps(asdict(self.state), ensure_ascii=False, indent=2))
        tmp.replace(self.dir / "state.json")

    def reload(self) -> None:
        raw = json.loads((self.dir / "state.json").read_text())
        self.state = State(**{k: v for k, v in raw.items() if k in _STATE_FIELDS})
        self._loaded = {"title": self.state.title, "order": self.state.order}
        from . import groups
        if not self.state.group or not groups.exists(self.state.group):
            self.state.group = groups.default_id()  # projects made before groups existed

    def set_status(self, status: str, message: str = "") -> None:
        self.state.status = status
        self.state.message = message
        self.save()

    @property
    def segments_path(self) -> Path:
        return self.dir / "segments.json"

    def load_segments(self) -> list[Segment]:
        if not self.segments_path.exists():
            return []
        return [_segment(s) for s in json.loads(self.segments_path.read_text())]

    def save_segments(self, segs: list[Segment]) -> None:
        tmp = self.segments_path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(s) for s in segs], ensure_ascii=False, indent=1))
        tmp.replace(self.segments_path)

    def invalidate_from(self, step: str) -> None:
        """Mark `step` and everything after it as not done."""
        idx = STEPS.index(step)
        self.state.done_steps = [s for s in self.state.done_steps if STEPS.index(s) < idx]
        self.save()

    # ------------------------------------------------------------ paths
    @property
    def audio_wav(self) -> Path: return self.dir / "audio.wav"
    @property
    def vocals_wav(self) -> Path: return self.dir / "stems" / "vocals.wav"
    @property
    def vocals16k(self) -> Path: return self.dir / "stems" / "vocals16k.wav"
    @property
    def background_wav(self) -> Path: return self.dir / "stems" / "background.wav"
    @property
    def speakers_dir(self) -> Path: return self.dir / "speakers"
    @property
    def clips_dir(self) -> Path: return self.dir / "clips"
    @property
    def output_dir(self) -> Path: return self.dir / "output"
    @property
    def thumbnail(self) -> Path: return self.dir / "thumb.jpg"


def delete_job(job_id: str) -> list[str]:
    """Delete a project's folder (its audio, script and dubbed video).

    Your original video is never touched. A copy that was uploaded through the app
    (in inbox/) is removed too, unless another project uses it. Cached voice lines and
    transcripts that no other project uses are removed as well.
    """
    import shutil
    job = Job(job_id)
    removed = [str(job.dir)]
    video = Path(job.state.video) if job.state.video else None
    shutil.rmtree(job.dir)
    if video and video.exists() and video.resolve().parent == settings.inbox_dir.resolve():
        if not any(Path(j.state.video).resolve() == video.resolve() for j in Job.all() if j.state.video):
            video.unlink()
            removed.append(str(video))
    freed = cleanup_cache()
    if freed.get("files"):
        removed.append(f"{freed['files']} cached files ({freed['bytes'] / 1e6:.1f} MB)")
    return removed


def cleanup_cache(dry_run: bool = False) -> dict:
    """Remove cached voice lines and transcripts that no remaining project uses
    (e.g. from deleted projects, or old takes replaced by a rewritten line).
    Skipped while a project is working, so nothing in use is touched."""
    import hashlib
    jobs = Job.all()
    if any(j.state.status == "running" for j in jobs):
        return {"skipped": "a project is working", "files": 0, "bytes": 0}
    keep_tts: set[str] = set()
    keep_stt: set[str] = set()
    for j in jobs:
        for s in j.load_segments():
            if s.tts_file:
                keep_tts.add(Path(s.tts_file).stem)
        t = j.dir / "transcript.json"
        if t.exists():
            keep_stt.add(hashlib.sha256(json.dumps(json.loads(t.read_text()), sort_keys=True).encode()).hexdigest())
    files, size = [], 0
    for f in (settings.cache_dir / "tts").glob("*"):
        if f.stem not in keep_tts:
            files.append(f)
    for f in (settings.cache_dir / "stt").glob("*.json"):
        try:
            h = hashlib.sha256(json.dumps(json.loads(f.read_text()), sort_keys=True).encode()).hexdigest()
        except ValueError:
            h = ""
        if h not in keep_stt:
            files.append(f)
    for f in files:
        size += f.stat().st_size
        if not dry_run:
            f.unlink()
    return {"files": len(files), "bytes": size}
