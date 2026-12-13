#!/usr/bin/env python3
"""Deterministic test clip: numbered JPEG frames plus the reference detector
output for each frame (used to mark a result as correct).

Either converts a local video file (--src) or synthesises one (--synthetic).
Writes OUT/frames/000000.jpg..., OUT/reference.jsonl and OUT/manifest.json.
"""
import argparse
import hashlib
import json
from pathlib import Path

import cv2
import numpy as np

from replica import Detector, HOG_PARAMS


def synthetic(n, w, h, seed):
    rng = np.random.default_rng(seed)
    bg = rng.integers(60, 200, size=(h, w, 3), dtype=np.uint8)
    bg = cv2.GaussianBlur(bg, (0, 0), 6)
    objs = [dict(x=rng.uniform(0, w), y=rng.uniform(h * .3, h * .7), vx=rng.uniform(-6, 6),
                 hgt=rng.uniform(90, 200), col=tuple(int(c) for c in rng.integers(0, 255, 3)))
            for _ in range(6)]
    for i in range(n):
        img = bg.copy()
        for o in objs:
            x = int((o['x'] + o['vx'] * i) % w)
            y, hh = int(o['y']), int(o['hgt'])
            ww = hh // 3
            cv2.ellipse(img, (x, y - hh // 2 + ww // 3), (ww // 3, ww // 3), 0, 0, 360, o['col'], -1)
            cv2.rectangle(img, (x - ww // 2, y - hh // 2 + ww // 2), (x + ww // 2, y + hh // 6), o['col'], -1)
            cv2.rectangle(img, (x - ww // 2, y + hh // 6), (x - ww // 8, y + hh // 2), o['col'], -1)
            cv2.rectangle(img, (x + ww // 8, y + hh // 6), (x + ww // 2, y + hh // 2), o['col'], -1)
        noise = rng.integers(-8, 8, size=img.shape, dtype=np.int16)
        yield np.clip(img.astype(np.int16) + noise, 0, 255).astype(np.uint8)


def from_file(src, n, w, h):
    cap = cv2.VideoCapture(str(src))
    i = 0
    while i < n:
        ok, img = cap.read()
        if not ok:
            break
        yield cv2.resize(img, (w, h), interpolation=cv2.INTER_AREA)
        i += 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', required=True)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--src')
    g.add_argument('--synthetic', action='store_true')
    ap.add_argument('--frames', type=int, default=300)
    ap.add_argument('--width', type=int, default=640)
    ap.add_argument('--height', type=int, default=360)
    ap.add_argument('--quality', type=int, default=80)
    ap.add_argument('--seed', type=int, default=20261213)
    a = ap.parse_args()
    out = Path(a.out)
    (out / 'frames').mkdir(parents=True, exist_ok=True)
    gen = synthetic(a.frames, a.width, a.height, a.seed) if a.synthetic else \
        from_file(a.src, a.frames, a.width, a.height)
    det = Detector()
    h_all = hashlib.sha256()
    with open(out / 'reference.jsonl', 'w') as ref:
        n = 0
        for i, img in enumerate(gen):
            ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, a.quality])
            data = buf.tobytes()
            (out / 'frames' / f'{i:06d}.jpg').write_bytes(data)
            h_all.update(data)
            r = det.run(data)
            ref.write(json.dumps({'idx': i, 'digest': r['digest'], 'n': r['n'],
                                  'bytes': len(data)}) + '\n')
            n += 1
    man = dict(frames=n, width=a.width, height=a.height, quality=a.quality,
               source='synthetic' if a.synthetic else Path(a.src).name, seed=a.seed,
               video_sha256=h_all.hexdigest(), detector='opencv-hog-people',
               hog=HOG_PARAMS, opencv=cv2.__version__)
    (out / 'manifest.json').write_text(json.dumps(man, indent=2))
    print(json.dumps(man))


if __name__ == '__main__':
    main()
