"""Upload the dubbed video to YouTube (YouTube Data API v3).

One-time setup: put an OAuth "Desktop app" client file at secrets/client_secret.json
(see README). The first upload opens a browser to sign in; the token is saved to
secrets/youtube_token.json so later uploads are automatic.

Note: until Google audits your API project, videos uploaded through the API
are locked to private. You can switch them to public in YouTube Studio.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic import BaseModel

from .config import settings
from .job import Job

# upload videos, read which channel you signed in with (to show its name),
# and manage playlists (adding an upload to one needs the full "youtube" permission)
MANAGE = "https://www.googleapis.com/auth/youtube"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly", MANAGE]


class Metadata(BaseModel):
    title: str
    description: str
    tags: list[str]


class NeedsLogin(Exception):
    """No saved YouTube sign-in yet (or it expired)."""


SECRET = settings.secrets_dir / "client_secret.json"
TOKEN = settings.secrets_dir / "youtube_token.json"
CHANNEL = settings.secrets_dir / "youtube_channel.json"
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")


def configured() -> bool:
    return SECRET.exists()


def _saved():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    if not TOKEN.exists():
        return None
    creds = Credentials.from_authorized_user_file(str(TOKEN))  # keep the scopes it was granted
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception:  # noqa: BLE001 - revoked or expired (testing-mode tokens last 7 days)
            return None
        TOKEN.write_text(creds.to_json())
    return creds if creds.valid else None


def connected() -> bool:
    try:
        return _saved() is not None
    except Exception:  # noqa: BLE001
        return False


def _credentials(interactive: bool = False):
    creds = _saved()
    if creds:
        return creds
    if not SECRET.exists():
        raise FileNotFoundError(f"Put your Google OAuth client file at {SECRET} (see README).")
    if not interactive:
        raise NeedsLogin("Connect your YouTube account first.")
    from google_auth_oauthlib.flow import InstalledAppFlow  # terminal: opens your default browser
    creds = InstalledAppFlow.from_client_secrets_file(str(SECRET), SCOPES).run_local_server(port=0)
    TOKEN.write_text(creds.to_json())
    return creds


# Sign-in from the web app: the Google page opens as a tab of the same browser window
# (incognito included) and comes back to the app, which saves the token.
_pending: dict[str, object] = {}


def login_url(redirect_uri: str) -> tuple[str, str]:
    from google_auth_oauthlib.flow import Flow
    if not SECRET.exists():
        raise FileNotFoundError(f"Put your Google OAuth client file at {SECRET} (see README).")
    flow = Flow.from_client_secrets_file(str(SECRET), SCOPES, redirect_uri=redirect_uri)
    url, state = flow.authorization_url(access_type="offline", prompt="consent select_account",
                                        include_granted_scopes="true")
    _pending[state] = flow
    return url, state


def finish_login(state: str, code: str) -> None:
    flow = _pending.pop(state, None)
    if flow is None:
        raise RuntimeError("This sign-in link has expired. Click Upload to YouTube again.")
    flow.fetch_token(code=code)
    TOKEN.write_text(flow.credentials.to_json())
    CHANNEL.unlink(missing_ok=True)
    channel(refresh=True)


_no_channel: float | None = None


def channel(refresh: bool = False) -> dict | None:
    """The YouTube channel uploads go to: {"id", "title", "thumb"} (None if not connected)."""
    global _no_channel
    if CHANNEL.exists() and not refresh:
        return json.loads(CHANNEL.read_text())
    stamp = TOKEN.stat().st_mtime if TOKEN.exists() else None
    if not refresh and stamp is not None and _no_channel == stamp:
        return None  # already tried with this sign-in
    creds = _saved()
    if not creds:
        return None
    try:
        from googleapiclient.discovery import build
        r = build("youtube", "v3", credentials=creds).channels().list(part="snippet", mine=True).execute()
        item = (r.get("items") or [None])[0]
    except Exception:  # noqa: BLE001 - signed in before dubbit asked for the channel name
        _no_channel = stamp
        return None
    if not item:
        return {"id": "", "title": "(this Google account has no YouTube channel)", "thumb": ""}
    info = {"id": item["id"], "title": item["snippet"]["title"],
            "thumb": item["snippet"].get("thumbnails", {}).get("default", {}).get("url", "")}
    CHANNEL.write_text(json.dumps(info, ensure_ascii=False))
    return info


def disconnect() -> None:
    """Forget the YouTube sign-in so the next upload asks which account/channel to use."""
    import requests
    if TOKEN.exists():
        try:
            tok = json.loads(TOKEN.read_text())
            requests.post("https://oauth2.googleapis.com/revoke",
                          params={"token": tok.get("refresh_token") or tok.get("token")}, timeout=10)
        except Exception:  # noqa: BLE001 - forgetting it locally is what matters
            pass
    TOKEN.unlink(missing_ok=True)
    CHANNEL.unlink(missing_ok=True)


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


def _yt(interactive: bool = False):
    from googleapiclient.discovery import build
    return build("youtube", "v3", credentials=_credentials(interactive), cache_discovery=False)


def can_manage_playlists() -> bool:
    """Older sign-ins only allowed uploading; playlists need one new sign-in."""
    try:
        creds = _saved()
    except Exception:  # noqa: BLE001
        return False
    return bool(creds) and MANAGE in (creds.scopes or [])


def playlists() -> list[dict]:
    """Your channel's playlists: [{"id", "title", "privacy"}]."""
    yt, out, token = _yt(), [], None
    while True:
        r = yt.playlists().list(part="snippet,status", mine=True, maxResults=50, pageToken=token).execute()
        out += [{"id": i["id"], "title": i["snippet"]["title"], "privacy": i.get("status", {}).get("privacyStatus", "")}
                for i in r.get("items", [])]
        token = r.get("nextPageToken")
        if not token or len(out) >= 500:
            return out


def create_playlist(title: str, privacy: str = "public") -> str:
    r = _yt().playlists().insert(part="snippet,status", body={
        "snippet": {"title": title[:150], "defaultLanguage": "hi"}, "status": {"privacyStatus": privacy}}).execute()
    return r["id"]


def add_to_playlist(playlist_id: str, video_id: str) -> None:
    _yt().playlistItems().insert(part="snippet", body={
        "snippet": {"playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}}}).execute()


def upload_file(path: str | Path, title: str, description: str, tags: list[str], privacy: str,
                progress=None, interactive: bool = False) -> str:
    """Upload one video file; progress(fraction) is called as it goes. Returns the video id."""
    from googleapiclient.http import MediaFileUpload
    yt = _yt(interactive)
    body = {
        "snippet": {"title": title[:100], "description": description[:4900],
                    "tags": tags, "categoryId": settings.youtube_category,
                    "defaultLanguage": "hi", "defaultAudioLanguage": "hi"},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(str(path), chunksize=8 * 1024 * 1024, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        status, resp = req.next_chunk(num_retries=3)
        if status and progress:
            progress(status.progress())
    title = resp.get("snippet", {}).get("channelTitle")
    if title and not CHANNEL.exists():
        CHANNEL.write_text(json.dumps({"id": resp["snippet"].get("channelId", ""), "title": title, "thumb": ""},
                                      ensure_ascii=False))
    return resp["id"]


def upload(job: Job, privacy: str | None = None, log=print, interactive: bool = False) -> str:
    if not job.state.output or not Path(job.state.output).exists():
        raise RuntimeError("This job has no finished video yet.")
    meta = make_metadata(job)
    vid = upload_file(job.state.output, meta.title, meta.description, meta.tags,
                      privacy or settings.youtube_privacy,
                      progress=lambda f: log(f"Uploading… {int(f * 100)}%"), interactive=interactive)
    job.state.youtube_id = vid
    job.save()
    log(f"Uploaded: https://youtu.be/{vid}")
    return vid
