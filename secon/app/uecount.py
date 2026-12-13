#!/usr/bin/env python3
"""UE-side IP byte counter for one tunnel device, across tunnel re-creations.

Netfilter in the UE sees TCP GSO super-packets (TCP always builds them; segmentation happens
at transmit), so its byte counts carry fewer headers than what the UPF sees. The tunnel device
statistics count the packets handed to the UE stack after segmentation: the same packets the
UPF counts. They restart when the tunnel is re-created, so this loop samples them every
--period and accumulates per incarnation (ifindex). Bytes of the last < period before a
tunnel disappears are not seen; the gap is reported (lost_window_s).
Writes {'ul','dl','incarnations','last_ifindex','utc_ns','unseen_s'} to --out atomically.
"""
import argparse
import json
import os
import time


def read(dev):
    base = f'/sys/class/net/{dev}'
    try:
        idx = int(open(f'{base}/ifindex').read())
        tx = int(open(f'{base}/statistics/tx_bytes').read())
        rx = int(open(f'{base}/statistics/rx_bytes').read())
        return idx, tx, rx
    except (OSError, ValueError):
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dev', default='uesimtun0')
    ap.add_argument('--period', type=float, default=0.1)
    ap.add_argument('--out', required=True)
    a = ap.parse_args()
    done = {'ul': 0, 'dl': 0}       # closed incarnations
    cur = None                      # (ifindex, tx, rx) of the live one
    inc = 0
    unseen = 0.0
    last_seen = None
    while True:
        r = read(a.dev)
        now = time.time_ns()
        if r is None:
            if cur is not None:
                done['ul'] += cur[1]
                done['dl'] += cur[2]
                unseen += (now - last_seen) / 1e9 if last_seen else 0
                cur = None
        else:
            if cur is not None and r[0] != cur[0]:
                done['ul'] += cur[1]
                done['dl'] += cur[2]
                unseen += (now - last_seen) / 1e9 if last_seen else 0
                cur = None
            if cur is None:
                inc += 1
            cur = r
            last_seen = now
        # tun device: tx = packets the stack sent into the tunnel (uplink), rx = downlink
        state = {'ul': done['ul'] + (cur[1] if cur else 0), 'dl': done['dl'] + (cur[2] if cur else 0),
                 'incarnations': inc, 'last_ifindex': cur[0] if cur else None, 'utc_ns': now,
                 'unseen_s': round(unseen, 3)}
        tmp = a.out + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(state, f)
        os.replace(tmp, a.out)
        time.sleep(a.period)


if __name__ == '__main__':
    main()
