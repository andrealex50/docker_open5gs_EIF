#!/usr/bin/env python3
"""Clock offsets of the edges relative to the central node, from the agents' /host timestamps
(min-RTT sample of N requests; offset = remote - midpoint, bound = RTT/2). Read-only.

Usage: relogios.py ORCH_JSON [N]  -> JSON on stdout
"""
import json
import sys
import time
import urllib.request


def medir(cfg, n=20):
    out = {'utc_ns': time.time_ns(), 'sites': {}}
    for site, s in cfg['sites'].items():
        best = None
        for _ in range(n):
            t1 = time.time_ns()
            with urllib.request.urlopen(s['agent'] + '/host', timeout=2) as r:
                h = json.load(r)
            t2 = time.time_ns()
            rtt = t2 - t1
            off = h['utc_ns'] - (t1 + t2) // 2
            if best is None or rtt < best[0]:
                best = (rtt, off)
            time.sleep(0.05)
        out['sites'][site] = {'desvio_ms': round(best[1] / 1e6, 3), 'limite_ms': round(best[0] / 2e6, 3)}
    out['max_erro_ms'] = round(max(abs(v['desvio_ms']) + v['limite_ms'] for v in out['sites'].values()), 3)
    return out


def main():
    cfg = json.load(open(sys.argv[1]))
    print(json.dumps(medir(cfg, int(sys.argv[2]) if len(sys.argv) > 2 else 20)))


if __name__ == '__main__':
    main()
