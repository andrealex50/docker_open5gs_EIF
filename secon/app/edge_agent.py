#!/usr/bin/env python3
"""Edge agent (one per edge, network namespace of the UPF host).

N6 rules per camera: traffic from a UE IP (inside the UE pool, arriving on the
UPF tunnel interface) to the service address is DNATed to the chosen local
replica. Byte counters per camera and direction come from iptables rules in
our own chains. Replica processes are started and stopped here.

All iptables changes live in chains created by this agent (SECON_N6 in nat,
SECON_CNT in mangle) and are removed by DELETE /all.

HTTP (JSON):
  GET    /health
  PUT    /n6/cams/{cam}   {"ue_ip","replica","vip","vip_port"}   install/replace
  DELETE /n6/cams/{cam}                                          remove
  GET    /n6/cams                                                rules + counters
  GET    /n6/history                                             cam/IP/replica intervals
  PUT    /replicas/{id}   {"port","http_port"}                   start (idempotent)
  DELETE /replicas/{id}                                          stop
  GET    /replicas
  DELETE /all                                                    remove everything we created
"""
import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()


def ipt(*args, check=True):
    r = subprocess.run(['iptables', '-w', '5', *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f'iptables {" ".join(args)}: {r.stderr.strip()}')
    return r


class Agent:
    def __init__(self, a):
        self.a = a
        self.site = a.site
        self.pool = ipaddress.ip_network(a.ue_pool)
        self.cams = {}       # cam -> dict(ue_ip, replica, vip, vip_port, since_ns)
        self.history = []    # closed intervals
        self.totals = {}     # cam -> {'ul': bytes, 'dl': bytes} accumulated over replaced rules
        self.epoch = time.time_ns()  # counters restart from zero with each agent start
        self.replicas = {}   # id -> dict(port, http_port, proc, started_ns)
        self.log = open(a.log, 'a', buffering=1)
        self.setup_chains()
        self.offload_off()

    def event(self, **kw):
        kw.setdefault('utc_ns', time.time_ns())
        kw['site'] = self.site
        self.log.write(json.dumps(kw, separators=(',', ':')) + '\n')

    # ---- iptables ----
    def offload_off(self):
        # same counting layer as the UE side: no GSO/TSO super-packets on the UPF tunnel device
        r = subprocess.run(['ethtool', '-K', self.a.tun, 'gso', 'off', 'tso', 'off'], capture_output=True, text=True)
        self.event(ev='offload_off', dev=self.a.tun, rc=r.returncode, err=r.stderr.strip()[:200])

    def setup_chains(self):
        for table, chain, hooks in (('nat', 'SECON_N6', ['PREROUTING']),
                                    ('mangle', 'SECON_CNT', ['PREROUTING', 'POSTROUTING'])):
            ipt('-t', table, '-N', chain, check=False)
            for h in hooks:
                if ipt('-t', table, '-C', h, '-j', chain, check=False).returncode != 0:
                    ipt('-t', table, '-I', h, '1', '-j', chain)
        # replies must not be blocked by a DROP policy in FORWARD (they are local, INPUT/OUTPUT)

    def rules_for(self, table, chain, cam):
        out = ipt('-t', table, '-S', chain).stdout.splitlines()
        tag = f'secon:{cam}:'
        return [l for l in out if f'"{tag}' in l or f' {tag}' in l]

    def delete_rules(self, table, chain, cam):
        n = 0
        for line in self.rules_for(table, chain, cam):
            ipt('-t', table, '-D', chain, *_unquote(line)[2:])  # drop "-A CHAIN"
            n += 1
        return n

    def counters(self):
        """bytes per cam and direction from SECON_CNT (current rules only)."""
        out = ipt('-t', 'mangle', '-L', 'SECON_CNT', '-v', '-x', '-n').stdout.splitlines()
        res = {}
        for l in out:
            m = re.search(r'secon:([^:]+):(ul|dl)', l)
            if m:
                parts = l.split()
                res.setdefault(m.group(1), {})[m.group(2)] = {'pkts': int(parts[0]), 'bytes': int(parts[1])}
        return res

    def install(self, cam, ue_ip, replica, vip, vip_port):
        ip = ipaddress.ip_address(ue_ip)
        if ip not in self.pool:
            raise ValueError(f'{ue_ip} outside UE pool {self.pool}')
        if replica not in self.replicas:
            raise LookupError(f'replica {replica} not running on {self.site}')
        port = self.replicas[replica]['port']
        now = time.time_ns()
        with LOCK:
            old = self.cams.get(cam)
            same = old and (old['ue_ip'], old['replica'], old['vip'], old['vip_port']) == \
                (ue_ip, replica, vip, vip_port)
            if same:
                return {'cam': cam, 'changed': False, 'rule': old}
            removed = self._remove(cam, now, reason='replaced')
            dev = self.a.tun
            ipt('-t', 'nat', '-A', 'SECON_N6', '-i', dev, '-s', f'{ue_ip}/32', '-d', f'{vip}/32',
                '-p', 'tcp', '--dport', str(vip_port), '-m', 'comment', '--comment', f'secon:{cam}:n6',
                '-j', 'DNAT', '--to-destination', f'{self.a.local_ip}:{port}')
            ipt('-t', 'mangle', '-A', 'SECON_CNT', '-i', dev, '-s', f'{ue_ip}/32',
                '-m', 'comment', '--comment', f'secon:{cam}:ul', '-j', 'RETURN')
            ipt('-t', 'mangle', '-A', 'SECON_CNT', '-o', dev, '-d', f'{ue_ip}/32',
                '-m', 'comment', '--comment', f'secon:{cam}:dl', '-j', 'RETURN')
            rule = dict(ue_ip=ue_ip, replica=replica, port=port, vip=vip, vip_port=vip_port, since_ns=now)
            self.cams[cam] = rule
            present = self.rules_for('nat', 'SECON_N6', cam)
            # A SYN that reached this UPF before the rule existed left a conntrack entry with no NAT
            # binding; its retransmissions would keep bypassing the DNAT. Drop entries of this UE.
            ct = subprocess.run(['conntrack', '-D', '-s', ue_ip], capture_output=True, text=True)
            m = re.search(r'(\d+) flow entr', ct.stderr)
            ct_deleted = int(m.group(1)) if m else 0
        self.event(ev='n6_install', cam=cam, rule=rule, removed=removed, present=len(present),
                   conntrack_deleted=ct_deleted)
        return {'cam': cam, 'changed': True, 'rule': rule, 'removed_old': removed,
                'rules_present': len(present), 'conntrack_deleted': ct_deleted}

    def _remove(self, cam, now, reason):
        old = self.cams.pop(cam, None)
        c = self.counters().get(cam, {})
        tot = self.totals.setdefault(cam, {'ul': 0, 'dl': 0})
        for d in ('ul', 'dl'):
            tot[d] += c.get(d, {}).get('bytes', 0)
        n = self.delete_rules('nat', 'SECON_N6', cam) + self.delete_rules('mangle', 'SECON_CNT', cam)
        if old:
            self.history.append(dict(cam=cam, site=self.site, ue_ip=old['ue_ip'], replica=old['replica'],
                                     inicio_ns=old['since_ns'], fim_ns=now, motivo=reason,
                                     bytes_ul=c.get('ul', {}).get('bytes', 0),
                                     bytes_dl=c.get('dl', {}).get('bytes', 0)))
        left = len(self.rules_for('nat', 'SECON_N6', cam)) + len(self.rules_for('mangle', 'SECON_CNT', cam))
        return {'rules_deleted': n, 'rules_left': left, 'had_rule': old is not None}

    def remove(self, cam):
        with LOCK:
            r = self._remove(cam, time.time_ns(), reason='deleted')
        self.event(ev='n6_remove', cam=cam, **r)
        return r

    # ---- replicas ----
    def start_replica(self, rid, port, http_port):
        with LOCK:
            r = self.replicas.get(rid)
            if r and r['proc'].poll() is None:
                return {'id': rid, 'changed': False, 'port': r['port']}
            logp = os.path.join(self.a.data, f'replica_{rid}.jsonl')
            proc = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(__file__), 'replica.py'),
                                     '--instance', rid, '--port', str(port), '--http-port', str(http_port),
                                     '--log', logp])
            self.replicas[rid] = dict(port=port, http_port=http_port, proc=proc, started_ns=time.time_ns())
        self.event(ev='replica_start', id=rid, port=port, pid=proc.pid)
        return {'id': rid, 'changed': True, 'port': port, 'pid': proc.pid}

    def replica_health(self, rid):
        r = self.replicas.get(rid)
        if not r or r['proc'].poll() is not None:
            return {'id': rid, 'running': False, 'ready': False}
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{r["http_port"]}/health', timeout=1) as f:
                h = json.load(f)
            return {'id': rid, 'running': True, **h}
        except Exception as e:
            return {'id': rid, 'running': True, 'ready': False, 'err': str(e)}

    def stop_replica(self, rid):
        with LOCK:
            r = self.replicas.pop(rid, None)
        if not r:
            return {'id': rid, 'changed': False}
        r['proc'].terminate()
        try:
            r['proc'].wait(5)
        except subprocess.TimeoutExpired:
            r['proc'].kill()
        self.event(ev='replica_stop', id=rid)
        return {'id': rid, 'changed': True, 'stopped': r['proc'].poll() is not None}

    def cleanup(self):
        for cam in list(self.cams):
            self.remove(cam)
        for rid in list(self.replicas):
            self.stop_replica(rid)
        for table, chain, hooks in (('nat', 'SECON_N6', ['PREROUTING']),
                                    ('mangle', 'SECON_CNT', ['PREROUTING', 'POSTROUTING'])):
            for h in hooks:
                ipt('-t', table, '-D', h, '-j', chain, check=False)
            ipt('-t', table, '-F', chain, check=False)
            ipt('-t', table, '-X', chain, check=False)
        # back to the initial state of a started agent: empty chains hooked, so later rules work
        self.setup_chains()
        return {'clean': True}


def _unquote(line):
    import shlex
    return shlex.split(line)


def serve(agent, port):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, obj):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header('content-type', 'application/json')
            self.send_header('content-length', str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def body(self):
            n = int(self.headers.get('content-length', 0))
            return json.loads(self.rfile.read(n) or b'{}')

        def route(self, method):
            p = self.path.rstrip('/').split('/')[1:]
            try:
                if method == 'GET' and p == ['health']:
                    return self.reply(200, {'site': agent.site, 'utc_ns': time.time_ns()})
                if p[:2] == ['n6', 'cams']:
                    if method == 'GET' and len(p) == 2:
                        cnt = agent.counters()
                        return self.reply(200, {'utc_ns': time.time_ns(), 'cams': {
                            c: {**r, 'counters': cnt.get(c, {}), 'totals_prev': agent.totals.get(c)}
                            for c, r in agent.cams.items()}})
                    if method == 'PUT' and len(p) == 3:
                        b = self.body()
                        return self.reply(200, agent.install(p[2], b['ue_ip'], b['replica'],
                                                             b.get('vip', agent.a.vip),
                                                             int(b.get('vip_port', agent.a.vip_port))))
                    if method == 'DELETE' and len(p) == 3:
                        return self.reply(200, agent.remove(p[2]))
                if p == ['host'] and method == 'GET':
                    return self.reply(200, host_state())
                if p == ['n6', 'cumulative'] and method == 'GET':
                    # bytes per camera since this agent started (removed rules included),
                    # monotonic per (camera, agent epoch): consumers diff it per window
                    with LOCK:
                        cnt = agent.counters()
                        cams = {}
                        for c in set(cnt) | set(agent.totals):
                            tot = agent.totals.get(c, {'ul': 0, 'dl': 0})
                            cams[c] = {d: tot[d] + cnt.get(c, {}).get(d, {}).get('bytes', 0) for d in ('ul', 'dl')}
                            cams[c]['epoch'] = agent.epoch
                    return self.reply(200, {'utc_ns': time.time_ns(), 'epoch': agent.epoch, 'cams': cams})
                if p == ['n6', 'history'] and method == 'GET':
                    return self.reply(200, agent.history)
                if method == 'GET' and p == ['upflog']:
                    path = os.path.join(agent.a.data, 'log', 'upf.log')
                    lines = open(path, errors='replace').read().splitlines()[-5000:] if os.path.exists(path) else []
                    return self.reply(200, lines)
                if method == 'GET' and len(p) == 2 and p[0] == 'logs':
                    # GET /logs/{name}?since=ns : raw JSONL lines (replica_X, edge_agent_S) with utc >= since
                    name, _, q = p[1].partition('?')
                    since = int(q.split('since=')[1]) if 'since=' in q else 0
                    if not re.fullmatch(r'(replica_[A-Za-z0-9]+|edge_agent_[A-Za-z0-9]+)', name):
                        return self.reply(400, {'error': 'bad log name'})
                    path = os.path.join(agent.a.data, name + '.jsonl')
                    out = []
                    if os.path.exists(path):
                        with open(path) as f:
                            for line in f:
                                try:
                                    j = json.loads(line)
                                except ValueError:
                                    continue
                                t = j.get('done_ns') or j.get('recv_ns') or j.get('utc_ns') or 0
                                if t >= since:
                                    out.append(j)
                    return self.reply(200, out)
                if p[:1] == ['replicas']:
                    if method == 'GET' and len(p) == 1:
                        return self.reply(200, [agent.replica_health(r) for r in agent.replicas])
                    if method == 'GET' and len(p) == 2:
                        return self.reply(200, agent.replica_health(p[1]))
                    if method == 'PUT' and len(p) == 2:
                        b = self.body()
                        return self.reply(200, agent.start_replica(p[1], int(b['port']), int(b['http_port'])))
                    if method == 'DELETE' and len(p) == 2:
                        return self.reply(200, agent.stop_replica(p[1]))
                if p == ['all'] and method == 'DELETE':
                    return self.reply(200, agent.cleanup())
                return self.reply(404, {'error': 'not found'})
            except (ValueError, KeyError) as e:
                return self.reply(400, {'error': str(e)})
            except LookupError as e:
                return self.reply(409, {'error': str(e)})
            except RuntimeError as e:
                return self.reply(500, {'error': str(e)})

        def do_GET(self):
            self.route('GET')

        def do_PUT(self):
            self.route('PUT')

        def do_DELETE(self):
            self.route('DELETE')

    ThreadingHTTPServer((agent.a.bind, port), H).serve_forever()


def host_state():
    """Host load, CPU time, frequency and temperatures (procfs/sysfs, no root needed)."""
    out = {'utc_ns': time.time_ns()}
    try:
        cpu = open('/proc/stat').readline().split()[1:]
        out['cpu_jiffies'] = [int(x) for x in cpu]   # user nice system idle iowait irq softirq steal
        out['loadavg'] = [float(x) for x in open('/proc/loadavg').read().split()[:3]]
        mem = dict(l.split(':', 1) for l in open('/proc/meminfo') if ':' in l)
        out['mem_available_kb'] = int(mem['MemAvailable'].split()[0])
    except (OSError, ValueError, KeyError):
        pass
    freqs = []
    base = '/sys/devices/system/cpu'
    for d in sorted(os.listdir(base)):
        f = os.path.join(base, d, 'cpufreq', 'scaling_cur_freq')
        if d.startswith('cpu') and os.path.exists(f):
            try:
                freqs.append(int(open(f).read()))
            except (OSError, ValueError):
                pass
    out['freq_khz'] = freqs
    temps = {}
    for root in ('/sys/class/thermal', '/sys/class/hwmon'):
        if not os.path.isdir(root):
            continue
        for d in sorted(os.listdir(root)):
            dp = os.path.join(root, d)
            if root.endswith('thermal') and d.startswith('thermal_zone'):
                try:
                    temps[open(os.path.join(dp, 'type')).read().strip() + ':' + d] = \
                        int(open(os.path.join(dp, 'temp')).read()) / 1000
                except (OSError, ValueError):
                    pass
            elif root.endswith('hwmon'):
                try:
                    name = open(os.path.join(dp, 'name')).read().strip()
                except OSError:
                    continue
                for f in sorted(os.listdir(dp)):
                    if f.startswith('temp') and f.endswith('_input'):
                        try:
                            temps[f'{name}:{d}:{f[:-6]}'] = int(open(os.path.join(dp, f)).read()) / 1000
                        except (OSError, ValueError):
                            pass
    out['temp_c'] = temps
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--site', required=True)
    ap.add_argument('--bind', default='0.0.0.0')
    ap.add_argument('--port', type=int, default=7090)
    ap.add_argument('--tun', default='ogstun')
    ap.add_argument('--ue-pool', default='192.168.100.0/24')
    ap.add_argument('--local-ip', default='192.168.100.1', help='DNAT target (address of this host)')
    ap.add_argument('--vip', default='10.200.0.10')
    ap.add_argument('--vip-port', type=int, default=5000)
    ap.add_argument('--data', default='/data')
    ap.add_argument('--log', default=None)
    a = ap.parse_args()
    os.makedirs(a.data, exist_ok=True)
    a.log = a.log or os.path.join(a.data, f'edge_agent_{a.site}.jsonl')
    serve(Agent(a), a.port)


if __name__ == '__main__':
    main()
