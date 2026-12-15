"""Download a YouTube video as MP4 (best quality) using yt-dlp.

Install:  pip install -U yt-dlp      (ffmpeg is also needed; you already have 
it)
Usage:    python download_youtube.py "https://www.youtube.com/watch?v=..."
        python download_youtube.py URL --out ~/Videos --max-height 1080
"""
import argparse
from pathlib import Path

from yt_dlp import YoutubeDL                           


def download(url: str, out_dir: str = "downloads", max_height: int | None =
None) -> Path:
    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    # best video + best audio, merged by ffmpeg; optionally capped at a resolution
    fmt = f"bv*[height<={max_height}]+ba/b[height<={max_height}]" if max_height else "bv*+ba/b"
    opts = {
        "format": fmt,
        "merge_output_format": "mp4",
        "outtmpl": str(out / "%(title)s.%(ext)s"),
        "restrictfilenames": True,   # safe file names (no spaces/special characters)
        "noplaylist": True,          # a playlist link downloads just that one video
    }
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        return Path(ydl.prepare_filename(info)).with_suffix(".mp4")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Download a YouTube video as MP4")
    p.add_argument("url")
    p.add_argument("--out", default="downloads", help="folder to save into (default: ./downloads)")
    p.add_argument("--max-height", type=int, help="limit resolution, e.g. 1080 or 720")
    a = p.parse_args()
    print("Saved:", download(a.url, a.out, a.max_height))