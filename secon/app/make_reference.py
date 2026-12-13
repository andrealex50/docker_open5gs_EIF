#!/usr/bin/env python3
"""Recompute the reference detections of an existing clip with the replica's detector.

The HOG output can differ between CPUs/builds (SIMD dispatch), so the reference used to mark a
result as correct must be computed with the same image on the same hardware class as the replicas.
Usage: make_reference.py --video DIR --out reference.jsonl
"""
import argparse
import hashlib
import json
import os
import platform
from pathlib import Path

import cv2

from replica import Detector, HOG_PARAMS


def cpu_model():
    try:
        for line in open('/proc/cpuinfo'):
            if line.startswith('model name'):
                return line.split(':', 1)[1].strip()
    except OSError:
        pass
    return platform.processor()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--video', required=True)
    ap.add_argument('--out', required=True)
    a = ap.parse_args()
    det = Detector()
    frames = sorted(Path(a.video, 'frames').glob('*.jpg'))
    h_all = hashlib.sha256()
    with open(a.out, 'w') as out:
        for i, f in enumerate(frames):
            b = f.read_bytes()
            h_all.update(b)
            r = det.run(b)
            out.write(json.dumps({'idx': i, 'digest': r['digest'], 'n': r['n'], 'bytes': len(b)}) + '\n')
    meta = {'frames': len(frames), 'video_sha256': h_all.hexdigest(), 'detector': 'opencv-hog-people',
            'hog': HOG_PARAMS, 'opencv': cv2.__version__, 'cpu': cpu_model(),
            'reference_sha256': hashlib.sha256(open(a.out, 'rb').read()).hexdigest()}
    Path(a.out + '.meta.json').write_text(json.dumps(meta, indent=1))
    print(json.dumps(meta))


if __name__ == '__main__':
    main()
