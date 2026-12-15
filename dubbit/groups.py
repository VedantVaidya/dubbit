"""Project groups (e.g. "GTA V").

Projects in a group share one cast: the same characters, the same voices and the
same voice fingerprints for automatic recognition. Each group also has its own
voice list: you can hide voices you don't want or give them a name that makes
sense for that game. Neither changes your ElevenLabs account or other groups.
A new group starts with every voice in your account, under its normal name.

library/groups.json
  {"gta-v": {"name": "GTA V", "created": 0, "hidden": [voice_id], "names": {voice_id: "..."}}}
library/groups/<id>/characters.json   (that group's characters)
"""
from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path

from .config import settings

FILE = settings.library_dir / "groups.json"
DIR = settings.library_dir / "groups"
LEGACY_CHARACTERS = settings.library_dir / "characters.json"


def _read() -> dict:
    return json.loads(FILE.read_text()) if FILE.exists() else {}


def _write(data: dict) -> None:
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.replace(FILE)


def load_all() -> dict:
    data = _read()
    if not data:  # first run: one group, holding any characters made before groups existed
        gid = "my-videos"
        data = {gid: {"name": "My videos", "created": time.time(), "hidden": [], "names": {}}}
        _write(data)
        if LEGACY_CHARACTERS.exists():
            chars_path(gid).write_text(LEGACY_CHARACTERS.read_text())  # old file kept as a backup
    return data


def exists(gid: str) -> bool:
    return gid in load_all()


def get(gid: str) -> dict:
    g = load_all().get(gid)
    if g is None:
        raise KeyError(f"No group '{gid}'")
    return g


def default_id() -> str:
    """The most recently created group."""
    data = load_all()
    return max(data, key=lambda k: data[k].get("created", 0))


def sort_key(gid: str, g: dict) -> float:
    """Dragged order first; otherwise newest first."""
    return g["order"] if g.get("order") is not None else -g.get("created", 0)


def reorder(ids: list[str]) -> None:
    data = load_all()
    for i, gid in enumerate(ids):
        if gid in data:
            data[gid]["order"] = i
    _write(data)


def find(name_or_id: str) -> str | None:
    data = load_all()
    if name_or_id in data:
        return name_or_id
    for gid, g in data.items():
        if g["name"].strip().lower() == name_or_id.strip().lower():
            return gid
    return None


def create(name: str) -> str:
    name = name.strip()
    if not name:
        raise ValueError("Give the group a name")
    data = load_all()
    if find(name):
        raise ValueError(f"A group called '{name}' already exists")
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "group"
    gid, n = base, 2
    while gid in data:
        gid, n = f"{base}-{n}", n + 1
    data[gid] = {"name": name, "created": time.time(), "hidden": [], "names": {}}
    _write(data)
    return gid


def rename(gid: str, name: str) -> None:
    name = name.strip()
    if not name:
        raise ValueError("Give the group a name")
    other = find(name)
    if other and other != gid:
        raise ValueError(f"A group called '{name}' already exists")
    data = load_all()
    data[gid]["name"] = name
    _write(data)


def set_playlist(gid: str, playlist: dict | None) -> None:
    """The YouTube playlist this group's videos go into: {"id", "title"} or None."""
    data = load_all()
    if gid in data:
        if playlist:
            data[gid]["playlist"] = playlist
        else:
            data[gid].pop("playlist", None)
        _write(data)


def delete(gid: str) -> None:
    data = load_all()
    if len(data) == 1:
        raise ValueError("You need at least one group")
    data.pop(gid, None)
    _write(data)
    shutil.rmtree(DIR / gid, ignore_errors=True)


def chars_path(gid: str) -> Path:
    d = DIR / gid
    d.mkdir(parents=True, exist_ok=True)
    return d / "characters.json"


# ------------------------------------------------------------------ the group's voice list
def voices(gid: str, account_voices: list[dict], include_hidden: bool = False) -> list[dict]:
    """Your account's voices as this group shows them (its names, without hidden ones)."""
    g = get(gid)
    hidden, names = set(g.get("hidden", [])), g.get("names", {})
    out = []
    for v in account_voices:
        if v["voice_id"] in hidden and not include_hidden:
            continue
        out.append({**v, "original_name": v["name"], "name": names.get(v["voice_id"]) or v["name"],
                    "renamed": v["voice_id"] in names, "hidden": v["voice_id"] in hidden})
    return out


def voice_name(gid: str, voice_id: str, fallback: str | None = None) -> str | None:
    return get(gid).get("names", {}).get(voice_id) or fallback


def set_voice(gid: str, voice_id: str, name: str | None = None, hidden: bool | None = None) -> None:
    data = load_all()
    g = data[gid]
    if name is not None:
        if name.strip():
            g.setdefault("names", {})[voice_id] = name.strip()
        else:
            g.setdefault("names", {}).pop(voice_id, None)  # back to the ElevenLabs name
    if hidden is not None:
        h = set(g.get("hidden", []))
        h.add(voice_id) if hidden else h.discard(voice_id)
        g["hidden"] = sorted(h)
    _write(data)
