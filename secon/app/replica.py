#!/usr/bin/env python3
"""Detector replica: receives JPEG frames over TCP, runs a fixed light CPU
detector (OpenCV HOG people detector) and returns one result per frame.

Each replica has an instance id (e.g. A1). It logs every processed frame to a
JSONL file, independent of what the emitter sees: this is the reference for
"which instance processed each frame".

Fault injection for E4 (only in this test application):
  POST /inject {"mode": "drop_cam", "cam": "cam2", "seconds": 45}
  -> accepts frames of that camera but does not process or answer them.

Control/readiness on HTTP: GET /health -> {"instance","ready","processed",...}
"""
import argparse
import hashlib
import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cv2
import numpy as np

import proto

HOG_PARAMS = dict(winStride=(8, 8), padding=(8, 8), scale=1.05)


class Detector:
    def __init__(self):
        self.hog = cv2.HOGDescriptor()
        self.hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())

    def run(self, jpeg: bytes):
        img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return None
        rects, weights = self.hog.detectMultiScale(img, **HOG_PARAMS)
        boxes = [[int(v) for v in r] for r in rects]
        digest = hashlib.sha256(json.dumps(boxes).encode()).hexdigest()[:16]
        return {'n': len(boxes), 'boxes': boxes, 'digest': digest,
                'shape': list(img.shape)}


class Replica:
    def __init__(self, instance, log_path):
        self.instance = instance
        self.log = open(log_path, 'a', buffering=1)
        self.lock = threading.Lock()
        self.processed = 0
        self.connections = 0
        self.started = time.time_ns()
        self.inject = {}  # cam -> until_ns
        self.cams = {}    # cam -> {'first_ns','last_ns','last_seq','count','consecutive_ok'}
        self.det = threading.local()
        self.ready = False
        # warm-up so that 'ready' means the model is loaded
        d = Detector()
        d.run(cv2.imencode('.jpg', np.zeros((360, 640, 3), np.uint8))[1].tobytes())
        self.ready = True

    def detector(self):
        if not hasattr(self.det, 'd'):
            self.det.d = Detector()
        return self.det.d

    def write(self, rec):
        with self.lock:
            self.log.write(json.dumps(rec, separators=(',', ':')) + '\n')

    def handle(self, conn, peer):
        with self.lock:
            self.connections += 1
        self.write({'ev': 'connect', 'instance': self.instance, 'peer': peer[0],
                    'utc_ns': time.time_ns()})
        try:
            while True:
                hdr = proto.recv_exact(conn, proto.FRAME_HDR.size)
                magic, cam, seq, idx, planned, sent, n = proto.FRAME_HDR.unpack(hdr)
                if magic != proto.MAGIC_FRAME or n > proto.MAX_FRAME:
                    raise ConnectionError('bad frame header')
                jpeg = proto.recv_exact(conn, n)
                recv_ns = time.time_ns()
                cam = proto.cam_str(cam)
                until = self.inject.get(cam)
                if until and recv_ns < until:
                    self.write({'ev': 'dropped_injected', 'instance': self.instance,
                                'cam': cam, 'seq': seq, 'peer': peer[0], 'recv_ns': recv_ns})
                    continue
                res = self.detector().run(jpeg)
                done_ns = time.time_ns()
                payload = {'instance': self.instance, 'idx': idx,
                           'ok': res is not None,
                           'digest': res['digest'] if res else None,
                           'n': res['n'] if res else None}
                body = json.dumps(payload, separators=(',', ':')).encode()
                conn.sendall(proto.RESULT_HDR.pack(proto.MAGIC_RESULT, proto.cam_bytes(cam),
                                                   seq, recv_ns, done_ns, len(body)) + body)
                with self.lock:
                    self.processed += 1
                    c = self.cams.setdefault(cam, {'first_ns': done_ns, 'count': 0, 'consecutive_ok': 0,
                                                   'last_seq': None})
                    c['consecutive_ok'] = c['consecutive_ok'] + 1 if (
                        res is not None and c['last_seq'] is not None and seq == c['last_seq'] + 1) else (
                        1 if res is not None else 0)
                    c.update(last_ns=done_ns, last_seq=seq, count=c['count'] + 1)
                self.write({'ev': 'frame', 'instance': self.instance, 'cam': cam,
                            'seq': seq, 'idx': idx, 'peer': peer[0], 'planned_ns': planned,
                            'sent_ns': sent, 'recv_ns': recv_ns, 'done_ns': done_ns,
                            'digest': payload['digest'], 'n': payload['n']})
        except (ConnectionError, OSError) as e:
            self.write({'ev': 'disconnect', 'instance': self.instance, 'peer': peer[0],
                        'utc_ns': time.time_ns(), 'reason': str(e)})
        finally:
            conn.close()
            with self.lock:
                self.connections -= 1


def http_server(rep: Replica, addr, port):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, obj):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header('content-type', 'application/json')
            self.send_header('content-length', str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            if self.path == '/cams':
                with rep.lock:
                    self.send(200, {'instance': rep.instance, 'utc_ns': time.time_ns(),
                                    'cams': {k: dict(v) for k, v in rep.cams.items()}})
            elif self.path == '/health':
                self.send(200, {'instance': rep.instance, 'ready': rep.ready,
                                'processed': rep.processed, 'connections': rep.connections,
                                'started_ns': rep.started, 'pid': os.getpid(),
                                'inject': rep.inject})
            else:
                self.send(404, {})

        def do_POST(self):
            if self.path != '/inject':
                return self.send(404, {})
            n = int(self.headers.get('content-length', 0))
            req = json.loads(self.rfile.read(n) or b'{}')
            if req.get('mode') == 'drop_cam':
                rep.inject[req['cam']] = time.time_ns() + int(req.get('seconds', 45) * 1e9)
            elif req.get('mode') == 'clear':
                rep.inject.clear()
            rep.write({'ev': 'inject', 'instance': rep.instance, 'req': req,
                       'utc_ns': time.time_ns()})
            self.send(200, {'inject': rep.inject})

    ThreadingHTTPServer((addr, port), H).serve_forever()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--instance', required=True)
    ap.add_argument('--bind', default='0.0.0.0')
    ap.add_argument('--port', type=int, required=True, help='frame port (TCP)')
    ap.add_argument('--http-port', type=int, required=True, help='health/inject port')
    ap.add_argument('--log', required=True)
    ap.add_argument('--threads', type=int, default=int(os.environ.get('OMP_NUM_THREADS', '1')))
    a = ap.parse_args()
    cv2.setNumThreads(a.threads)
    rep = Replica(a.instance, a.log)
    threading.Thread(target=http_server, args=(rep, a.bind, a.http_port), daemon=True).start()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((a.bind, a.port))
    srv.listen(16)
    rep.write({'ev': 'ready', 'instance': a.instance, 'port': a.port, 'utc_ns': time.time_ns(),
               'opencv': cv2.__version__, 'hog': HOG_PARAMS})
    while True:
        conn, peer = srv.accept()
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        threading.Thread(target=rep.handle, args=(conn, peer), daemon=True).start()


if __name__ == '__main__':
    main()
