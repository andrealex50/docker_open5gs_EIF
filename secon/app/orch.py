#!/usr/bin/env python3
"""SECON orchestrator / adaptor (runs on the central node, Python 3 stdlib + curl).

Moves one camera between sites with explicit, timestamped phases, and records a
run folder: eventos.jsonl, frames_<cam>.csv, emit_<cam>.jsonl, avaliacao.jsonl,
energia.csv, estado_antes/depois.json, manifest.json.

Phases of a move (eventos.jsonl "fase"):
  pedido -> pronto (replica ready at destination) -> aceite (SMF accepted the
  preference) -> sessao_destino (operational session on the target UPF, new IP)
  -> regras_destino (N6 installed at destination = "active")
  -> primeiro_pacote (uplink bytes of this camera counted at destination)
  -> primeiro_resultado (replica at destination processed a frame of this camera)
  -> confirmado (N consecutive frames processed at destination)
  -> remocao_origem (N6 removed at source, 0 rules left, source UPF has no session
     for this camera) -> fim / erro

Config: JSON file with sites {A:{upf, agent}, B:{...}}, smf_api, cams {cam:{supi, container}},
mqtt log path, outlets {A:17, B:21}, video folder, emitter image.
"""
import argparse
import csv
import json
import os
import subprocess
import threading
import time
import urllib.request
from pathlib import Path


def now():
    return time.time_ns()


class Http:
    @staticmethod
    def req(method, url, body=None, timeout=5):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(url, data=data, method=method,
                                   headers={'content-type': 'application/json'})
        try:
            with urllib.request.urlopen(r, timeout=timeout) as f:
                return f.status, json.loads(f.read() or b'null')
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b'null')

    @staticmethod
    def h2(method, url, body=None, timeout=5):
        """HTTP/2 prior knowledge (SMF SBI) through curl."""
        cmd = ['curl', '-s', '--http2-prior-knowledge', '-m', str(timeout), '-X', method,
               '-w', '\n%{http_code}', url]
        if body is not None:
            cmd += ['-H', 'content-type: application/json', '-d', json.dumps(body)]
        out = subprocess.run(cmd, capture_output=True, text=True).stdout
        txt, _, code = out.rpartition('\n')
        try:
            return int(code), json.loads(txt) if txt.strip() else None
        except ValueError:
            return int(code or 0), txt


class Run:
    def __init__(self, cfg, run_dir, run_id):
        self.cfg = cfg
        self.dir = Path(run_dir).resolve()
        self.dir.mkdir(parents=True, exist_ok=False)
        self.id = run_id
        self.ev = open(self.dir / 'eventos.jsonl', 'a', buffering=1)
        self.lock = threading.Lock()
        self.t_start = now()
        self.emitters = {}

    # ---------- logging ----------
    def event(self, **kw):
        kw = {'utc_ns': now(), 'run': self.id, **kw}
        with self.lock:
            self.ev.write(json.dumps(kw, separators=(',', ':')) + '\n')
        return kw

    # ---------- APIs ----------
    def smf(self, method, path='', body=None):
        return Http.h2(method, self.cfg['smf_api'] + path, body)

    def agent(self, site, method, path, body=None):
        return Http.req(method, self.cfg['sites'][site]['agent'] + path, body)

    def upf_sessions(self, site):
        try:
            with urllib.request.urlopen(f"http://{self.cfg['sites'][site]['upf']}:9091/metrics", timeout=2) as f:
                for line in f.read().decode().splitlines():
                    if line.startswith('fivegs_upffunction_upf_sessionnbr'):
                        return int(float(line.split()[1]))
        except OSError:
            return None

    def snapshot(self, name):
        st = {'utc_ns': now(), 'smf': self.smf('GET')[1], 'sites': {}}
        for s in self.cfg['sites']:
            st['sites'][s] = {'upf_sessions': self.upf_sessions(s),
                              'n6': self.agent(s, 'GET', '/n6/cams')[1],
                              'replicas': self.agent(s, 'GET', '/replicas')[1]}
        (self.dir / f'estado_{name}.json').write_text(json.dumps(st, indent=1))
        return st

    def session_of(self, cam):
        code, prefs = self.smf('GET')
        supi = self.cfg['cams'][cam]['supi']
        for p in prefs or []:
            if p['supi'] == supi:
                return p.get('session')
        return None

    # ---------- emitters ----------
    def start_emitter(self, cam, t0_ns, duration_s, seed):
        c = self.cfg['cams'][cam]
        name = f'secon-emit-{cam}-{self.id}'[:60]
        args = ['docker', 'run', '-d', '--rm', '--name', name, '--network', f"container:{c['container']}",
                '--cap-add', 'NET_ADMIN', '--cap-add', 'NET_RAW',
                '-v', f"{self.cfg['app_dir']}:/app:ro", '-v', f"{self.cfg['video']}:/video:ro",
                '-v', f"{self.dir}:/out", self.cfg.get('app_image', 'secon_app:dev'),
                'python', 'emitter.py', '--cam', cam, '--video', '/video/frames',
                '--service', self.cfg['vip'], '--t0-ns', str(t0_ns), '--duration', str(duration_s),
                '--seed', str(seed), '--out', f'/out/frames_{cam}.csv', '--events', f'/out/emit_{cam}.jsonl']
        p = subprocess.run(args, capture_output=True, text=True)
        if p.returncode:
            raise RuntimeError(f'docker run {cam}: {p.stderr.strip()}')
        cid = p.stdout.strip()
        self.emitters[cam] = name
        self.event(fase='emissor_inicio', cam=cam, container=name, t0_ns=t0_ns, duracao_s=duration_s, seed=seed)
        return cid

    def wait_emitters(self, timeout):
        end = time.time() + timeout
        for cam, name in self.emitters.items():
            forced = False
            while True:
                r = subprocess.run(['docker', 'inspect', name], capture_output=True)
                if r.returncode != 0:
                    break
                if time.time() >= end:
                    subprocess.run(['docker', 'stop', '-t', '5', name], capture_output=True)
                    forced = True
                    break
                time.sleep(1)
            self.event(fase='emissor_fim', cam=cam, forcado=forced)

    # ---------- placement ----------
    def place(self, cam, site, replica, pref_id):
        """Initial placement (no session yet or already there)."""
        upf = self.cfg['sites'][site]['upf']
        code, r = self.smf('PUT', f'/{pref_id}', {'supi': self.cfg['cams'][cam]['supi'], 'dnn': 'internet',
                                                  'snssai': {'sst': 1}, 'upf': upf, 'validitySec': 0})
        self.event(fase='preferencia', cam=cam, site=site, http=code, resp=r)
        return code, r

    def ensure_replica(self, site, rid, port, http_port, timeout=20):
        code, r = self.agent(site, 'PUT', f'/replicas/{rid}', {'port': port, 'http_port': http_port})
        end = time.time() + timeout
        while time.time() < end:
            c, h = self.agent(site, 'GET', f'/replicas/{rid}')
            if h and h.get('ready'):
                return h
            time.sleep(0.2)
        raise RuntimeError(f'replica {rid}@{site} not ready')

    def setup(self, initial, timeout=30):
        """Initial state: every camera on its initial site, replica running, N6 rule present,
        and no N6 rule for it on any other site."""
        for cam, (site, rid) in initial.items():
            upf = self.cfg['sites'][site]['upf']
            self.ensure_replica(site, rid, *self.cfg['replica_ports'][rid])
            self.place(cam, site, rid, pref_id=f'init-{cam}')
            end = time.time() + timeout
            while time.time() < end:
                sess = self.session_of(cam)
                if sess and sess.get('operational') and sess.get('upf') == upf:
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError(f'{cam} not on {site}: {sess}')
            for other in self.cfg['sites']:
                if other != site:
                    self.agent(other, 'DELETE', f'/n6/cams/{cam}')
            code, r = self.agent(site, 'PUT', f'/n6/cams/{cam}', {'ue_ip': sess['ueIpv4'], 'replica': rid})
            self.event(fase='estado_inicial', cam=cam, site=site, replica=rid, sessao=sess, n6_http=code)

    # ---------- the move ----------
    def move(self, cam, src, dst, replica_dst, pref_id, confirm_n=3, phase_timeout=30,
             request_repeats=1, revert_on_fail=True, confirm=True):
        c = self.cfg['cams'][cam]
        dst_upf = self.cfg['sites'][dst]['upf']
        self.n_ops = getattr(self, 'n_ops', 0) + 1
        op = f'{self.id}:{self.n_ops}:{cam}:{src}->{dst}:{pref_id}'
        res = {'op': op, 'cam': cam, 'src': src, 'dst': dst, 'replica': replica_dst}
        t_req = self.event(fase='pedido', op=op, cam=cam, origem=src, destino=dst, replica=replica_dst)['utc_ns']
        res['t_pedido'] = t_req
        h = self.ensure_replica(dst, replica_dst, *self.cfg['replica_ports'][replica_dst])
        res['t_pronto'] = self.event(fase='pronto', op=op, cam=cam, replica=replica_dst, health=h)['utc_ns']
        sess0 = self.session_of(cam)
        body = {'supi': c['supi'], 'dnn': 'internet', 'snssai': {'sst': 1}, 'upf': dst_upf, 'validitySec': 3600}
        for i in range(request_repeats):
            code, r = self.smf('PUT', f'/{pref_id}', body)
            ev = self.event(fase='aceite' if i == 0 else 'pedido_repetido', op=op, cam=cam, http=code,
                            acao=(r or {}).get('action') if isinstance(r, dict) else None,
                            changed=(r or {}).get('changed') if isinstance(r, dict) else None,
                            sessao_antes=sess0)
            if i == 0:
                res['t_aceite'] = ev['utc_ns']
                res['http'] = code
            if code not in (200, 201):
                res['erro'] = f'SMF {code}: {r}'
                self.event(fase='erro', op=op, cam=cam, motivo=res['erro'])
                return res
        # session on destination
        end = time.time() + phase_timeout
        sess = None
        while time.time() < end:
            sess = self.session_of(cam)
            if sess and sess.get('operational') and sess.get('upf') == dst_upf:
                break
            time.sleep(0.05)
        else:
            res['erro'] = 'timeout sessao_destino'
            self.event(fase='erro', op=op, cam=cam, motivo=res['erro'], sessao=sess)
            return res
        res['t_sessao'] = self.event(fase='sessao_destino', op=op, cam=cam, sessao=sess,
                                     ip_novo=sess['ueIpv4'] != (sess0 or {}).get('ueIpv4'))['utc_ns']
        res['ip'] = sess['ueIpv4']
        # N6 at destination
        code, r = self.agent(dst, 'PUT', f'/n6/cams/{cam}', {'ue_ip': sess['ueIpv4'], 'replica': replica_dst})
        res['t_regras'] = self.event(fase='regras_destino', op=op, cam=cam, http=code, resp=r)['utc_ns']
        if not confirm:
            # network path ready (TI active); confirmation and source removal are the caller's policy
            res['ok_rede'] = True
            return res
        conf = self.wait_confirm(cam, dst, replica_dst, op, t_req, confirm_n, phase_timeout)
        res.update(conf)
        if conf['t_confirmado'] is None:
            res['erro'] = 'timeout confirmacao'
            self.event(fase='erro', op=op, cam=cam, motivo=res['erro'])
            if revert_on_fail:
                res['reversao'] = self.revert(cam, src, dst, pref_id, op, phase_timeout)
            return res
        rem = self.remove_source(cam, src, dst, op)
        res.update(rem)
        self.event(fase='fim', op=op, cam=cam, ok=res['ok'])
        return res

    def wait_confirm(self, cam, dst, replica_dst, op, t_req, confirm_n=3, timeout=30):
        """First packet (UPF counter at dst), first result and confirmation (confirm_n consecutive
        useful results reported by the application API of the destination replica)."""
        t_pkt = t_res = t_conf = None
        end = time.time() + timeout
        while time.time() < end and t_conf is None:
            if t_pkt is None:
                cams = (self.agent(dst, 'GET', '/n6/cams')[1] or {}).get('cams', {})
                ul = cams.get(cam, {}).get('counters', {}).get('ul', {}).get('bytes', 0)
                if ul > 0:
                    t_pkt = self.event(fase='primeiro_pacote', op=op, cam=cam, bytes_ul=ul)['utc_ns']
            port_http = self.cfg['replica_ports'][replica_dst][1]
            try:
                with urllib.request.urlopen(f"http://{self.cfg['sites'][dst]['upf']}:{port_http}/cams", timeout=1) as f:
                    rc = json.load(f)['cams'].get(cam)
            except OSError:
                rc = None
            if rc and rc['last_ns'] >= t_req:
                if t_res is None:
                    t_res = self.event(fase='primeiro_resultado', op=op, cam=cam, replica=replica_dst,
                                       first_ns=rc['first_ns'], seq=rc['last_seq'])['utc_ns']
                if rc['consecutive_ok'] >= confirm_n:
                    t_conf = self.event(fase='confirmado', op=op, cam=cam, replica=replica_dst,
                                        consecutivos=rc['consecutive_ok'], seq=rc['last_seq'])['utc_ns']
            time.sleep(0.1)
        return {'t_primeiro_pacote': t_pkt, 't_primeiro_resultado': t_res, 't_confirmado': t_conf}

    def remove_source(self, cam, src, dst, op):
        """Remove the camera's N6 rule at the source and confirm the session is on dst."""
        dst_upf = self.cfg['sites'][dst]['upf']
        code, r = self.agent(src, 'DELETE', f'/n6/cams/{cam}')
        n_src = self.upf_sessions(src)
        sess_now = self.session_of(cam)
        ok = (r or {}).get('rules_left') == 0 and bool(sess_now) and sess_now.get('upf') == dst_upf
        t = self.event(fase='remocao_origem', op=op, cam=cam, http=code, resp=r,
                       upf_origem_sessoes=n_src, confirmada=bool(ok))['utc_ns']
        return {'t_remocao': t, 'ok': bool(ok)}

    def revert(self, cam, src, dst, pref_id, op, timeout=30):
        """Partial reversal: the camera's session already moved to dst but service there was never
        confirmed. The source rule was never removed (removal only after confirmation): bring the
        session back to src, point the source rule at the new IP, remove the rule at dst."""
        c = self.cfg['cams'][cam]
        src_upf = self.cfg['sites'][src]['upf']
        t = self.event(fase='reversao_pedido', op=op, cam=cam, para=src)['utc_ns']
        code, r = self.smf('PUT', f'/{pref_id}', {'supi': c['supi'], 'dnn': 'internet', 'snssai': {'sst': 1},
                                                   'upf': src_upf, 'validitySec': 3600})
        end = time.time() + timeout
        sess = None
        while time.time() < end:
            sess = self.session_of(cam)
            if sess and sess.get('operational') and sess.get('upf') == src_upf:
                break
            time.sleep(0.05)
        else:
            self.event(fase='erro', op=op, cam=cam, motivo='reversao sem sessao na origem', sessao=sess)
            return {'ok': False}
        rid_src = self.cfg.get('origem_replica', {}).get(cam) or (
            self.cfg['initial'][cam][1] if self.cfg['initial'][cam][0] == src else self.cfg['move_replica'][src])
        self.agent(src, 'PUT', f'/n6/cams/{cam}', {'ue_ip': sess['ueIpv4'], 'replica': rid_src})
        code_d, rd = self.agent(dst, 'DELETE', f'/n6/cams/{cam}')
        ok = (rd or {}).get('rules_left') == 0
        self.event(fase='reversao_fim', op=op, cam=cam, sessao=sess, destino_regras=rd, ok=ok,
                   ms=(now() - t) // 10**6)
        return {'ok': ok, 'ip': sess['ueIpv4'], 'ms': (now() - t) // 10**6}

    def refuse(self, cam, bad_upf, pref_id):
        """Refused destination: the SMF must reject an unknown/unassociated UPF and leave the
        camera's session, IP and rules untouched."""
        before = self.session_of(cam)
        op = f'{self.id}:{cam}:recusa:{bad_upf}'
        t_req = self.event(fase='pedido', op=op, cam=cam, destino=bad_upf)['utc_ns']
        code, r = self.smf('PUT', f'/{pref_id}', {'supi': self.cfg['cams'][cam]['supi'], 'dnn': 'internet',
                                                   'snssai': {'sst': 1}, 'upf': bad_upf, 'validitySec': 60})
        self.event(fase='recusado' if code >= 400 else 'aceite', op=op, cam=cam, http=code, resp=r)
        time.sleep(5)
        after = self.session_of(cam)
        ok = code >= 400 and after == before
        self.event(fase='recusa_verificada', op=op, cam=cam, sessao_antes=before, sessao_depois=after, ok=ok)
        return {'op': op, 'cam': cam, 'http': code, 'ok': ok, 'caso': 'recusa', 't_pedido': t_req}

    # ---------- energy chain (AF side) ----------
    def chain_start(self, extra_after_s):
        """Start the feeder and the AF receiver for this run, and subscribe each camera at the NEF."""
        ch = self.cfg['chain']
        here = os.path.dirname(os.path.abspath(__file__))
        self.procs = []
        self.procs.append(subprocess.Popen(
            ['python3', os.path.join(here, 'af.py'), '--bind', ch['af_bind'], '--port', str(ch['af_port']),
             '--log', str(self.dir / 'af.jsonl')], stdout=subprocess.DEVNULL, stderr=open(self.dir / 'af.err', 'w')))
        self.procs.append(subprocess.Popen(
            ['python3', os.path.join(here, 'feeder.py'), '--config', self.cfg['_path'], '--collector', ch['collector'],
             '--out', str(self.dir), '--window', str(ch.get('window_s', 10))],
            stdout=subprocess.DEVNULL, stderr=open(self.dir / 'feeder.err', 'w')))
        time.sleep(2)
        self.nef_subs = {}
        for cam, c in self.cfg['cams'].items():
            body = {'notificationDestination': f"http://{ch['af_bind']}:{ch['af_port']}/af/v1/energy",
                    'supi': c['supi'], 'dnn': 'internet', 'snssai': {'sst': 1}, 'event': 'PDU_SESSION_ENERGY',
                    'repPeriod': ch.get('window_s', 10), 'propagateMeta': True}
            code, r = Http.req('POST', f"{ch['nef']}/3gpp-energy/v1/{ch.get('af_id', 'secon-orch')}/subscriptions", body)
            self.nef_subs[cam] = (r or {}).get('id') if isinstance(r, dict) else None
            self.event(fase='subscricao_af', cam=cam, http=code, resp=r)
        self.chain_tail_s = extra_after_s

    def chain_snapshot(self, name):
        ch = self.cfg['chain']
        code, r = Http.req('GET', f"{ch['nef']}/3gpp-energy/v1/{ch.get('af_id', 'secon-orch')}/subscriptions")
        self.event(fase=f'subscricoes_{name}', http=code, subs=r)
        return r

    def chain_stop(self):
        ch = self.cfg['chain']
        # let the last windows reach the AF (EIF report lag + period), then unsubscribe
        time.sleep(self.chain_tail_s)
        for cam, sid in (self.nef_subs or {}).items():
            if sid:
                code, _ = Http.req('DELETE', f"{ch['nef']}/3gpp-energy/v1/{ch.get('af_id', 'secon-orch')}/subscriptions/{sid}")
                self.event(fase='subscricao_af_removida', cam=cam, http=code)
        for p in self.procs:
            p.terminate()
        for p in self.procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()

    # ---------- capture ----------
    def pcap_start(self, iface, filt):
        self.pcap = subprocess.Popen(['sudo', '-n', 'tcpdump', '-i', iface, '-U', '-w',
                                      str(self.dir / 'controlo.pcap'), filt],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1)
        self.event(fase='captura_inicio', iface=iface, filtro=filt)

    def pcap_stop(self):
        if getattr(self, 'pcap', None):
            subprocess.run(['sudo', '-n', 'pkill', '-INT', '-f', str(self.dir / 'controlo.pcap')])
            self.pcap.wait(timeout=10)
            self.event(fase='captura_fim')

    def logs(self, t_from, t_to):
        """Copy the core/UPF log lines of the run window (Open5GS 'MM/DD HH:MM:SS.mmm' local time)."""
        def keep(line):
            try:
                ts = time.mktime(time.strptime(time.strftime('%Y ') + line[:14], '%Y %m/%d %H:%M:%S'))
            except ValueError:
                return False
            return t_from / 1e9 - 2 <= ts <= t_to / 1e9 + 2
        for name, path in self.cfg.get('core_logs', {}).items():
            if os.path.exists(path):
                with open(path, errors='replace') as f, open(self.dir / f'log_{name}.txt', 'w') as out:
                    out.writelines(l for l in f if keep(l))
        for s in self.cfg['sites']:
            code, lines = self.agent(s, 'GET', '/upflog')
            with open(self.dir / f'log_upf_{s}.txt', 'w') as out:
                out.writelines(l + '\n' for l in (lines or []) if keep(l))

    # ---------- evidence ----------
    def collect(self, t_from, t_to):
        # replica logs from both sites -> avaliacao.jsonl (independent reference)
        with open(self.dir / 'avaliacao.jsonl', 'w') as out:
            for s in self.cfg['sites']:
                for rid in self.cfg['replica_ports']:
                    if not rid.startswith(s):
                        continue
                    code, lines = self.agent(s, 'GET', f'/logs/replica_{rid}?since={t_from}')
                    for j in lines or []:
                        t = j.get('done_ns') or j.get('recv_ns') or j.get('utc_ns') or 0
                        if t <= t_to:
                            out.write(json.dumps({'site': s, **j}, separators=(',', ':')) + '\n')
                code, h = self.agent(s, 'GET', '/n6/history')
                out.write(json.dumps({'site': s, 'ev': 'n6_history', 'history': h}) + '\n')
        # energy: raw MQTT lines for outlets in [t_from, t_to]
        outlets = {str(v): k for k, v in self.cfg['outlets'].items()}
        with open(self.cfg['mqtt_log']) as f, open(self.dir / 'energia.csv', 'w', newline='') as out:
            w = csv.writer(out)
            w.writerow(['outlet', 'utc_ns', 'valor', 'unidade', 'qualidade', 'natureza', 'cumulado_Wh', 'fonte'])
            for line in f:
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                o = j['topic'].split('/')[-2]
                if o not in outlets:
                    continue
                from datetime import datetime
                t = int(datetime.strptime(j['tst'], '%Y-%m-%dT%H:%M:%S.%f%z').timestamp() * 1e9)
                if t_from - 10e9 <= t <= t_to + 10e9:
                    w.writerow([o, t, j['payload']['activePower'], 'W',
                                'retida' if j.get('retain') else 'ok', 'potencia_instantanea_rececao',
                                j['payload'].get('cumulatedEnergy'), 'pdu_mqtt'])


def host_sampler(run, period_s, stop):
    """Host state of every site every period_s -> host.jsonl (independent of the levels)."""
    with open(run.dir / 'host.jsonl', 'a', buffering=1) as f:
        while not stop.is_set():
            for site in run.cfg['sites']:
                code, h = run.agent(site, 'GET', '/host')
                if code == 200:
                    f.write(json.dumps({'site': site, **h}, separators=(',', ':')) + '\n')
            stop.wait(period_s)


def e0(cfg, a):
    """E0 series on one edge: base period with the UPF active and no application, then six
    levels in a seeded random order (application ready without video, 1..5 cameras)."""
    import random
    site, other = a.site, [s for s in cfg['sites'] if s != a.site]
    run_id = f'E0-{site}-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    run = Run(cfg, Path(a.out) / run_id, run_id)
    cams = sorted(cfg['cams'])[:a.max_cams]
    reps = {cam: f'{site}{i + 1}' for i, cam in enumerate(cams)}
    ports = {r: [5000 + i + 1, 6000 + i + 1] for i, r in enumerate(reps.values())}
    cfg['replica_ports'].update(ports)
    levels = ['app_sem_video'] + list(range(1, len(cams) + 1))
    random.Random(a.seed).shuffle(levels)
    run.event(fase='e0_plano', site=site, outra=other, camaras=cams, ordem=levels, seed=a.seed,
              base_min=a.base_min, patamar_min=a.level_min, descarte_min=a.discard_min)
    # the other edge idles: no rules, no replicas
    for o in other:
        code, r = run.agent(o, 'DELETE', '/all')
        run.event(fase='repouso', site=o, http=code, resp=r)
    # every camera's session on this site
    for cam in cams:
        run.place(cam, site, None, pref_id=f'init-{cam}')
    end = time.time() + 60
    while time.time() < end:
        sess = {c: run.session_of(c) for c in cams}
        if all(v and v.get('operational') and v.get('upf') == cfg['sites'][site]['upf'] for v in sess.values()):
            break
        time.sleep(0.5)
    run.event(fase='sessoes', sessoes=sess)
    stop = threading.Event()
    th = threading.Thread(target=host_sampler, args=(run, a.host_period, stop), daemon=True)
    th.start()
    run.snapshot('antes')
    # base: UPF active, application stopped
    run.agent(site, 'DELETE', '/all')
    t = run.event(fase='patamar_inicio', patamar='upf_sem_aplicacao', duracao_s=a.base_min * 60)['utc_ns']
    time.sleep(a.base_min * 60)
    run.event(fase='patamar_fim', patamar='upf_sem_aplicacao', inicio_ns=t)
    for lv in levels:
        for cam, rid in reps.items():
            run.ensure_replica(site, rid, *ports[rid])
        k = 0 if lv == 'app_sem_video' else lv
        active = cams[:k]
        for cam in cams:
            if cam in active:
                s_ = run.session_of(cam)
                code, r = run.agent(site, 'PUT', f'/n6/cams/{cam}', {'ue_ip': s_['ueIpv4'], 'replica': reps[cam]})
                if code not in (200, 201):
                    run.event(fase='erro', cam=cam, motivo=f'N6 {code}: {r}')
                    raise RuntimeError(f'N6 rule for {cam} at {site}: {code} {r}')
            else:
                run.agent(site, 'DELETE', f'/n6/cams/{cam}')
        dur = a.level_min * 60
        t0 = (now() // 10**9 + 2) * 10**9
        run.emitters = {}
        for cam in active:
            run.start_emitter(cam, t0, dur, seed=cfg.get('seed', 0))
        run.event(fase='patamar_inicio', patamar=str(lv), camaras=active, t0_ns=t0, duracao_s=dur)
        time.sleep(max(0, (t0 - now()) / 1e9) + dur)
        run.wait_emitters(timeout=30)
        run.event(fase='patamar_fim', patamar=str(lv), inicio_ns=t0)
        # emitter files of this level are kept apart
        for cam in active:
            for kind in ('frames', 'emit'):
                src = run.dir / (f'{kind}_{cam}.csv' if kind == 'frames' else f'{kind}_{cam}.jsonl')
                if src.exists():
                    src.rename(run.dir / f'{src.stem}_p{lv}{src.suffix}')
    stop.set()
    th.join(timeout=10)
    run.agent(site, 'DELETE', '/all')
    run.snapshot('depois')
    t_end = now()
    run.collect(run.t_start, t_end)
    manifest = {'run_id': run_id, 'inicio_ns': run.t_start, 'fim_ns': t_end, 'args': vars(a), 'config': cfg,
                'ordem': levels}
    (run.dir / 'manifest.json').write_text(json.dumps(manifest, indent=1))
    print(json.dumps({'run': str(run.dir), 'ordem': levels}))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--config', required=True)
    sub = ap.add_subparsers(dest='cmd', required=True)
    g = sub.add_parser('g1')
    g.add_argument('--out', required=True)
    g.add_argument('--cycles', type=int, default=3)
    g.add_argument('--dwell', type=float, default=30)
    g.add_argument('--warmup', type=float, default=20)
    g.add_argument('--recusa', action='store_true')
    g.add_argument('--reversao', action='store_true')
    g.add_argument('--cadeia', action='store_true', help='feeder + EIF->NEF->AF subscriptions during the run')
    e = sub.add_parser('e0')
    e.add_argument('--site', required=True)
    e.add_argument('--out', required=True)
    e.add_argument('--base-min', type=float, default=30)
    e.add_argument('--level-min', type=float, default=10)
    e.add_argument('--discard-min', type=float, default=3)
    e.add_argument('--max-cams', type=int, default=5)
    e.add_argument('--seed', type=int, default=1)
    e.add_argument('--host-period', type=float, default=5)
    s = sub.add_parser('estado')
    a = ap.parse_args()
    cfg = json.load(open(a.config))
    cfg['_path'] = os.path.abspath(a.config)
    if a.cmd == 'e0':
        return e0(cfg, a)
    if a.cmd == 'estado':
        r = Run.__new__(Run)
        r.cfg = cfg
        print(json.dumps({'smf': r.smf('GET'), 'A': r.upf_sessions('A'), 'B': r.upf_sessions('B')}, indent=1))
        return
    run_id = 'G1-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    run = Run(cfg, Path(a.out) / run_id, run_id)
    run.setup(cfg['initial'])
    if a.cadeia:
        run.chain_start(extra_after_s=cfg['chain'].get('tail_s', 50))
        time.sleep(cfg['chain'].get('lead_s', 30))
        run.chain_snapshot('antes')
    run.snapshot('antes')
    run.pcap_start(cfg.get('pcap_iface', 'any'), cfg.get('pcap_filter', 'sctp or udp port 8805'))
    cams = list(cfg['cams'])
    t0 = (now() // 10**9 + 3) * 10**9
    extra = (25 + a.dwell) * (1 if a.recusa else 0) + (60 + a.dwell) * (1 if a.reversao else 0)
    dur = a.warmup + a.cycles * 2 * a.dwell + extra + 20
    for cam in cams:
        run.start_emitter(cam, t0, dur, seed=cfg.get('seed', 0))
    time.sleep(a.warmup + 3)
    results = []

    def record(r):
        results.append(r)
        with open(run.dir / 'mudancas.jsonl', 'a') as f:
            f.write(json.dumps(r) + '\n')

    for k in range(a.cycles):
        for src, dst in (('A', 'B'), ('B', 'A')):
            r = run.move('cam1', src, dst, cfg['move_replica'][dst], pref_id='g1-cam1',
                         request_repeats=2 if k == 0 and src == 'A' else 1, revert_on_fail=False)
            r['ciclo'] = k + 1
            record(r)
            if not r.get('ok'):
                break
            time.sleep(a.dwell)
        if results and not results[-1].get('ok'):
            break
    if all(r.get('ok') for r in results) and a.recusa:
        r = run.refuse('cam1', cfg['refused_upf'], pref_id='g1-cam1-recusa')
        record(r)
        time.sleep(a.dwell)
    if all(r.get('ok') for r in results) and a.reversao:
        # destination accepts traffic after "active" but never processes cam1 -> no confirmation
        rep = cfg['move_replica']['B']
        run.ensure_replica('B', rep, *cfg['replica_ports'][rep])
        port_http = cfg['replica_ports'][rep][1]
        Http.req('POST', f"http://{cfg['sites']['B']['upf']}:{port_http}/inject",
                 {'mode': 'drop_cam', 'cam': 'cam1', 'seconds': 25})
        run.event(fase='injecao', site='B', replica=rep, cam='cam1', modo='drop_cam', s=25)
        r = run.move('cam1', 'A', 'B', rep, pref_id='g1-cam1', phase_timeout=15, revert_on_fail=True)
        r['caso'] = 'reversao_parcial'
        r['ok_reversao'] = bool((r.get('reversao') or {}).get('ok')) and r.get('erro') == 'timeout confirmacao'
        record(r)
        time.sleep(a.dwell)
    run.wait_emitters(timeout=dur + 30)
    run.snapshot('depois')
    if a.cadeia:
        run.chain_snapshot('depois')
        run.chain_stop()
    run.pcap_stop()
    t_end = now()
    run.collect(run.t_start, t_end)
    run.logs(run.t_start, t_end)
    manifest = {'run_id': run_id, 'inicio_ns': run.t_start, 'fim_ns': t_end, 't0_emissores_ns': t0,
                'duracao_emissores_s': dur, 'args': vars(a), 'config': cfg, 'mudancas': len(results)}
    (run.dir / 'manifest.json').write_text(json.dumps(manifest, indent=1))
    print(json.dumps({'run': str(run.dir), 'mudancas': [
        {k: r.get(k) for k in ('ciclo', 'caso', 'src', 'dst', 'ok', 'ok_reversao', 'ip', 'erro', 'http')} |
        {'ms_sessao': (r['t_sessao'] - r['t_aceite']) // 10**6 if r.get('t_sessao') else None,
         'ms_confirmado': (r['t_confirmado'] - r['t_aceite']) // 10**6 if r.get('t_confirmado') else None}
        for r in results]}, indent=1))


if __name__ == '__main__':
    main()
