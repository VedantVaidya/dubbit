# dubbit

Automatic Hindi dubbing for game cutscene videos. Give it an original-language video; you get back
the same video with Hindi voices over the original music and sound effects, ready for YouTube.

```
video ─▶ extract audio ─▶ Demucs: split voices / music+SFX ─▶ ElevenLabs Scribe: transcript + who speaks
      ─▶ recognise characters by voice ─▶ Claude: natural Hindi, sized to each line's timing
      ─▶ credit check ─▶ ElevenLabs TTS (one voice per character) ─▶ fit timing ─▶ mix ─▶ MP4 ─▶ YouTube
```

## Setup (once)

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e .
cp .env.example .env        # then fill in the keys
```

- **ElevenLabs**: `ELEVENLABS_API_KEY` in `.env`.
- **Claude** (translation): `ANTHROPIC_API_KEY` in `.env` (from console.anthropic.com).
- **YouTube** (optional): in Google Cloud Console, enable *YouTube Data API v3*, create an OAuth client
  of type *Desktop app*, and save its JSON as `secrets/client_secret.json`. The first upload opens a
  browser to sign in. Until Google audits your API project, uploads are forced to **private**; switch
  them to public in YouTube Studio.

## Use it

```bash
.venv/bin/dubbit ui                       # web UI at http://127.0.0.1:7860
# or the command line:
.venv/bin/dubbit run ~/Videos/mission.mp4 --context "GTA V mission: Michael, Franklin, Lamar"
.venv/bin/dubbit watch --upload           # dub every video dropped into inbox/
```

A run **pauses** in two cases, and waits for you:

1. **New speaker** (`needs_voices`). Pick a character name and an ElevenLabs voice in the *Voices*
   tab (or `dubbit assign <job> speaker_0 --character Franklin --voice "Adam"`). That character keeps
   the same voice in every later video, and is recognised automatically by voice next time. Use
   `ORIGINAL` as the character to leave someone undubbed.
2. **Credits** (`needs_approval`). The estimated voice cost is over `MAX_CREDITS_PER_RUN`. Press
   *Approve credits & continue* (or `dubbit resume <job> --approve`).

Then `dubbit resume <job>` (or *Continue dubbing*). The result is `jobs/<job>/output/<name>_hindi.mp4`.

### Fixing lines
In *Review lines*, edit the Hindi text (or who speaks a line), *Save edits*, *Continue dubbing*.
Only the changed lines are regenerated.

## How credits are protected

| What | Cost | Protection |
|---|---|---|
| Transcription (Scribe) | per audio minute | cached by audio hash; only the separated voice track is sent |
| Voice lines (TTS) | per character | estimated **before** generating; run pauses above `MAX_CREDITS_PER_RUN`; hard cap enforced on every call; each line cached by text+voice+settings, so re-runs and edits never pay twice |
| Too-long lines | extra credits for those lines only | sped up to `MAX_SPEEDUP` first; only then shortened by Claude and regenerated (`SHORTEN_RETRY=0` to disable) |
| Voices list, credit balance | free | — |

`dubbit credits` shows your balance; `dubbit estimate <job>` shows what's left to pay for.
For testing, `TTS_MODEL=eleven_v4_turbo` costs about half per character (flash models sound flat and ignore emotions).

### Free test mode
`MOCK_ELEVENLABS=1` and `MOCK_CLAUDE=1` in `.env` run the whole pipeline with **no paid calls**:
speech is found by silence detection (or read from `<video>.transcript.json`), voices come from
macOS `say` (Lekha speaks Hindi), and "translation" copies the original text.

## Files

```
dubbit/            code (pipeline.py is the heart)
jobs/<job>/        per video: state.json, segments.json (every line), stems/, speakers/, clips/, output/
library/           characters.json: character → voice + voice fingerprints
cache/             paid results (transcripts, translations, voice lines). Don't delete if you want reuse.
inbox/             drop videos here for `dubbit watch`
```

## Settings worth knowing (`.env`)

- `SOURCE_LANGUAGE=en` — language of the original video (empty = auto-detect).
- `TTS_MODEL` — `eleven_v4` (default: acts out emotions like `[angry]`), `eleven_v4_turbo` (half price), `eleven_flash_v2_5` (cheapest, flat).
- `MAX_SPEEDUP` / `MIN_SPEED` — how far a Hindi line may be sped up or slowed to match the lips (1.25 / 0.82).

## Project groups

Group your videos by game (e.g. "GTA V"). Videos in a group share one cast: Michael keeps the
same voice in every GTA V video, and speakers are recognised only against that group's characters.
Each group also has its own voice list: **Voices** (home page) or **Manage voices** (Cast tab) lets
you rename a voice or remove it from that group's dropdown. Your ElevenLabs account and other groups
don't change. A new group starts with every voice in your account.
Terminal: `dubbit run video.mp4 --group "GTA V"` (a new name creates the group), `dubbit groups`.

## Claude: your plan, not the API

By default (`CLAUDE_BACKEND=cli`) dubbit runs the `claude` terminal command, so script writing,
emotions, lip fitting and YouTube text use your Claude plan's usage limits, with no API cost.
Stay logged in to Claude Code on this Mac. The API key is removed from that command's environment,
and calls are kept small (no tools, connected apps, skills or settings, ~1k tokens of overhead).
If your plan's limit runs out, the job pauses ("Waiting for Claude"); press Try again after
it resets. It never switches to the API on its own. Set `CLAUDE_BACKEND=api` to use
`ANTHROPIC_API_KEY` instead.

## How it makes the dub look real

- **Emotion**: each line's delivery (loudness, pitch, pace vs. that character's normal) is measured and Claude tags it (angry, sarcastic, whispering…); Eleven v4 performs it.
- **Lip timing**: every phrase where the mouth moves gets its own Hindi phrase, written to the right length, placed at the exact moment, and nudged in speed. Lines that still don't fit are rewritten once and re-recorded.
- **Grunts, laughs, breaths** keep the actor's original audio.
- **Loudness** of each phrase follows the original (shouts stay loud, whispers quiet).
- The real cost is learned from your ElevenLabs balance, so the credit estimate gets more accurate after each run.
- `HINDI_CHARS_PER_SEC=14` — how long Claude may make each line. Lower it if lines often get sped up.
- `MAX_SPEEDUP=1.25` — maximum speed-up applied to fit a line in its slot.
- `SPEAKER_MATCH_THRESHOLD=0.80` — how sure the voice match must be to auto-assign a character.
- `DEMUCS_DEVICE=mps` — Apple GPU; falls back to CPU automatically.
- `TTS_SEND_CONTEXT=1` — sends the neighbouring lines to ElevenLabs for smoother delivery.

## Notes
- Use ElevenLabs library voices (or voices you design) for characters. Cloning the original actors'
  voices needs their consent under ElevenLabs' terms.
- Game footage is the publisher's copyright: expect Content ID claims on YouTube.
