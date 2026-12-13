#!/usr/bin/env python3
"""SECON AF receiver (orchestrator side): accepts the NEF's energy notifications and logs them.

POST /af/v1/energy  -> 204, one JSONL line per notification (receive time, body).
GET  /af/v1/energy?since=ns -> notifications received at or after `since`.
"""
import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bind', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=7095)
    ap.add_argument('--log', required=True)
    a = ap.parse_args()
    log = open(a.log, 'a', buffering=1)
    seen = []

    class H(BaseHTTPRequestHandler):
        def reply(self, code, obj=None):
            b = json.dumps(obj).encode() if obj is not None else b''
            self.send_response(code)
            self.send_header('content-type', 'application/json')
            self.send_header('content-length', str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_POST(self):
            t = time.time_ns()
            n = int(self.headers.get('content-length', 0))
            raw = self.rfile.read(n)
            try:
                body = json.loads(raw)
            except ValueError:
                return self.reply(400, {'error': 'json'})
            if self.path.rstrip('/') != '/af/v1/energy':
                return self.reply(404)
            rec = {'utc_ns': t, 'peer': self.client_address[0], 'body': body}
            with LOCK:
                seen.append(rec)
                log.write(json.dumps(rec, separators=(',', ':')) + '\n')
            self.reply(204)

        def do_GET(self):
            path, _, q = self.path.partition('?')
            if path.rstrip('/') != '/af/v1/energy':
                return self.reply(404)
            since = int(q.split('since=')[1]) if 'since=' in q else 0
            with LOCK:
                self.reply(200, [r for r in seen if r['utc_ns'] >= since])

        def log_message(self, *args):
            pass

    ThreadingHTTPServer((a.bind, a.port), H).serve_forever()


if __name__ == '__main__':
    main()
