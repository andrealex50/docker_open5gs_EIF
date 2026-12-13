#!/usr/bin/env python3
"""SECON feeder (central node): feeds the Energy Collector and keeps the reconciliation record.

Every window W (default 10 s, aligned to the wall clock):
  - UPF side: per camera cumulative N6 bytes at each site (edge agent, mangle counters on the
    UPF tunnel interface, IP layer), delta per (camera, site) -> POST /samples/traffic with
    site and [window_start, window_end).
  - UE side: per camera bytes on uesimtun0 counted inside the UE namespace by iptables rules that
    survive tunnel re-creation (same IP layer). Kept only in the local record, for reconciliation.
  - Session map: SMF preference/session state; on a change of IP or UPF -> POST /ue-mappings.
  - Energy: once the PDU stream has a sample past the window end, integrate active power per
    outlet over the window (trapezoid, linear interpolation at the bounds, retained messages
    ignored) and POST /energy-sources/samples with the outlet and site. A window whose samples
    leave a gap above --max-gap is not posted (the collector will see the missing coverage).

Records (JSONL, in --out): trafego.jsonl, energia_janelas.jsonl, mapeamentos.jsonl, feeder.jsonl
"""
import argparse
import json
import os
import re
import subprocess
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def iso(ns):
    return datetime.fromtimestamp(ns / 1e9, timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def http(method, url, body=None, timeout=5):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method, headers={'content-type': 'application/json'})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as f:
            return f.status, json.loads(f.read() or b'null')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors='replace')
    except OSError as e:
        return 0, str(e)


def h2(url, timeout=3):
    out = subprocess.run(['curl', '-s', '--http2-prior-knowledge', '-m', str(timeout), url],
                         capture_output=True, text=True).stdout
    try:
        return json.loads(out)
    except ValueError:
        return None


class UeCounters:
    """iptables counters inside each camera's network namespace (via a probe sidecar)."""

    def __init__(self, cams, image):
        self.cams = cams
        self.image = image

    def probe(self, cam):
        return f'secon-ueprobe-{cam}'

    def ensure(self):
        for cam, c in self.cams.items():
            name = self.probe(cam)
            r = subprocess.run(['docker', 'inspect', '-f', '{{.State.Running}}', name], capture_output=True, text=True)
            if r.stdout.strip() != 'true':
                subprocess.run(['docker', 'rm', '-f', name], capture_output=True)
                subprocess.run(['docker', 'run', '-d', '--name', name, '--network', f"container:{c['container']}",
                                '--cap-add', 'NET_ADMIN', '--entrypoint', 'sleep', self.image, 'infinity'],
                               check=True, capture_output=True)
            for chain, flag, d in (('OUTPUT', '-o', 'ul'), ('INPUT', '-i', 'dl')):
                spec = [chain, flag, 'uesimtun0', '-m', 'comment', '--comment', f'secon:ue:{d}', '-j', 'RETURN']
                ipt = ['docker', 'exec', name, 'iptables', '-t', 'mangle']
                if subprocess.run(ipt + ['-C'] + spec, capture_output=True).returncode != 0:
                    subprocess.run(ipt + ['-A'] + spec, check=True, capture_output=True)

    def read(self, cam):
        out = subprocess.run(['docker', 'exec', self.probe(cam), 'sh', '-c',
                              'iptables -t mangle -L OUTPUT -v -x -n; iptables -t mangle -L INPUT -v -x -n'],
                             capture_output=True, text=True).stdout
        res = {'ul': 0, 'dl': 0}
        for l in out.splitlines():
            m = re.search(r'secon:ue:(ul|dl)', l)
            if m:
                res[m.group(1)] += int(l.split()[1])
        return res


class Power:
    """Active power samples per outlet from the MQTT JSONL log (reception time)."""

    def __init__(self, path, outlets):
        self.path = path
        self.outlets = {str(o) for o in outlets}
        self.pos = 0
        self.samples = {o: [] for o in self.outlets}

    def poll(self):
        with open(self.path) as f:
            f.seek(self.pos)
            while True:
                line = f.readline()
                if not line or not line.endswith('\n'):
                    break
                self.pos = f.tell()
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                if j.get('retain'):
                    continue
                o = j['topic'].split('/')[-2]
                if o not in self.outlets:
                    continue
                t = datetime.strptime(j['tst'], '%Y-%m-%dT%H:%M:%S.%f%z').timestamp()
                self.samples[o].append((int(t * 1e9), float(j['payload']['activePower'])))

    def energy(self, o, w0, w1, max_gap_s):
        """J over [w0, w1) ns, or None (not yet available / gap) with the reason."""
        s = self.samples[o]
        if not s or s[-1][0] < w1:
            return None, 'aguarda'
        before = [x for x in s if x[0] <= w0]
        inside = [x for x in s if w0 < x[0] < w1]
        after = [x for x in s if x[0] >= w1]
        if not before:
            return None, 'sem_amostra_antes'
        pts = [before[-1]] + inside + [after[0]]
        gaps = [(b[0] - a[0]) / 1e9 for a, b in zip(pts, pts[1:])]
        if max(gaps) > max_gap_s:
            return {'gap_max_s': max(gaps)}, 'lacuna'

        def at(t):
            for a, b in zip(pts, pts[1:]):
                if a[0] <= t <= b[0]:
                    return a[1] + (b[1] - a[1]) * (t - a[0]) / (b[0] - a[0]) if b[0] > a[0] else a[1]
            return pts[-1][1]
        xs = [(w0, at(w0))] + inside + [(w1, at(w1))]
        j = sum((b[0] - a[0]) / 1e9 * (a[1] + b[1]) / 2 for a, b in zip(xs, xs[1:]))
        return {'J': j, 'n': len(inside), 'gap_max_s': max(gaps), 'P_media_W': j / ((w1 - w0) / 1e9)}, 'ok'

    def trim(self, before_ns):
        for o in self.samples:
            keep = [x for x in self.samples[o] if x[0] >= before_ns]
            if len(keep) < len(self.samples[o]):
                last = [x for x in self.samples[o] if x[0] < before_ns][-1:]
                self.samples[o] = last + keep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--config', required=True, help='same JSON as orch.py')
    ap.add_argument('--collector', default='http://127.0.0.1:8088')
    ap.add_argument('--out', required=True)
    ap.add_argument('--window', type=float, default=10.0)
    ap.add_argument('--max-gap', type=float, default=10.0, help='s between PDU samples')
    ap.add_argument('--image', default='secon_app:dev')
    a = ap.parse_args()
    cfg = json.load(open(a.config))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    files = {k: open(out / f'{k}.jsonl', 'a', buffering=1) for k in ('trafego', 'energia_janelas',
                                                                      'mapeamentos', 'feeder')}

    def rec(k, **kw):
        files[k].write(json.dumps({'utc_ns': time.time_ns(), **kw}, separators=(',', ':')) + '\n')

    cams = cfg['cams']
    sites = cfg['sites']
    upf_site = {v['upf']: k for k, v in sites.items()}
    outlet_site = {str(v): k for k, v in cfg['outlets'].items()}
    ue = UeCounters(cams, a.image)
    ue.ensure()
    power = Power(cfg['mqtt_log'], outlet_site)
    W = int(a.window * 1e9)
    prev_upf = {}      # (cam, site) -> cumulative {'ul','dl'}
    prev_ue = {}       # cam -> cumulative
    prev_t = None
    last_map = {}      # cam -> (ip, upf)
    pending_energy = []  # window starts to integrate
    rec('feeder', ev='inicio', janela_s=a.window, max_gap_s=a.max_gap, collector=a.collector)
    while True:
        nxt = (time.time_ns() // W + 1) * W
        # session map: poll every second until the boundary
        while time.time_ns() < nxt:
            prefs = h2(cfg['smf_api']) or []
            now = time.time_ns()
            for p in prefs:
                cam = next((c for c, v in cams.items() if v['supi'] == p['supi']), None)
                s = p.get('session') or {}
                if cam is None or not s.get('operational'):
                    continue
                key = (s['ueIpv4'], s['upf'])
                if last_map.get(cam) != key:
                    last_map[cam] = key
                    body = {'supi': cams[cam]['supi'], 'ue_ip': s['ueIpv4'], 'timestamp': iso(now),
                            'upf': s['upf'], 'site': upf_site.get(s['upf']), 'pduSessionId': str(s.get('psi')),
                            'source': 'upf'}
                    code, r = http('POST', a.collector + '/ue-mappings', body)
                    rec('mapeamentos', cam=cam, **body, http=code)
            time.sleep(min(1.0, max(0.0, (nxt - time.time_ns()) / 1e9)))
        t = time.time_ns()
        # UPF side
        cur_upf = {}
        for site in sites:
            code, r = http('GET', sites[site]['agent'] + '/n6/cumulative')
            for cam, c in ((r or {}).get('cams', {}) if code == 200 else {}).items():
                cur_upf[(cam, site)] = c
        cur_ue = {cam: ue.read(cam) for cam in cams}
        if prev_t is not None:
            for (cam, site), c in cur_upf.items():
                p = prev_upf.get((cam, site), {'ul': 0, 'dl': 0, 'epoch': c.get('epoch')})
                reset = p.get('epoch') != c.get('epoch') or c['ul'] < p['ul'] or c['dl'] < p['dl']
                d_ul = c['ul'] - (0 if reset else p['ul'])
                d_dl = c['dl'] - (0 if reset else p['dl'])
                if d_ul == 0 and d_dl == 0:
                    continue
                ip = (last_map.get(cam) or (None,))[0]
                body = {'supi': cams[cam]['supi'], 'site': site, 'window_start': iso(prev_t), 'window_end': iso(t),
                        'timestamp': iso(t), 'tx_bytes': d_ul, 'rx_bytes': d_dl, 'dnn': 'internet', 'snssai': '1',
                        'counter_reset': reset, 'source': 'upf'}
                code, r = http('POST', a.collector + '/samples/traffic', body)
                rec('trafego', lado='upf', cam=cam, site=site, ue_ip=ip, w0=prev_t, w1=t, ul=d_ul, dl=d_dl,
                    reset=reset, http=code)
            for cam, c in cur_ue.items():
                p = prev_ue.get(cam, {'ul': 0, 'dl': 0})
                reset = c['ul'] < p['ul'] or c['dl'] < p['dl']
                rec('trafego', lado='ue', cam=cam, w0=prev_t, w1=t, ul=c['ul'] - (0 if reset else p['ul']),
                    dl=c['dl'] - (0 if reset else p['dl']), reset=reset)
            pending_energy.append(nxt - W)
        prev_upf, prev_ue, prev_t = cur_upf, cur_ue, t
        # energy of finished windows
        power.poll()
        still = []
        for w0 in pending_energy:
            w1 = w0 + W
            done = True
            for o, site in outlet_site.items():
                res, why = power.energy(o, w0, w1, a.max_gap)
                if why == 'aguarda':
                    done = False
                    break
            if not done:
                still.append(w0)
                continue
            for o, site in outlet_site.items():
                res, why = power.energy(o, w0, w1, a.max_gap)
                if why == 'ok':
                    body = {'source': 'external_wattmeter', 'metric': 'measured_energy', 'unit': 'joules',
                            'window_start': iso(w0), 'window_end': iso(w1), 'value': round(res['J'], 6),
                            'metadata': {'outlet': o, 'site': site, 'method': 'trapezio_potencia_rececao',
                                         'pdu_samples': res['n'], 'gap_max_s': round(res['gap_max_s'], 3),
                                         'meanPowerW': round(res['P_media_W'], 3)}}
                    code, r = http('POST', a.collector + '/energy-sources/samples', body)
                    rec('energia_janelas', outlet=o, site=site, w0=w0, w1=w1, J=res['J'], n=res['n'],
                        gap_max_s=res['gap_max_s'], http=code)
                else:
                    rec('energia_janelas', outlet=o, site=site, w0=w0, w1=w1, J=None, motivo=why,
                        detalhe=res)
        pending_energy = still
        power.trim(time.time_ns() - 600 * 10**9)


if __name__ == '__main__':
    main()
