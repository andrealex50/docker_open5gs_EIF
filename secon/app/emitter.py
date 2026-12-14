#!/usr/bin/env python3
"""Camera emitter, run inside the UE's network namespace.

Sends one JPEG per planned slot (fps) to the service address, bound to the
UE tunnel interface (SO_BINDTODEVICE), so it never falls back to the normal
interface when the PDU session is down. The planned sequence goes on during
interruptions: a slot without a connection is logged as not sent. After the
tunnel is re-created (new PDU session, possibly a new IP) it reconnects.

Output: frames CSV, one row per planned emission:
  cam,seq,idx,previsto_ns,enviado_ns,resultado_ns,instancia,digest,ue_ip,nota
plus a JSONL event log (connect/disconnect/tunnel up/down).
"""
import argparse
import csv
import json
import os
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path

import proto


def tun_ip(dev):
    try:
        out = subprocess.run(['ip', '-4', '-o', 'addr', 'show', 'dev', dev],
                             capture_output=True, text=True, timeout=2).stdout
        return out.split()[3].split('/')[0] if out else None
    except Exception:
        return None


class Emitter:
    def __init__(self, a):
        self.a = a
        self.frames = sorted(Path(a.video).glob('*.jpg'))
        assert self.frames, 'no frames'
        self.data = [p.read_bytes() for p in self.frames]
        self.sock = None
        self.ue_ip = None
        self.lock = threading.Lock()
        self.pending = {}  # seq -> row dict
        self.offload_ip = None  # tunnel IP whose offload was switched off
        self.out = open(a.out, 'a', newline='', buffering=1)
        self.csv = csv.writer(self.out)
        if self.out.tell() == 0:
            self.csv.writerow(['cam', 'seq', 'idx', 'previsto_ns', 'enviado_ns', 'resultado_ns',
                               'instancia', 'digest', 'ue_ip', 'nota'])
        self.ev = open(a.events, 'a', buffering=1)

    def event(self, **kw):
        kw.setdefault('utc_ns', time.time_ns())
        kw['cam'] = self.a.cam
        self.ev.write(json.dumps(kw, separators=(',', ':')) + '\n')

    def connect(self):
        ip = tun_ip(self.a.dev)
        if not ip:
            return False
        subprocess.run(['ip', 'route', 'replace', f'{self.a.service}/32', 'dev', self.a.dev],
                       capture_output=True, timeout=2)
        if ip != self.offload_ip:
            # No segmentation offload on the tunnel: netfilter counters then see the packets as
            # sent (same IP layer as the UPF side), not GSO super-packets.
            r = subprocess.run(['ethtool', '-K', self.a.dev, 'gso', 'off', 'tso', 'off'],
                               capture_output=True, text=True, timeout=2)
            self.offload_ip = ip
            self.event(ev='offload_off', ue_ip=ip, rc=r.returncode, err=r.stderr.strip()[:200])
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, self.a.dev.encode())
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            s.settimeout(self.a.connect_timeout)
            s.connect((self.a.service, self.a.port))
            s.settimeout(None)
            # A send must not block forever when the tunnel under the socket disappears
            # (session released): SO_SNDTIMEO bounds sendall, TCP_USER_TIMEOUT drops a
            # connection whose data stays unacknowledged. The reader keeps blocking reads.
            ms = int(self.a.send_timeout * 1000)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack('ll', ms // 1000, (ms % 1000) * 1000))
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, ms * 2)
        except OSError as e:
            s.close()
            self.event(ev='connect_fail', ue_ip=ip, err=str(e))
            return False
        with self.lock:
            self.sock, self.ue_ip = s, ip
        self.event(ev='connect', ue_ip=ip)
        threading.Thread(target=self.reader, args=(s, ip), daemon=True).start()
        return True

    def drop(self, why):
        # shutdown only: the reader thread owns the socket and closes it when its recv returns.
        # Closing here while the reader sat between two recv calls freed the descriptor number; the
        # next connect reused it and the old reader then read (stole) bytes of the new connection,
        # leaving the new reader out of frame, blocked on a bogus length (pilot, 14/12).
        with self.lock:
            s, self.sock = self.sock, None
        if s:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.event(ev='disconnect', reason=why, ue_ip=self.ue_ip)

    def reader(self, s, ip=None):
        try:
            while True:
                hdr = proto.recv_exact(s, proto.RESULT_HDR.size)
                magic, cam, seq, recv_ns, done_ns, n = proto.RESULT_HDR.unpack(hdr)
                if magic != proto.MAGIC_RESULT or n > proto.MAX_FRAME:
                    raise ValueError(f'bad result header (magic {magic!r}, length {n})')
                body = json.loads(proto.recv_exact(s, n))
                now = time.time_ns()
                with self.lock:
                    row = self.pending.pop(seq, None)
                if row is None:  # duplicate or late after flush: keep in the event log
                    self.event(ev='late_or_dup', seq=seq, resultado_ns=now, instancia=body.get('instance'))
                    continue
                row.update(resultado_ns=now, instancia=body.get('instance'), digest=body.get('digest'))
                self.flush_row(row)
        except (ConnectionError, OSError, ValueError) as e:
            current = self.sock is s
            self.event(ev='reader_end', erro=str(e)[:200], ligacao_atual=current, ue_ip_ligacao=ip)
            if current:
                self.drop(f'reader: {e}')
        except Exception as e:  # noqa: BLE001  (anything else would kill the reader silently)
            self.event(ev='reader_crash', erro=repr(e)[:300], ue_ip_ligacao=ip)
            if self.sock is s:
                self.drop(f'reader crash: {e!r}')
        finally:
            try:
                s.close()
            except OSError:
                pass

    def flush_row(self, r):
        self.csv.writerow([self.a.cam, r['seq'], r['idx'], r['previsto_ns'], r.get('enviado_ns', ''),
                           r.get('resultado_ns', ''), r.get('instancia', ''), r.get('digest', ''),
                           r.get('ue_ip', ''), r.get('nota', '')])

    def expire(self, now):
        """Rows still waiting after the grace time are written without result."""
        limit = now - int(self.a.grace * 1e9)
        with self.lock:
            old = [k for k, r in self.pending.items() if r['previsto_ns'] < limit]
            rows = [self.pending.pop(k) for k in old]
        for r in rows:
            r.setdefault('nota', 'sem_resultado')
            self.flush_row(r)

    def run(self):
        period = 1.0 / self.a.fps
        n = len(self.data)
        start_idx = self.a.seed % n
        t0_wall = self.a.t0_ns or (time.time_ns() // 1_000_000_000 + 1) * 1_000_000_000
        self.event(ev='start', t0_ns=t0_wall, fps=self.a.fps, start_idx=start_idx,
                   n_frames=n, service=f'{self.a.service}:{self.a.port}', dev=self.a.dev)
        seq = 0
        next_try = 0.0
        while self.a.duration <= 0 or seq < self.a.duration * self.a.fps:
            planned = t0_wall + int(seq * period * 1e9)
            delay = (planned - time.time_ns()) / 1e9
            if delay > 0:
                time.sleep(delay)
            idx = (start_idx + seq) % n
            row = {'seq': seq, 'idx': idx, 'previsto_ns': planned}
            if self.sock is None and time.monotonic() >= next_try:
                if not self.connect():
                    next_try = time.monotonic() + self.a.retry
            s = self.sock
            if s is None:
                row['nota'] = 'sem_ligacao'
                self.flush_row(row)
            else:
                jpeg = self.data[idx]
                sent = time.time_ns()
                row.update(enviado_ns=sent, ue_ip=self.ue_ip)
                with self.lock:
                    self.pending[seq] = row
                try:
                    s.sendall(proto.FRAME_HDR.pack(proto.MAGIC_FRAME, proto.cam_bytes(self.a.cam),
                                                   seq, idx, planned, sent, len(jpeg)) + jpeg)
                except OSError as e:
                    self.drop(f'send: {e}')
                    with self.lock:
                        self.pending.pop(seq, None)
                    row['nota'] = 'falha_envio'
                    self.flush_row(row)
            # tunnel re-created with a new IP: reconnect
            if self.sock is not None and seq % self.a.fps == 0:
                ip = tun_ip(self.a.dev)
                if ip != self.ue_ip:
                    self.event(ev='tunnel_change', old=self.ue_ip, new=ip)
                    self.drop('tunnel_change')
            self.expire(time.time_ns())
            seq += 1
        time.sleep(self.a.grace)
        self.expire(time.time_ns() + 10**12)
        self.event(ev='end', seq=seq)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--cam', required=True)
    ap.add_argument('--video', required=True, help='folder of numbered JPEG frames')
    ap.add_argument('--service', required=True, help='service address (N6 rule target)')
    ap.add_argument('--port', type=int, default=5000)
    ap.add_argument('--dev', default='uesimtun0')
    ap.add_argument('--fps', type=int, default=5)
    ap.add_argument('--seed', type=int, default=0, help='start offset in the video')
    ap.add_argument('--t0-ns', type=int, default=0)
    ap.add_argument('--duration', type=float, default=0, help='seconds, 0 = forever')
    ap.add_argument('--grace', type=float, default=2.0, help='s to wait for a result')
    ap.add_argument('--retry', type=float, default=1.0)
    ap.add_argument('--send-timeout', type=float, default=1.0, help='s; a blocked send drops the connection')
    ap.add_argument('--connect-timeout', type=float, default=3.0,
                    help='s; above the 1 s initial SYN retransmission so one retransmit is tried')
    ap.add_argument('--out', required=True)
    ap.add_argument('--events', required=True)
    Emitter(ap.parse_args()).run()


if __name__ == '__main__':
    main()
