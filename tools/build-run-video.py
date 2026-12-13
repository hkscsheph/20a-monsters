#!/usr/bin/env python3
"""Build the 15 second "monsters run" clip.

The pipeline is the one in the brief, spelled out:

    n ← 1
    next ← False
    video ← 15 s of black
    while n < 5 and not next:
        tempPNG ← assets/monster<n>.png
        tempPNG ← restyled into monster1's palette, background removed
        if tempPNG looks like monster1:
            tempVideo ← tempPNG running right → left over transparency
            video ← tempVideo over video
            next ← True ; n ← n + 1

The four drawings are already transparent PNGs; they are re-keyed anyway so the
clip is guaranteed to have clean edges. Each monster gets its own 3.75 s slot,
so four of them fill exactly 15 s and the clip loops seamlessly.

    python3 tools/build-run-video.py               # assets/monsters-run.mp4
    python3 tools/build-run-video.py --alpha       # also a WebM with alpha
    python3 tools/build-run-video.py --stills      # just the restyled PNGs

Needs Pillow, numpy and an ffmpeg binary (imageio-ffmpeg provides one).
"""

import argparse
import colorsys
import math
import os
import subprocess
import sys
from collections import deque

import numpy as np
from PIL import Image, ImageFilter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(ROOT, "assets")
OUT_MP4 = os.path.join(ASSETS, "monsters-run.mp4")
OUT_WEBM = os.path.join(ASSETS, "monsters-run.webm")

W, H = 1280, 720
FPS = 30
DURATION = 15.0
COUNT = 4
SLOT = DURATION / COUNT          # 3.75 s per monster
FIG_H = 0.62 * H                 # drawn height of one monster
OFFSETS = (26, 52, 80)           # speed smear, trailing behind the run
ALPHA_FLOOR = 24                 # anything fainter than this is background


# --------------------------------------------------------------- images ---

def load_rgba(path):
    return Image.open(path).convert("RGBA")


def remove_background(img):
    """Drop anything connected to the border that is (nearly) transparent,
    then clean up the alpha ramp so the edge has no haze."""
    a = np.array(img)
    alpha = a[..., 3]
    clear = alpha <= ALPHA_FLOOR

    seen = np.zeros(alpha.shape, dtype=bool)
    q = deque()
    h, w = alpha.shape
    for x in range(w):
        for y in (0, h - 1):
            if clear[y, x] and not seen[y, x]:
                seen[y, x] = True
                q.append((y, x))
    for y in range(h):
        for x in (0, w - 1):
            if clear[y, x] and not seen[y, x]:
                seen[y, x] = True
                q.append((y, x))
    while q:
        y, x = q.popleft()
        for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            ny, nx = y + dy, x + dx
            if 0 <= ny < h and 0 <= nx < w and clear[ny, nx] and not seen[ny, nx]:
                seen[ny, nx] = True
                q.append((ny, nx))

    a[..., 3] = np.where(seen, 0, alpha)
    # normalise the remaining ramp: 24 → 0, 255 → 255
    al = a[..., 3].astype(np.float32)
    al = np.clip((al - ALPHA_FLOOR) * 255.0 / (255.0 - ALPHA_FLOOR), 0, 255)
    a[..., 3] = al.astype(np.uint8)
    return Image.fromarray(a, "RGBA")


def lab_channels(img):
    """Pillow's LAB: L 0..255, a/b offset by 128."""
    return np.array(img.convert("RGB").convert("LAB"), dtype=np.float32)


def from_lab(lab, alpha):
    rgb = Image.fromarray(np.clip(lab, 0, 255).astype(np.uint8), "LAB").convert("RGB")
    out = rgb.convert("RGBA")
    out.putalpha(alpha)
    return out


def reference_stats(lab, mask):
    """Mean / spread / sorted values of the reference drawing, per LAB channel."""
    channels = []
    for c in range(3):
        v = lab[..., c][mask]
        channels.append({"mean": float(v.mean()), "std": float(v.std()), "sorted": np.sort(v)})
    return {"channels": channels, "lab": lab, "mask": mask}


def reinhard(lab, mask, stats):
    """Match the colour mean / spread of a drawing to the reference."""
    out = lab.copy()
    for c, st in enumerate(stats["channels"]):
        s = lab[..., c][mask]
        if s.std() < 1e-3 or st["std"] < 1e-3:
            continue
        out[..., c][mask] = (s - s.mean()) / s.std() * st["std"] + st["mean"]
    return out


def hist_match(lab, mask, stats):
    """Per-channel rank match: stronger, used when the first pass falls short."""
    out = lab.copy()
    for c, st in enumerate(stats["channels"]):
        rv = st["sorted"]
        v = lab[..., c][mask]
        if v.size < 8:
            continue
        order = np.argsort(v, kind="stable")
        values = np.empty_like(v)
        values[order] = rv[np.minimum(np.arange(v.size) * rv.size // v.size, rv.size - 1)]
        out[..., c][mask] = values
    return out


def style_histogram(lab, mask, bins=(12, 6, 6)):
    """A coarse LAB histogram of the opaque pixels — the "look" of a drawing."""
    L = np.clip(lab[..., 0][mask] / 256, 0, 0.999)
    A = np.clip(lab[..., 1][mask] / 256, 0, 0.999)
    B = np.clip(lab[..., 2][mask] / 256, 0, 0.999)
    h, _ = np.histogramdd(np.stack([L, A, B], axis=1), bins=bins, range=((0, 1), (0, 1), (0, 1)))
    return h.ravel() / max(1, h.sum())


def similarity(a_lab, b_lab, a_mask, b_mask):
    """1.0 = identical palette, 0 = nothing in common."""
    ha = style_histogram(a_lab, a_mask)
    hb = style_histogram(b_lab, b_mask)
    inter = np.minimum(ha, hb).sum()
    chroma = abs(np.median(a_lab[..., 1][a_mask]) - np.median(b_lab[..., 1][b_mask])) / 128.0
    return float(max(0.0, inter - 0.35 * chroma))


def restyle(img, stats, threshold=0.85):
    """Imitate monster1's palette. Returns (image, similarity, attempts)."""
    mask = np.array(img)[..., 3] > 32
    lab = lab_channels(img)
    alpha = img.split()[3]
    best = None

    passes = (
        reinhard,
        lambda l, m, st: hist_match(reinhard(l, m, st), m, st),
    )
    for attempt, fn in enumerate(passes, start=1):
        out_img = from_lab(fn(lab, mask, stats), alpha)
        score = similarity(lab_channels(out_img), stats["lab"], mask, stats["mask"])
        best = (out_img, score, attempt)
        if score >= threshold:
            break
    return best


# ------------------------------------------------------------- animation ---

def sprite_layer(img, alpha_scale=1.0, blur=0.0, stretch=1.0):
    """The drawing on its own, scaled to FIG_H."""
    h = int(FIG_H)
    w = max(1, int(round(img.width * h / img.height)))
    s = img.resize((max(1, int(w * stretch)), h), Image.LANCZOS)
    if blur > 0:
        s = s.filter(ImageFilter.GaussianBlur(blur))
    if alpha_scale != 1.0:
        a = np.array(s)
        a[..., 3] = (a[..., 3].astype(np.float32) * alpha_scale).astype(np.uint8)
        s = Image.fromarray(a, "RGBA")
    return s


def rotated(sprite, angle, squash):
    """Tilt + a little squash so the run reads as weight on the ground."""
    w = max(1, int(round(sprite.width * squash)))
    h = max(1, int(round(sprite.height / squash)))
    s = sprite.resize((w, h), Image.BILINEAR)
    return s.rotate(angle, resample=Image.BICUBIC, expand=True)


def draw_runner(video, sprite, trail, t):
    """Composite one monster onto the (transparent) frame for slot-time t."""
    p = t / SLOT
    x = W - p * (W + sprite.width)                 # right edge → off the left
    hop = abs(math.sin(math.pi * t / 0.42))        # ~2.4 hops a second
    y = (H - FIG_H) * 0.55 - hop * 16
    lean = -4.5 + math.sin(2 * math.pi * t / 0.84) * 2.0
    squash = 1 + 0.035 * math.sin(2 * math.pi * t / 0.84)

    body = rotated(sprite, lean, squash)
    cx = x + (sprite.width - body.width) / 2
    cy = y - (body.height - sprite.height)

    # speed smear: ghosts trailing to the right, since it runs left
    for i, dx in enumerate(OFFSETS, start=1):
        ghost = rotated(trail[i - 1], lean, squash)
        gx = cx + dx - (ghost.width - body.width) / 2
        gy = cy + hop * 0.35
        video.alpha_composite(ghost, (int(round(gx)), int(round(gy))))

    # the body goes on last, on top of its own smear
    video.alpha_composite(body, (int(round(cx)), int(round(cy))))


def frame_at(sprites, trails, t):
    video = Image.new("RGBA", (W, H), (0, 0, 0, 0))   # transparent, as briefed
    for i in range(COUNT):
        tt = t - i * SLOT
        if 0 <= tt <= SLOT:
            draw_runner(video, sprites[i], trails[i], tt)
    return video


# ------------------------------------------------------------------ encode ---

def ffmpeg_bin():
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def encode(frames, path, extra=(), pix_fmt="rgb24", codec=("libx264",)):
    cmd = [
        ffmpeg_bin(), "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", pix_fmt, "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
        "-c:v", *codec, *extra,
    ]
    if path.endswith(".mp4"):
        cmd += ["-pix_fmt", "yuv420p", "-crf", "20", "-preset", "slow", "-movflags", "+faststart"]
    else:
        cmd += ["-pix_fmt", "yuva420p", "-b:v", "0", "-crf", "34", "-row-mt", "1"]
    cmd.append(path)
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    for frame in frames:
        proc.stdin.write(frame.tobytes())
    proc.stdin.close()
    if proc.wait() != 0:
        raise SystemExit(f"ffmpeg failed for {path}")


# -------------------------------------------------------------------- main ---

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--alpha", action="store_true", help="also write a transparent WebM")
    ap.add_argument("--stills", action="store_true", help="only write the restyled PNGs")
    ap.add_argument("--preview", default="", help="also write one still frame here")
    args = ap.parse_args()

    ref = remove_background(load_rgba(os.path.join(ASSETS, "monster1.png")))
    ref_lab = lab_channels(ref)
    ref_mask = np.array(ref)[..., 3] > 32
    stats = reference_stats(ref_lab, ref_mask)
    print(f"reference: monster1 {ref.size}, mean L={ref_lab[...,0][ref_mask].mean():.0f}")

    sprites, trails = [], []
    for n in range(1, COUNT + 1):
        temp = remove_background(load_rgba(os.path.join(ASSETS, f"monster{n}.png")))
        temp, score, attempts = restyle(temp, stats)
        print(f"monster{n}: style match {score:.3f} after {attempts} pass(es)"
              + ("" if score >= 0.85 else "  (closest match kept)"))
        sprites.append(sprite_layer(temp))
        trails.append([
            sprite_layer(temp, a, b, st)
            for a, b, st in ((0.20, 2.0, 1.06), (0.11, 4.5, 1.16), (0.055, 8.0, 1.3))
        ])
        if args.stills or args.preview:
            temp.save(os.path.join("/tmp", f"restyled{n}.png"))

    print(f"{len(sprites)} monsters ready, {SLOT:.2f}s each, {DURATION:g}s total")

    if args.preview:
        t = float(args.preview)
        frame = frame_at(sprites, trails, t)
        bg = Image.new("RGBA", (W, H), (0, 0, 0, 255))
        bg.alpha_composite(frame)
        bg.convert("RGB").save("/tmp/run-frame.png")
        print("wrote /tmp/run-frame.png")

    if args.stills:
        return

    total = int(round(DURATION * FPS))

    def mp4_frames():
        for f in range(total):
            frame = frame_at(sprites, trails, f / FPS)
            bg = Image.new("RGBA", (W, H), (0, 0, 0, 255))     # the 15 s black base
            bg.alpha_composite(frame)
            yield bg.convert("RGB")

    encode(mp4_frames(), OUT_MP4)
    print("wrote", os.path.relpath(OUT_MP4, ROOT), f"{os.path.getsize(OUT_MP4)/1e6:.1f} MB")

    if args.alpha:
        def webm_frames():
            for f in range(total):
                yield frame_at(sprites, trails, f / FPS).convert("RGBA")

        encode(webm_frames(), OUT_WEBM, codec=("libvpx-vp9",), pix_fmt="rgba")
        print("wrote", os.path.relpath(OUT_WEBM, ROOT), f"{os.path.getsize(OUT_WEBM)/1e6:.1f} MB")


if __name__ == "__main__":
    sys.exit(main())
