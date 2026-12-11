"""Upload the dubbed video to YouTube (YouTube Data API v3).

One-time setup: put an OAuth "Desktop app" client file at secrets/client_secret.json
(see README). The first upload opens a browser to sign in; the token is saved to
secrets/youtube_token.json so later uploads are automatic.

Note: until Google audits your API project, videos uploaded through the API
are locked to private. You can switch them to public in YouTube Studio.
"""
from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel

from .config import settings
from .job import Job

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


class Metadata(BaseModel):
    title: str
    description: str
    tags: list[str]


def _credentials():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    secret = settings.secrets_dir / "client_secret.json"
    token = settings.secrets_dir / "youtube_token.json"
    creds = Credentials.from_authorized_user_file(str(token), SCOPES) if token.exists() else None
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    if not creds or not creds.valid:
        if not secret.exists():
            raise FileNotFoundError(f"Put your Google OAuth client file at {secret} (see README).")
        creds = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES).run_local_server(port=0)
    token.write_text(creds.to_json())
    return creds


def make_metadata(job: Job) -> Metadata:
    """Hindi title/description/tags. Saved to the job so you can edit before uploading."""
    path = job.dir / "youtube.json"
    if path.exists():
        return Metadata(**json.loads(path.read_text()))
    stem = Path(job.state.video).stem
    if settings.mock_claude:
        meta = Metadata(title=f"{stem} (हिंदी डब)", description=f"{stem} – Hindi dubbed.",
                        tags=["hindi dub", "gaming"])
    else:
        from . import claude
        lines = "\n".join(s.text for s in job.load_segments())[:12000]
        meta = claude.ask(
            "You write YouTube metadata for fan-made Hindi dubs of video game cutscenes.",
            f"Write YouTube metadata for a Hindi-dubbed video game cutscene video.\n"
            f"File name: {stem}\nContext: {job.state.context}\n"
            f"Title: catchy, Hindi + English keywords, max 90 characters, mention 'Hindi Dub'.\n"
            f"Description: 3-5 short lines in Hindi with English keywords, no false claims, "
            f"say it is a fan-made Hindi dub.\nTags: 10-15.\n\nDialogue (English):\n{lines}",
            Metadata, effort="low", max_tokens=4000)
    path.write_text(meta.model_dump_json(indent=1))
    return meta


def upload(job: Job, privacy: str | None = None, log=print) -> str:
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    if not job.state.output or not Path(job.state.output).exists():
        raise RuntimeError("This job has no finished video yet.")
    meta = make_metadata(job)
    yt = build("youtube", "v3", credentials=_credentials())
    body = {
        "snippet": {"title": meta.title[:100], "description": meta.description[:4900],
                    "tags": meta.tags, "categoryId": settings.youtube_category,
                    "defaultLanguage": "hi", "defaultAudioLanguage": "hi"},
        "status": {"privacyStatus": privacy or settings.youtube_privacy,
                   "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(job.state.output, chunksize=8 * 1024 * 1024, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        status, resp = req.next_chunk()
        if status:
            log(f"Uploading… {int(status.progress() * 100)}%")
    job.state.youtube_id = resp["id"]
    job.save()
    log(f"Uploaded: https://youtu.be/{resp['id']}")
    return resp["id"]
