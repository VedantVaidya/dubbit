"""dubbit command line. Run `dubbit -h`."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import characters, elevenlabs as el, pipeline
from .config import settings
from .job import KEEP_ORIGINAL, Job

VIDEO_EXT = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}


def _mode_banner() -> None:
    bits = []
    if settings.mock_elevenlabs:
        bits.append("MOCK ElevenLabs (free)")
    if settings.mock_claude:
        bits.append("MOCK Claude (free)")
    if bits:
        print(f"[{' + '.join(bits)}]")


def _group_arg(name: str | None) -> str | None:
    """--group: an existing group's name or id; a new name creates the group."""
    from . import groups
    if not name:
        return None
    gid = groups.find(name)
    if not gid:
        gid = groups.create(name)
        print(f"Created group '{name}'")
    return gid


def cmd_run(a) -> int:
    job = Job.create(Path(a.video), context=a.context or "", job_id=a.name, group=_group_arg(a.group))
    print(f"Job: {job.id}  ({job.dir})")
    status = pipeline.run(job, approve=a.approve)
    if status == "done" and a.upload:
        from . import youtube
        youtube.upload(job, interactive=True)
    return 0 if status in ("done", "needs_voices", "needs_approval") else 1


def cmd_resume(a) -> int:
    job = Job(a.job)
    status = pipeline.run(job, approve=a.approve)
    if status == "done" and a.upload:
        from . import youtube
        youtube.upload(job, interactive=True)
    return 0 if status != "error" else 1


def cmd_status(a) -> int:
    jobs = [Job(a.job)] if a.job else Job.all()
    for j in jobs:
        st = j.state
        print(f"{st.id:30s} {st.status:15s} {st.message[:90]}")
        if a.job:
            print(json.dumps({"estimate": st.estimate, "credits_spent": st.credits_spent,
                              "output": st.output}, indent=1, ensure_ascii=False))
    return 0


def cmd_delete(a) -> int:
    from .job import delete_job
    job = Job(a.job)
    if not a.yes:
        ans = input(f"Delete project '{job.id}' and its dubbed video? This can't be undone. [y/N] ")
        if ans.strip().lower() not in ("y", "yes"):
            print("Kept.")
            return 0
    for p in delete_job(job.id):
        print("deleted", p)
    return 0


def cmd_cleanup(a) -> int:
    from .job import cleanup_cache
    r = cleanup_cache(dry_run=a.dry_run)
    if r.get("skipped"):
        print(f"Skipped: {r['skipped']}. Try again when it finishes.")
    else:
        print(f"{'Would remove' if a.dry_run else 'Removed'} {r['files']} files ({r['bytes'] / 1e6:.1f} MB)")
    return 0


def cmd_speakers(a) -> int:
    job = Job(a.job)
    lib = characters.load(job.state.group)
    for spk, info in job.state.speakers.items():
        ch = info.get("character")
        voice = "(keep original)" if ch == KEEP_ORIGINAL else lib.get(ch or "", {}).get("voice_name")
        hint = f"  suggestion: {info.get('suggestion')} ({info.get('score')})" if not ch else ""
        print(f"{spk:12s} {info.get('lines', 0):4d} lines {info.get('seconds', 0):6.1f}s  "
              f"character={ch or '-':15s} voice={voice or '-'}{hint}")
        print(f"             e.g. \"{info.get('example', '')}\"")
        print(f"             sample: {job.speakers_dir / (spk + '.mp3')}")
    return 0


def cmd_assign(a) -> int:
    job = Job(a.job)
    pipeline.assign_speaker(job, a.speaker, a.character, a.voice)
    print(f"{a.speaker} -> {a.character}" + (f" (voice {a.voice})" if a.voice else ""))
    left = pipeline.unresolved_speakers(job)
    print("All speakers have voices. Run: dubbit resume " + job.id if not left
          else f"Still to assign: {', '.join(left)}")
    return 0


def cmd_characters(a) -> int:
    from . import groups
    gid = groups.find(a.group) if a.group else groups.default_id()
    if not gid:
        print(f"No group called '{a.group}'. Groups: " + ", ".join(g["name"] for g in groups.load_all().values()))
        return 1
    print(f"Group: {groups.get(gid)['name']}")
    if a.set_voice:
        name, voice = a.set_voice
        vid = el.resolve_voice(voice)
        characters.upsert(gid, name, voice_id=vid, voice_name=el.voice_name(vid))
    for name, c in characters.load(gid).items():
        print(f"{name:20s} voice={c.get('voice_name') or '-':30s} fingerprints={len(c.get('embeddings', []))}")
    return 0


def cmd_groups(a) -> int:
    from . import groups
    jobs = Job.all()
    for gid, g in groups.load_all().items():
        n = sum(1 for j in jobs if j.state.group == gid)
        print(f"{g['name']:25s} id={gid:20s} projects={n:3d} characters={len(characters.load(gid))}")
    return 0


def cmd_voices(a) -> int:
    for v in el.list_voices(refresh=a.refresh):
        lab = v.get("labels") or {}
        desc = ", ".join(str(x) for x in (lab.get("gender"), lab.get("age"), lab.get("accent"),
                                          lab.get("description") or lab.get("descriptive")) if x)
        print(f"{v['voice_id']:24s} {v['name']:35s} {desc}")
    return 0


def cmd_credits(a) -> int:
    s = el.subscription()
    used, limit = s.get("character_count", 0), s.get("character_limit", 0)
    print(f"Plan: {s.get('tier')}  used {used:,} / {limit:,}  remaining {limit - used:,}")
    print(f"Per-run cap (MAX_CREDITS_PER_RUN): {settings.max_credits_per_run:,}")
    return 0


def cmd_estimate(a) -> int:
    print(json.dumps(pipeline.estimate(Job(a.job)), indent=1))
    return 0


def cmd_upload(a) -> int:
    from . import youtube
    youtube.upload(Job(a.job), privacy=a.privacy, interactive=True)
    return 0


def cmd_watch(a) -> int:
    """Process every new video dropped into inbox/."""
    print(f"Watching {settings.inbox_dir} (Ctrl+C to stop)")
    seen = {Path(j.state.video).resolve() for j in Job.all()}
    while True:
        for f in sorted(settings.inbox_dir.iterdir()):
            if f.suffix.lower() in VIDEO_EXT and f.resolve() not in seen:
                size = f.stat().st_size
                time.sleep(3)
                if f.stat().st_size != size:  # still copying
                    continue
                seen.add(f.resolve())
                job = Job.create(f, context=a.context or "", group=_group_arg(a.group))
                print(f"\n=== {f.name} -> job {job.id}")
                status = pipeline.run(job)
                if status == "done" and a.upload:
                    from . import youtube
                    youtube.upload(job, interactive=True)
        time.sleep(10)


def cmd_ui(a) -> int:
    from .server import launch
    print(f"dubbit is running at http://127.0.0.1:{a.port}  (Ctrl+C to stop)")
    launch(port=a.port, open_browser=not a.no_browser)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="dubbit", description="Automatic Hindi dubbing with ElevenLabs.")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="dub a video (pauses if it needs voices or credit approval)")
    r.add_argument("video")
    r.add_argument("--context", help="what the video is, e.g. 'GTA V story mission, Michael and Franklin'")
    r.add_argument("--name", help="job name (default: from file name)")
    r.add_argument("--group", help="project group, e.g. 'GTA V' (created if new; default: latest group)")
    r.add_argument("--approve", action="store_true", help="allow spending above MAX_CREDITS_PER_RUN")
    r.add_argument("--upload", action="store_true", help="upload to YouTube when finished")
    r.set_defaults(fn=cmd_run)

    r = sub.add_parser("resume", help="continue a paused job")
    r.add_argument("job")
    r.add_argument("--approve", action="store_true")
    r.add_argument("--upload", action="store_true")
    r.set_defaults(fn=cmd_resume)

    r = sub.add_parser("status", help="list jobs, or show one")
    r.add_argument("job", nargs="?")
    r.set_defaults(fn=cmd_status)

    r = sub.add_parser("delete", help="delete a project (your original video is kept)")
    r.add_argument("job")
    r.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    r.set_defaults(fn=cmd_delete)

    r = sub.add_parser("cleanup", help="remove cached voice lines/transcripts no project uses")
    r.add_argument("--dry-run", action="store_true")
    r.set_defaults(fn=cmd_cleanup)

    r = sub.add_parser("speakers", help="show who was detected in a job")
    r.add_argument("job")
    r.set_defaults(fn=cmd_speakers)

    r = sub.add_parser("assign", help="map a speaker to a character (and voice)")
    r.add_argument("job")
    r.add_argument("speaker", help="e.g. speaker_0")
    r.add_argument("--character", required=True, help=f"name, or {KEEP_ORIGINAL} to keep their own voice")
    r.add_argument("--voice", help="ElevenLabs voice name or id (needed the first time a character appears)")
    r.set_defaults(fn=cmd_assign)

    r = sub.add_parser("characters", help="list the character library")
    r.add_argument("--set-voice", nargs=2, metavar=("CHARACTER", "VOICE"))
    r.add_argument("--group", help="project group (default: latest group)")
    r.set_defaults(fn=cmd_characters)

    r = sub.add_parser("groups", help="list project groups")
    r.set_defaults(fn=cmd_groups)

    r = sub.add_parser("voices", help="list your ElevenLabs voices (free)")
    r.add_argument("--refresh", action="store_true")
    r.set_defaults(fn=cmd_voices)

    sub.add_parser("credits", help="show ElevenLabs credits left (free)").set_defaults(fn=cmd_credits)

    r = sub.add_parser("estimate", help="credits the remaining voice lines would cost")
    r.add_argument("job")
    r.set_defaults(fn=cmd_estimate)

    r = sub.add_parser("upload", help="upload a finished job to YouTube")
    r.add_argument("job")
    r.add_argument("--privacy", choices=["private", "unlisted", "public"])
    r.set_defaults(fn=cmd_upload)

    r = sub.add_parser("watch", help="auto-process videos dropped into inbox/")
    r.add_argument("--context")
    r.add_argument("--group", help="project group for new videos (default: latest group)")
    r.add_argument("--upload", action="store_true")
    r.set_defaults(fn=cmd_watch)

    r = sub.add_parser("ui", help="open the web UI")
    r.add_argument("--port", type=int, default=7860)
    r.add_argument("--no-browser", action="store_true")
    r.set_defaults(fn=cmd_ui)

    a = p.parse_args(argv)
    _mode_banner()
    try:
        return a.fn(a)
    except (FileNotFoundError, KeyError, el.ElevenLabsError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
