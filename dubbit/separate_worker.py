"""Split a wav into dialogue and music/effects with Demucs, a few minutes at a time.

Run as a child process (so a crash or the model's memory never touches the app):
    python -m dubbit.separate_worker in.wav dialogue.wav bgm.wav [--device mps]

The audio is processed in 5-minute pieces with a few seconds of overlap that are
cross-faded, so memory stays around 2-3 GB however long the input is. Prints
"PROGRESS <0..1>" lines for the app to show.
"""
from __future__ import annotations

import argparse
import os
import sys

os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")

CHUNK = 300.0   # seconds per piece
MARGIN = 3.0    # extra context on each side of a piece
XFADE = 0.5     # cross-fade between pieces


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("dialogue")
    ap.add_argument("bgm")
    ap.add_argument("--model", default="htdemucs")
    ap.add_argument("--device", default="mps")
    a = ap.parse_args()

    import numpy as np
    import soundfile as sf
    import torch
    from demucs.apply import apply_model
    from demucs.pretrained import get_model

    model = get_model(a.model)
    model.eval()
    sr = model.samplerate
    vi = model.sources.index("vocals")
    device = a.device
    if device == "mps" and not torch.backends.mps.is_available():
        device = "cpu"

    info = sf.info(a.src)
    if info.samplerate != sr:
        sys.exit(f"expected {sr} Hz input, got {info.samplerate}")
    total = info.frames
    chunk, margin, xf = int(CHUNK * sr), int(MARGIN * sr), int(XFADE * sr)
    ramp = np.linspace(0, 1, xf, dtype=np.float32)[:, None]

    import time
    last = [0.0]

    def separate(x: np.ndarray, done: int, span: int) -> tuple[np.ndarray, np.ndarray]:
        wav = torch.from_numpy(x.T.copy())
        ref = wav.mean(0)
        mean, std = ref.mean(), ref.std() + 1e-8
        n = wav.shape[-1]

        def tick(d: dict) -> None:  # every few seconds of audio the model finishes
            if d.get("state") == "end" and time.time() - last[0] > 0.5:
                last[0] = time.time()
                frac = min(1.0, (d.get("segment_offset", 0) + 8 * sr) / n)
                print(f"PROGRESS {(done + frac * span) / total:.4f}", flush=True)

        with torch.no_grad():
            out = apply_model(model, ((wav - mean) / std)[None], device=device, split=True,
                              overlap=0.25, progress=False, callback=tick)[0]
        out = out * std + mean
        voc = out[vi]
        rest = out.sum(0) - voc
        return voc.T.cpu().numpy(), rest.T.cpu().numpy()

    with sf.SoundFile(a.src) as fin, \
            sf.SoundFile(a.dialogue, "w", sr, 2, "PCM_16") as fv, \
            sf.SoundFile(a.bgm, "w", sr, 2, "PCM_16") as fb:
        tail_v = tail_b = None
        s = 0
        while s < total:
            e = min(total, s + chunk)
            lo, hi = max(0, s - margin), min(total, e + margin)
            fin.seek(lo)
            x = fin.read(hi - lo, dtype="float32", always_2d=True)
            if x.shape[1] == 1:
                x = np.repeat(x, 2, axis=1)
            v, b = separate(x[:, :2], s, e - s)
            cut = s - lo
            cv, cb = v[cut:cut + (e - s)], b[cut:cut + (e - s)]
            if tail_v is not None:
                n = min(xf, len(cv), len(tail_v))
                cv[:n] = tail_v[:n] * (1 - ramp[:n]) + cv[:n] * ramp[:n]
                cb[:n] = tail_b[:n] * (1 - ramp[:n]) + cb[:n] * ramp[:n]
            fv.write(np.clip(cv, -1, 1))
            fb.write(np.clip(cb, -1, 1))
            end = cut + (e - s)
            tail_v, tail_b = v[end:end + xf], b[end:end + xf]
            s = e
            print(f"PROGRESS {s / total:.4f}", flush=True)


if __name__ == "__main__":
    main()
