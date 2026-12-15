#!/usr/bin/env python3
"""Split an audio (or video) file into dialogue and background music/effects.

Usage:
    python separate_audio.py input.mp3
    python separate_audio.py input.mp4 -o out_folder --format mp3
    python separate_audio.py input.wav --model htdemucs_ft      # slower, a bit cleaner

Writes two files next to the input (or into -o):
    <name>_dialogue.wav   voices only
    <name>_bgm.wav        everything else (music, effects, ambience)

Needs: pip install demucs   and   ffmpeg on PATH.
Runs locally on your Mac (Apple GPU if available, otherwise CPU). No API, no credits.
"""
import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    return p.returncode == 0, p.stderr


def main():
    ap = argparse.ArgumentParser(description="Separate dialogue from background music.")
    ap.add_argument("input", help="audio or video file")
    ap.add_argument("-o", "--out", help="output folder (default: next to the input)")
    ap.add_argument("--model", default="htdemucs",
                    help="htdemucs (default, fast) or htdemucs_ft (slower, slightly better)")
    ap.add_argument("--format", choices=["wav", "mp3"], default="wav")
    ap.add_argument("--device", choices=["auto", "mps", "cuda", "cpu"], default="auto")
    args = ap.parse_args()

    src = Path(args.input).expanduser().resolve()
    if not src.exists():
        sys.exit(f"File not found: {src}")
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg is not installed (brew install ffmpeg)")
    out_dir = Path(args.out).expanduser().resolve() if args.out else src.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.device == "auto":
        devices = ["cpu"]
        try:
            import torch
            if torch.cuda.is_available():
                devices.insert(0, "cuda")
            elif torch.backends.mps.is_available():
                devices.insert(0, "mps")
        except ImportError:
            sys.exit("demucs is not installed (pip install demucs)")
    else:
        devices = [args.device]

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        # Decode anything (mp4, mkv, mp3, m4a...) to a plain stereo 44.1 kHz wav first.
        wav = tmp / "input.wav"
        print(f"Reading {src.name} ...")
        ok, err = run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn",
                       "-ac", "2", "-ar", "44100", str(wav)])
        if not ok:
            sys.exit(f"ffmpeg could not read the file:\n{err[-500:]}")

        for dev in devices:
            print(f"Separating with {args.model} on {dev} (this can take a few minutes) ...")
            ok, err = run([sys.executable, "-m", "demucs", "--two-stems", "vocals",
                           "-n", args.model, "-d", dev, "-o", str(tmp / "sep"), str(wav)])
            if ok:
                break
            print(f"  failed on {dev}: {err.strip().splitlines()[-1] if err.strip() else 'unknown error'}")
        else:
            sys.exit("Demucs failed on every device.")

        stems = tmp / "sep" / args.model / "input"
        results = {"dialogue": stems / "vocals.wav", "bgm": stems / "no_vocals.wav"}
        for label, f in results.items():
            dest = out_dir / f"{src.stem}_{label}.{args.format}"
            if args.format == "mp3":
                ok, err = run(["ffmpeg", "-y", "-v", "error", "-i", str(f),
                               "-codec:a", "libmp3lame", "-q:a", "2", str(dest)])
                if not ok:
                    sys.exit(f"mp3 conversion failed:\n{err[-500:]}")
            else:
                shutil.copyfile(f, dest)
            print(f"  {label:8s} -> {dest}")

    print("Done.")


if __name__ == "__main__":
    main()
