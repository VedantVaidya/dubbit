"""Local web app: FastAPI JSON API + the single-page UI in dubbit/web/."""
from __future__ import annotations

import shutil
import threading
from dataclasses import asdict
from pathlib import Path

import numpy as np
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi import Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import audio, characters, elevenlabs as el, groups, pipeline
from .audio import SR
from .config import settings
from .job import EMOTIONS, KEEP_ORIGINAL, Job

WEB = Path(__file__).parent / "web"
app = FastAPI(title="dubbit")
_threads: dict[str, threading.Thread] = {}
_lock = threading.Lock()


# ------------------------------------------------------------------ helpers
def _job(job_id: str) -> Job:
    try:
        return Job(job_id)
    except FileNotFoundError:
        raise HTTPException(404, "No such project")


def _running(job_id: str) -> bool:
    t = _threads.get(job_id)
    return bool(t and t.is_alive())


def _start(job: Job, approve: bool = False, upload: bool = False) -> None:
    with _lock:
        if _running(job.id):
            return

        def work():
            status = pipeline.run(job, log=lambda m: None, approve=approve)
            if status == "done" and upload:
                from . import youtube
                try:
                    youtube.upload(job, log=lambda m: (job.state.log.append(m), job.save()))
                except Exception as e:  # noqa: BLE001
                    job.state.log.append(f"YouTube upload failed: {e}")
                    job.save()

        t = threading.Thread(target=work, daemon=True)
        _threads[job.id] = t
        t.start()


def _summary(job: Job) -> dict:
    st = job.state
    status = st.status
    if status == "running" and not _running(job.id):
        status = "stopped"  # the app was restarted mid-run
    pending = status in ("done", "stopped") and "mix" not in st.done_steps and bool(st.output)
    return {"id": st.id, "name": st.title or Path(st.video).stem, "status": status, "message": st.message,
            "step": st.step, "progress": st.progress, "done_steps": st.done_steps,
            "duration": st.duration, "created": st.created, "updated": st.updated,
            "has_output": bool(st.output and Path(st.output).exists()),
            "has_thumb": job.thumbnail.exists(), "pending_changes": pending,
            "youtube_id": st.youtube_id, "group": st.group,
            "group_name": groups.load_all().get(st.group, {}).get("name", "")}


# ------------------------------------------------------------------ app info
_sub_cache: dict = {"t": 0.0, "data": None}


def _subscription() -> dict:
    """Credit balance, asked from ElevenLabs at most once a minute."""
    import time
    if _sub_cache["data"] is None or time.time() - _sub_cache["t"] > 60:
        _sub_cache["data"], _sub_cache["t"] = el.subscription(), time.time()
    return _sub_cache["data"]

@app.get("/api/info")
def info():
    from . import youtube
    connected = youtube.connected()
    out = {"youtube_configured": youtube.configured(), "youtube_connected": connected,
           "youtube_channel": youtube.channel() if connected else None,
           "mock_elevenlabs": settings.mock_elevenlabs, "mock_claude": settings.mock_claude, "claude_backend": settings.claude_backend,
           "tts_model": settings.tts_model, "credit_cap": settings.max_credits_per_run,
           "emotions": EMOTIONS, "keep_original": KEEP_ORIGINAL}
    try:
        s = _subscription()
        out["credits_left"] = int(s.get("character_limit", 0)) - int(s.get("character_count", 0))
        out["plan"] = s.get("tier")
    except Exception as e:  # noqa: BLE001
        out["credits_error"] = str(e)
    return out


@app.get("/api/voices")
def voices(refresh: bool = False):
    try:
        return el.list_voices(refresh=refresh)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e))


@app.get("/api/library")
def library(search: str = "", language: str = "hi", gender: str = "", age: str = "", page: int = 0,
            group: str = ""):
    try:
        d = el.search_library(search, language, gender, age, page)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e))
    if group and groups.exists(group):  # mark voices already in this group's cast
        names = groups.get(group).get("names", {})
        used = characters.used_voices(group)
        for v in d["voices"]:
            v["cast_name"] = names.get(v["voice_id"]) or " / ".join(used.get(v["voice_id"], [])) or ""
    return d


class AddVoice(BaseModel):
    public_owner_id: str
    voice_id: str
    name: str
    group: str = ""        # with character: also put it in this group's cast
    character: str = ""


@app.post("/api/library/add")
def library_add(body: AddVoice):
    try:
        if body.voice_id in {v["voice_id"] for v in el.list_voices()}:  # already in your account: no slot used
            v = next(v for v in el.list_voices() if v["voice_id"] == body.voice_id)
        else:
            v = el.add_library_voice(body.public_owner_id, body.voice_id, body.name)
        if body.group and body.character.strip():
            _group(body.group)
            groups.set_voice(body.group, v["voice_id"], name=body.character.strip(), hidden=False)
        return v
    except el.ElevenLabsError as e:
        msg = str(e)
        if "voice_limit" in msg or "limit" in msg.lower():
            msg = ("Your ElevenLabs plan has no free voice slots. Remove a voice you don't use "
                   "on elevenlabs.io (My Voices), then try again.")
        raise HTTPException(400, msg)


# ------------------------------------------------------------------ project groups
def _group(gid: str) -> dict:
    g = groups.load_all().get(gid)
    if g is None:
        raise HTTPException(404, "No such group")
    return g


@app.get("/api/groups")
def list_groups():
    jobs = _all_projects()
    out = []
    for gid, g in groups.load_all().items():
        out.append({"id": gid, "name": g["name"], "created": g.get("created", 0),
                    "projects": sum(1 for j in jobs if j["group"] == gid),
                    "characters": len(characters.load(gid)), "hidden_voices": len(g.get("hidden", [])),
                    "sort": groups.sort_key(gid, g)})
    return sorted(out, key=lambda g: g["sort"])


class OrderReq(BaseModel):
    ids: list[str]


@app.put("/api/groups-order")
def order_groups(req: OrderReq):
    groups.reorder(req.ids)
    return {"ok": True}


@app.put("/api/groups/{gid}/order")
def order_projects(gid: str, req: OrderReq):
    _group(gid)
    from . import studio
    for i, jid in enumerate(req.ids):
        if studio.is_studio(jid):
            with studio.edit(jid) as sp:
                if sp.get("group") == gid:
                    sp["order"] = i
            continue
        try:
            j = Job(jid)
        except FileNotFoundError:
            continue
        if j.state.group == gid:
            j.state.order = i
            j.save()
    return {"ok": True}


class GroupReq(BaseModel):
    name: str


@app.post("/api/groups")
def create_group(req: GroupReq):
    try:
        gid = groups.create(req.name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"id": gid, "name": req.name.strip()}


@app.patch("/api/groups/{gid}")
def rename_group(gid: str, req: GroupReq):
    _group(gid)
    try:
        groups.rename(gid, req.name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.delete("/api/groups/{gid}")
def delete_group(gid: str):
    _group(gid)
    n = sum(1 for j in _all_projects() if j["group"] == gid)
    if n:
        raise HTTPException(409, f"This group still has {n} project{'s' if n > 1 else ''}. Delete them first.")
    try:
        groups.delete(gid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/api/groups/{gid}/voices")
def group_voices(gid: str, all: bool = False, refresh: bool = False):
    _group(gid)
    try:
        account = el.list_voices(refresh=refresh)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e))
    used = characters.used_voices(gid)
    return [{**v, "used_by": used.get(v["voice_id"], [])}
            for v in groups.voices(gid, account, include_hidden=all)]


class GroupVoiceReq(BaseModel):
    name: str | None = None      # "" = back to the ElevenLabs name
    hidden: bool | None = None


@app.patch("/api/groups/{gid}/voices/{voice_id}")
def set_group_voice(gid: str, voice_id: str, req: GroupVoiceReq):
    _group(gid)
    if req.hidden:
        users = characters.used_voices(gid).get(voice_id)
        if users:
            raise HTTPException(409, f"{', '.join(users)} {'uses' if len(users) == 1 else 'use'} this voice. "
                                     "Give them another voice first.")
    groups.set_voice(gid, voice_id, name=req.name, hidden=req.hidden)
    return {"ok": True}


@app.get("/api/groups/{gid}/characters")
def get_characters(gid: str):
    _group(gid)
    return [{"name": n, "voice_id": c.get("voice_id"), "voice_name": c.get("voice_name")}
            for n, c in characters.load(gid).items()]


# ------------------------------------------------------------------ projects
def _all_projects() -> list[dict]:
    """Text-to-speech projects and studio projects, in their groups' order."""
    from . import studio
    items = [{**_summary(j), "kind": "tts", "order": j.state.order} for j in Job.all()]
    items += [studio.summary(p) for p in studio.all_projects()]
    return sorted(items, key=lambda x: x["order"] if x.get("order") is not None else -(x.get("created") or x.get("updated") or 0))


@app.get("/api/jobs")
def list_jobs():
    return _all_projects()


@app.post("/api/jobs")
async def create_job(file: UploadFile | None = File(None), path: str = Form(""),
                     context: str = Form(""), upload: bool = Form(False),
                     group: str = Form(""), new_group: str = Form("")):
    if new_group.strip():
        try:
            group = groups.find(new_group) or groups.create(new_group)
        except ValueError as e:
            raise HTTPException(400, str(e))
    elif group and not groups.exists(group):
        raise HTTPException(400, "That group no longer exists")
    if file is not None and file.filename:
        dest = settings.inbox_dir / Path(file.filename).name
        with open(dest, "wb") as f:
            shutil.copyfileobj(file.file, f, length=8 << 20)
        src = dest
    elif path.strip():
        src = Path(path.strip()).expanduser()
        if not src.exists():
            raise HTTPException(400, f"File not found: {src}")
    else:
        raise HTTPException(400, "Choose a video file")
    job = Job.create(src, context=context.strip(), group=group or None)
    _start(job, upload=upload)
    return _summary(job)


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    job = _job(job_id)
    lib = characters.load(job.state.group)
    speakers = []
    counts = pipeline.speaker_lines(job) if job.state.speakers else {}
    for spk, info in job.state.speakers.items():
        ch = info.get("character")
        speakers.append({"id": spk, **info, "lines": counts.get(spk, 0), "all_lines": info.get("lines", 0),
                         "voice_id": lib.get(ch or "", {}).get("voice_id"),
                         "voice_name": groups.voice_name(job.state.group, lib.get(ch or "", {}).get("voice_id") or "",
                                                         lib.get(ch or "", {}).get("voice_name"))})
    segs = []
    for s in job.load_segments():
        d = asdict(s)
        d["hindi"] = s.hindi
        d["changed"] = s.kind == "speech" and s.character != KEEP_ORIGINAL and not s.pieces
        for p in d["phrases"]:
            p.pop("rms", None)
        d.pop("tts_file", None)
        segs.append(d)
    return {**_summary(job), "context": job.state.context, "estimate": job.state.estimate,
            "credits_spent": job.state.credits_spent, "log": job.state.log[-60:],
            "unresolved": pipeline.unresolved_speakers(job) if job.state.speakers else [],
            "missing_voices": pipeline.missing_voices(job) if job.state.speakers else [],
            "speakers": speakers, "segments": segs}


class RunReq(BaseModel):
    approve: bool = False


class RenameReq(BaseModel):
    name: str


@app.patch("/api/jobs/{job_id}")
def rename_job(job_id: str, req: RenameReq):
    job = _job(job_id)
    name = req.name.strip()
    if not name:
        raise HTTPException(400, "Give the project a name")
    job.reload()
    job.state.title = name[:120]
    job.save()
    return _summary(job)


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str):
    _job(job_id)
    if _running(job_id):
        raise HTTPException(409, "This project is still working. Wait for it to pause or finish, then delete it.")
    from .job import delete_job as _delete
    _threads.pop(job_id, None)
    return {"removed": _delete(job_id)}


@app.post("/api/jobs/{job_id}/run")
def run_job(job_id: str, req: RunReq):
    job = _job(job_id)
    _start(job, approve=req.approve)
    return {"ok": True}


class ContextReq(BaseModel):
    context: str


@app.put("/api/jobs/{job_id}/context")
def set_context(job_id: str, req: ContextReq):
    job = _job(job_id)
    job.state.context = req.context.strip()
    job.save()
    return {"ok": True}


class SpeakerReq(BaseModel):
    character: str
    voice_id: str | None = None
    name_only: bool = False   # from the Script: name the speaker now, pick the voice later in Cast


@app.put("/api/jobs/{job_id}/speakers/{spk}")
def set_speaker(job_id: str, spk: str, req: SpeakerReq):
    job = _job(job_id)
    if _running(job_id):
        raise HTTPException(409, "Wait until the current step finishes")
    if (not req.name_only and req.character != KEEP_ORIGINAL and not req.voice_id
            and not characters.voice_for(job.state.group, req.character)):
        raise HTTPException(400, f"Choose a voice for {req.character}")
    try:
        pipeline.assign_speaker(job, spk, req.character, req.voice_id)
    except (KeyError, ValueError) as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "unresolved": pipeline.unresolved_speakers(job)}


class CharVoiceReq(BaseModel):
    voice_id: str


@app.put("/api/jobs/{job_id}/characters/{name}")
def set_character_voice(job_id: str, name: str, req: CharVoiceReq):
    """Give a character (picked for lines in the script) a voice in this project's group."""
    job = _job(job_id)
    if _running(job_id):
        raise HTTPException(409, "Wait until the current step finishes")
    if not name.strip() or name == KEEP_ORIGINAL:
        raise HTTPException(400, "No character name")
    characters.upsert(job.state.group, name.strip(), voice_id=req.voice_id,
                      voice_name=el.voice_name(req.voice_id))
    if "estimate" in job.state.done_steps:
        job.invalidate_from("estimate")
    return {"ok": True, "missing": pipeline.missing_voices(job)}


class SplitReq(BaseModel):
    at: int        # phrase
    word: int = 0  # split before this word of the phrase (0 = before the phrase)


@app.post("/api/jobs/{job_id}/lines/{sid}/split")
def split_line(job_id: str, sid: int, req: SplitReq):
    job = _job(job_id)
    if _running(job_id):
        raise HTTPException(409, "Wait until the current step finishes")
    try:
        return {"ok": True, "new_id": pipeline.split_line(job, sid, req.at, req.word)}
    except (KeyError, ValueError) as e:
        raise HTTPException(400, str(e))


class LineReq(BaseModel):
    phrases: list[str] | None = None
    emotion: list[str] | None = None
    character: str | None = None
    keep_original: bool | None = None


@app.patch("/api/jobs/{job_id}/lines/{sid}")
def edit_line(job_id: str, sid: int, req: LineReq):
    job = _job(job_id)
    if _running(job_id):
        raise HTTPException(409, "Wait until the current step finishes")
    pipeline.edit_line(job, sid, phrases=req.phrases, emotion=req.emotion,
                       character=req.character, keep_original=req.keep_original)
    return {"ok": True}


def _start_upload(job: Job) -> None:
    from . import youtube

    def work():
        try:
            youtube.upload(job, log=lambda m: (job.state.log.append(m), job.save()))
        except Exception as e:  # noqa: BLE001
            job.state.log.append(f"YouTube upload failed: {e}")
            job.save()

    job.state.log.append("Uploading to YouTube…")
    job.save()
    threading.Thread(target=work, daemon=True).start()


@app.post("/api/jobs/{job_id}/youtube")
def youtube_upload(job_id: str):
    from . import youtube
    job = _job(job_id)
    if not youtube.configured():
        raise HTTPException(400, "Add your Google OAuth client file at secrets/client_secret.json first (see README).")
    if not youtube.connected():
        raise HTTPException(401, "Connect your YouTube account first.")
    _start_upload(job)
    return {"ok": True}


@app.post("/api/youtube/disconnect")
def youtube_disconnect():
    from . import youtube
    youtube.disconnect()
    return {"ok": True}


@app.get("/youtube/connect")
def youtube_connect(request: Request, job: str = ""):
    """Opens Google's sign-in in this browser tab; Google sends you back to the app."""
    from . import youtube
    redirect = f"http://localhost:{request.url.port or 80}/"
    try:
        url, state = youtube.login_url(redirect)
    except FileNotFoundError as e:
        return HTMLResponse(_page("YouTube isn’t set up yet", str(e)), status_code=400)
    _yt_after[state] = job
    return RedirectResponse(url)


_yt_after: dict[str, str] = {}


def _page(title: str, text: str, link: str = "") -> str:
    from html import escape
    back = f'<p><a href="{escape(link)}">Back to dubbit</a></p>' if link else ""
    return (f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{escape(title)}</title>'
            f'<link rel="icon" href="/static/logo.svg"><style>body{{font:16px -apple-system,sans-serif;'
            f'background:#f5f5f2;display:grid;place-items:center;height:90vh;margin:0}}div{{background:#fff;'
            f'border:1px solid #e4e3de;border-radius:14px;padding:28px 32px;max-width:460px}}h1{{font-size:20px;'
            f'margin:0 0 8px}}p{{color:#6e6d72}}a{{color:#e8590c}}</style></head><body><div><h1>{escape(title)}</h1>'
            f'<p>{escape(text)}</p>{back}</div></body></html>')


# ------------------------------------------------------------------ media
def _file(p: Path, media_type: str | None = None) -> FileResponse:
    if not p.exists():
        raise HTTPException(404, "Not ready yet")
    return FileResponse(p, media_type=media_type, headers={"Cache-Control": "no-cache"})


@app.get("/media/{job_id}/video/{which}")
def media_video(job_id: str, which: str):
    job = _job(job_id)
    if which == "dubbed":
        return _file(Path(job.state.output), "video/mp4")
    return _file(Path(job.state.video), "video/mp4")


@app.get("/media/{job_id}/thumb.jpg")
def media_thumb(job_id: str):
    from . import studio
    if studio.is_studio(job_id):
        return _file(settings.jobs_dir / job_id / "thumb.jpg", "image/jpeg")
    return _file(_job(job_id).thumbnail, "image/jpeg")


@app.get("/media/{job_id}/speaker/{spk}.mp3")
def media_speaker(job_id: str, spk: str):
    job = _job(job_id)
    if "/" in spk or ".." in spk:
        raise HTTPException(400)
    return _file(job.speakers_dir / f"{spk}.mp3", "audio/mpeg")


@app.get("/media/{job_id}/line/{sid}/{which}")
def media_line(job_id: str, sid: int, which: str):
    """which = original.mp3 (the actor, with music) | hindi.wav (the dubbed voice)."""
    job = _job(job_id)
    s = next((x for x in job.load_segments() if x.id == sid), None)
    if s is None:
        raise HTTPException(404)
    job.clips_dir.mkdir(exist_ok=True)
    if which == "original.mp3":
        out = job.clips_dir / f"orig_{sid:05d}.mp3"
        if not out.exists():
            audio.ffmpeg("-ss", f"{max(0, s.start - 0.1):.3f}", "-to", f"{s.end + 0.2:.3f}",
                         "-i", job.audio_wav, "-b:a", "128k", out)
        return _file(out, "audio/mpeg")
    if which == "hindi.wav":
        if not s.pieces:
            raise HTTPException(404, "Not recorded yet")
        t0 = max(0, s.start - 0.1)
        end = max(p["start"] + p["dur"] for p in s.pieces) + 0.2
        y = np.zeros(int((end - t0) * SR), dtype=np.float32)
        for p in s.pieces:
            f = Path(p["file"])
            if f.exists():
                clip = audio.read_mono(f) * (10 ** (p["gain_db"] / 20))
                a = int((p["start"] - t0) * SR)
                y[a:a + len(clip)] += clip[: len(y) - a]
        peak = float(np.abs(y).max() or 1)
        out = job.clips_dir / f"hindi_{sid:05d}.wav"
        audio.write_wav(out, y / max(1.0, peak / 0.99))
        return _file(out, "audio/wav")
    raise HTTPException(404)


# ------------------------------------------------------------------ UI
@app.get("/")
def index(request: Request, code: str = "", state: str = "", error: str = ""):
    if state and (code or error):  # coming back from Google's sign-in page
        from . import youtube
        job_id = _yt_after.pop(state, "")
        home = f"http://127.0.0.1:{request.url.port or 80}/" + (f"#/p/{job_id}" if job_id else "")
        if error:
            return HTMLResponse(_page("YouTube not connected", "You cancelled the Google sign-in. Nothing was uploaded.", home))
        try:
            youtube.finish_login(state, code)
        except Exception as e:  # noqa: BLE001
            return HTMLResponse(_page("YouTube not connected", str(e), home), status_code=400)
        if job_id:
            try:
                _start_upload(Job(job_id))
            except FileNotFoundError:
                job_id = ""
        ch = (youtube.channel() or {}).get("title")
        where = f" to {ch}" if ch else ""
        return HTMLResponse(_page("YouTube connected" + (f": {ch}" if ch else ""),
                                  f"Your video is uploading{where} as private. You can close this tab; progress "
                                  "shows in the project’s Log tab." if job_id else
                                  f"Uploads will go{where or ' to this channel'}. You can close this tab.", home))
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})


from . import studio as _studio  # noqa: E402

app.include_router(_studio.router)


@app.get("/studio")
def studio_page():
    return FileResponse(WEB / "studio.html", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=WEB), name="static")


def launch(port: int = 7860, open_browser: bool = True) -> None:
    import uvicorn
    import webbrowser
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
