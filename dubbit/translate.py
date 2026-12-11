"""Translation with Claude: natural spoken Hindi, phrase-by-phrase sized to the
actor's mouth movement, with emotion directions for the voice."""
from __future__ import annotations

import json
from functools import lru_cache

from pydantic import BaseModel

from . import audio, claude
from .config import settings
from .job import EMOTIONS

CACHE = settings.cache_dir / "translate"
CACHE.mkdir(parents=True, exist_ok=True)
PROMPT_VERSION = 2

SYSTEM = f"""You are the dialogue writer for a professional Hindi dub of video-game cutscenes, \
in the style of the best Indian dubs of Hollywood films. Viewers must forget it is a dub.

Language:
- Natural, spoken Hindi (Hindustani) as people really talk in India, in Devanagari script. Use the \
everyday English words Hindi speakers actually say (car, phone, bro, boss, cash, police, plan...), \
written in Devanagari. Never stiff or bookish.
- Keep names of people, places, gangs, brands and vehicles (in Devanagari).
- Keep each character's personality, attitude, humour, sarcasm and swearing. Swearing becomes the \
Hindi equivalent a dubbed film would use, at a similar strength. Street characters sound street.
- Translate meaning and intent, not words. Jokes and idioms must land in Hindi.
- Keep how characters address each other consistent (तू/तुम/आप) across the scene.

Lip sync (critical):
- Every line is split into phrases at the points where the actor pauses. Each Hindi phrase is \
played exactly while the actor's mouth moves for that phrase, so its length must match: aim for \
target_chars (±15%). Never leave a phrase much shorter, or the mouth moves in silence.
- You may move words between phrases to suit Hindi word order, but each phrase must sound natural \
on its own with a pause after it. Return exactly as many phrases as you were given.
- A phrase that is only a short sound ("Hey", "No", "What?") gets a short Hindi equivalent ("अरे", \
"नहीं", "क्या?").

Performance:
- For each line choose 0-2 directions for the voice actor from this list: {", ".join(EMOTIONS)}. \
Use the scene, the words and the "sounds" description (how loud/high/fast the original actor spoke \
compared with their normal voice). Leave it empty for neutral delivery. Shouting needs a much \
louder original; whispering a much quieter one.
- Punctuation shapes delivery: use "!" for force, "?" for questions, "..." for hesitation.

Do not add brackets, notes, quotes or transliteration in the Hindi text."""


class LineOut(BaseModel):
    id: int
    emotion: list[str]
    phrases: list[str]


class Batch(BaseModel):
    lines: list[LineOut]


class Rewritten(BaseModel):
    phrases: list[str]


def _call(user: str, schema: type[BaseModel], max_tokens: int = 16000) -> BaseModel:
    return claude.ask(SYSTEM, user, schema, max_tokens=max_tokens)


def _clean_emotions(tags: list[str]) -> list[str]:
    out = []
    for t in tags:
        t = t.strip().strip("[]").lower()
        if t in EMOTIONS and t not in out:
            out.append(t)
    return out[:2]


def translate_batch(lines: list[dict], context: str, previous: list[dict]) -> dict[int, dict]:
    """lines: [{id, character, sounds, phrases:[{sec, en, target_chars}]}]
    -> {id: {"emotion": [...], "phrases": [hindi, ...]}}"""
    key = audio.text_hash(PROMPT_VERSION, settings.claude_model, context, lines, previous)
    cached = CACHE / f"{key}.json"
    if cached.exists():
        return {int(k): v for k, v in json.loads(cached.read_text()).items()}

    if settings.mock_claude:
        result = {l["id"]: {"emotion": [], "phrases": [p["en"] for p in l["phrases"]]} for l in lines}
    else:
        user = (
            f"Scene context: {context or 'Video game cutscene.'}\n\n"
            + (f"Lines just before this batch (for continuity):\n"
               f"{json.dumps(previous, ensure_ascii=False)}\n\n" if previous else "")
            + "Translate these lines:\n" + json.dumps(lines, ensure_ascii=False)
        )
        batch: Batch = _call(user, Batch)
        result = {}
        for l in batch.lines:
            result[l.id] = {"emotion": _clean_emotions(l.emotion), "phrases": [p.strip() for p in l.phrases]}
        for l in lines:
            got = result.get(l["id"])
            if got is None:
                raise RuntimeError(f"Claude skipped line {l['id']}; run again.")
            want = len(l["phrases"])
            if len(got["phrases"]) != want:  # keep timing usable even if the count is off
                text = " ".join(got["phrases"]).split()
                per = max(1, len(text) // want)
                got["phrases"] = [" ".join(text[i * per:(i + 1) * per if i < want - 1 else None])
                                  for i in range(want)]
    cached.write_text(json.dumps(result, ensure_ascii=False))
    return result


def refit(english: list[str], hindi: list[str], targets: list[int], character: str | None,
          context: str) -> list[str]:
    """Rewrite a line's phrases to new lengths (used when one doesn't fit the mouth)."""
    key = audio.text_hash(PROMPT_VERSION, "refit", settings.claude_model, english, hindi, targets)
    cached = CACHE / f"{key}.json"
    if cached.exists():
        return json.loads(cached.read_text())
    if settings.mock_claude:
        out = [h[:t] if len(h) > t else h for h, t in zip(hindi, targets)]
    else:
        rows = [{"en": e, "current_hindi": h, "current_chars": len(h), "target_chars": t}
                for e, h, t in zip(english, hindi, targets)]
        user = (f"Scene context: {context}\nCharacter: {character or 'unknown'}\n"
                f"This dubbed line doesn't fit the actor's mouth movement. Rewrite each phrase to "
                f"its target_chars (±10%), keeping meaning, tone and natural spoken Hindi. "
                f"Return the same number of phrases.\n{json.dumps(rows, ensure_ascii=False)}")
        out = [p.strip() for p in _call(user, Rewritten, 4000).phrases]
        if len(out) != len(hindi):
            out = hindi
    cached.write_text(json.dumps(out, ensure_ascii=False))
    return out


class FitLine(BaseModel):
    id: int
    phrases: list[str]


class FitBatch(BaseModel):
    lines: list[FitLine]


def fit_batch(lines: list[dict], context: str) -> dict[int, list[str]]:
    """Resize phrases that are too long/short for their mouth window, with exact feedback.

    lines: [{id, character, phrases:[{en, hindi, chars, target_chars}]}] -> {id: [hindi...]}
    Free in ElevenLabs credits: this happens before anything is recorded.
    """
    key = audio.text_hash(PROMPT_VERSION, "fit", settings.claude_model, context, lines)
    cached = CACHE / f"{key}.json"
    if cached.exists():
        return {int(k): v for k, v in json.loads(cached.read_text()).items()}
    if settings.mock_claude:
        result = {l["id"]: [p["hindi"] for p in l["phrases"]] for l in lines}
    else:
        user = (f"Scene context: {context}\n\nThese dubbed lines don't fit the actors' mouth "
                f"movement. Characters are counted as Unicode code points (every matra, nukta and "
                f"virama counts as one). For each phrase, rewrite the Hindi to its target_chars "
                f"(±10%): cut or add words, use shorter or longer synonyms, keep meaning, tone and "
                f"natural spoken Hindi. Phrases already close to target can stay. Return every line "
                f"with the same number of phrases.\n{json.dumps(lines, ensure_ascii=False)}")
        batch: FitBatch = _call(user, FitBatch)
        result = {}
        for l in lines:
            got = next((x for x in batch.lines if x.id == l["id"]), None)
            old = [p["hindi"] for p in l["phrases"]]
            result[l["id"]] = ([p.strip() for p in got.phrases]
                               if got and len(got.phrases) == len(old) else old)
    cached.write_text(json.dumps(result, ensure_ascii=False))
    return result
