#!/usr/bin/env python3
"""Campaign adapter for the kit queue (E1, E3, E4) on the SECON testbed.

Supervised local loop (OPERACAO.md): exclusive lock on the central node, persistent state in the
series folder, one attempt per queue row at a time:

  campanha.py proxima -> new attempt SERIE/ID/tNN -> reset the source -> warm-up with video ->
  predictions and t0 -> arm (keep | move) -> observe -> collect -> validate -> cool-down ->
  campanha.py fechar (only when data are valid and the reset was confirmed)

Usage (central, kit folder as cwd or --kit):
  adaptador.py --config ORCH_JSON --protocolo protocolo.json --kit KIT --serie dados/v1 \
               --referencia reference_lab.jsonl [--ensaio E3] [--max N] [--so-um ID]
Stop between attempts: touch SERIE/PARAR.

Arms
  keep (manter): the source keeps serving; no EAM deployment and no TI request at the destination.
  move (mudar): EAM registers the app (appId) and deploys the instances at the destination zone,
      then one TI per camera (CAMARA traffic-influence-devices). After TI active, the policy decides
      when the orchestrator concludes for that camera and removes the source:
        video  (E1, E3, E4): confirmed useful video at the destination instance (3 consecutive);
                             no confirmation -> the camera is reverted to the source
        dupla  (E4): TI active and EAM ready (double confirmation), no video check
        espera (E4): double confirmation plus the fixed wait frozen in the pilot
      The source instances are released only once every camera they served has concluded.
  E4 injections (test application only): antes = destination instances fail to start (no TI);
      parcial = only C1 moves, C2's operation fails at the SMF; apos_active = C2's destination
      receiver accepts video without processing it from the first packet until 45 s after its
      activation.

Files per attempt: manifest.json, eventos.jsonl, frames.csv, api.jsonl, avaliacao.jsonl, energia.csv,
qc.json (+ raw: frames_<cam>.csv, emit_<cam>.jsonl, af.jsonl, feeder.jsonl, predicoes.json, logs).
api.jsonl holds only what the decider may read (AF notifications, base and extended views, API
views of the facades) and the decisions with the message ids they used; avaliacao.jsonl is the
independent reference (replica logs, N6 history, counters, injections).
"""
import argparse
import copy
import csv
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import facades  # noqa: E402
import orch  # noqa: E402
from g1_analise import qos  # noqa: E402

ADAPTER_VERSION = 'secon-adaptador/1'
MANIFEST = {'name': 'secon_detector', 'version': '1', 'appProvider': 'secon_lab', 'packageType': 'CONTAINER',
            'operatingSystem': {'architecture': 'x86_64', 'family': 'UBUNTU', 'version': 'OS_VERSION_UBUNTU_2204_LTS',
                                'license': 'OS_LICENSE_TYPE_FREE'},
            'appRepo': {'type': 'PRIVATEREPO', 'imagePath': 'secon_app:dev'},
            'requiredResources': {'infraKind': 'dockerCompose', 'numCPU': 1, 'memory': 1024},
            'componentSpec': [{'componentName': 'detector', 'networkInterfaces': [
                {'interfaceId': 'video', 'protocol': 'TCP', 'port': 5000, 'visibilityType': 'VISIBILITY_EXTERNAL'}]}]}


def now():
    return time.time_ns()


def iso(ns):
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(ns / 1e9)) + f'.{(ns // 10**6) % 1000:03d}Z'


def sha_file(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def sleep_until(t_ns):
    d = (t_ns - now()) / 1e9
    if d > 0:
        time.sleep(d)


class Inviavel(Exception):
    pass


class Attempt:
    def __init__(self, cfg, proto, row, adir, ref, perfis):
        self.row = row
        self.proto = proto
        self.ref = ref
        self.perfis = perfis
        self.cfg = copy.deepcopy(cfg)
        spec = proto['carga'].get(row['carga'])
        n = spec.get('camaras') if isinstance(spec, dict) else spec
        if not n:
            raise Inviavel('carga H por definir no protocolo')
        self.n = int(n)
        self.all_cams = dict(self.cfg['cams'])
        self.cams = sorted(self.all_cams)[:self.n]
        self.src, self.dst = row['origem'], row['destino']
        k = int(proto['carga'].get('replicas_ativas_por_site_com_servico', 2))
        self.src_reps = [f'{self.src}{i + 1}' for i in range(min(k, self.n))]
        self.assign = {c: self.src_reps[i % len(self.src_reps)] for i, c in enumerate(self.cams)}
        for site in (self.src, self.dst):
            for i in range(k):
                self.cfg['replica_ports'].setdefault(f'{site}{i + 1}', [5001 + i, 6001 + i])
        self.cfg['initial'] = {c: [self.src, self.assign[c]] for c in self.cams}
        self.cfg['origem_replica'] = dict(self.assign)
        self.cfg['cams'] = {c: self.all_cams[c] for c in self.cams}   # chain subscriptions: load cameras
        self.f = facades.Facades(self.cfg, adir)
        self.run = self.f.run
        self.run.id = f"{row['id']}-{Path(adir).name}"[:48]
        self.dir = Path(adir)
        self.result = {}

    def ev(self, **kw):
        return self.run.event(emissor='adaptador', **kw)

    # ---------- reset ----------
    def reposicao(self, timeout=60):
        t = self.ev(fase='reposicao_inicio', origem=self.src, destino=self.dst, camaras=self.cams)['utc_ns']
        for site in (self.dst, self.src):
            code, r = self.run.agent(site, 'DELETE', '/all')
            self.ev(fase='reposicao_limpeza', site=site, http=code)
        # every camera's session on the source (idle cameras too: the same baseline in every arm)
        for cam in self.all_cams:
            supi = self.all_cams[cam]['supi']
            code, r = self.run.smf('PUT', f'/init-{cam}', {'supi': supi, 'dnn': 'internet', 'snssai': {'sst': 1},
                                                         'upf': self.cfg['sites'][self.src]['upf'], 'validitySec': 0})
        end = time.time() + timeout
        src_upf = self.cfg['sites'][self.src]['upf']
        sess = {}
        while time.time() < end:
            code, prefs = self.run.smf('GET')
            by = {p['supi']: p.get('session') for p in prefs or []}
            sess = {c: by.get(self.all_cams[c]['supi']) for c in self.all_cams}
            if all(s and s.get('operational') and s.get('upf') == src_upf for s in sess.values()):
                break
            time.sleep(0.5)
        for rid in sorted(set(self.assign.values())):
            self.run.ensure_replica(self.src, rid, *self.cfg['replica_ports'][rid])
        for cam in self.cams:
            s = sess.get(cam) or {}
            self.run.agent(self.src, 'PUT', f'/n6/cams/{cam}', {'ue_ip': s.get('ueIpv4'), 'replica': self.assign[cam]})
        st = self.run.snapshot('reposicao')
        n6s = st['sites'][self.src]['n6'].get('cams', {})
        n6d = st['sites'][self.dst]['n6'].get('cams', {})
        reps_d = st['sites'][self.dst]['replicas']
        checks = {
            'sessoes_na_origem': all(s and s.get('operational') and s.get('upf') == src_upf for s in sess.values()),
            'regras_origem': {c: (n6s.get(c) or {}).get('replica') for c in self.cams} == self.assign,
            'regras_destino_vazias': not n6d,
            'replicas_destino_vazias': not (reps_d if isinstance(reps_d, list) else (reps_d or {}).get('replicas')),
        }
        ok = all(checks.values())
        self.ev(fase='reposicao_fim', ok=ok, verificacoes=checks, ms=(now() - t) // 10**6,
                sessoes={c: (s or {}).get('ueIpv4') for c, s in sess.items()})
        return ok, checks

    # ---------- API views available to the decider ----------
    def views_loop(self, stop, out, period=5):
        """Periodic API views the decider may read, per interface of the row:
        eam -> EAM instances and TI resources; nfv_zona -> SOL005 NS per zone without the map to
        the instance; nfv_mapa -> SOL005 NS with the VNF->CAMARA instance map."""
        itf = self.row['interface']
        views = {'eam': (('eam', facades.EAM + '/appinstances'), ('ti', facades.TI + '/traffic-influences')),
                 'nfv_zona': (('sol005', facades.NSLCM + '/ns_instances'),),
                 'nfv_mapa': (('sol005', facades.NSLCM + '/ns_instances'),)}[itf]
        while not stop.is_set():
            t = now()
            for name, path in views:
                try:
                    code, obj, _ = self.f.route('GET', path, {}, None)
                except facades.ApiError as e:
                    code, obj = e.status, None
                if itf == 'nfv_zona' and isinstance(obj, list):
                    obj = [{**ns, 'vnfInstance': [{k: v for k, v in vi.items() if k != 'metadata'}
                                                  for vi in ns.get('vnfInstance', [])]} for ns in obj]
                out.append({'tipo': 'vista_api', 'interface': itf, 'origem': name, 'versao': self.f.declaration()['fachadas'][
                    'sol005' if name == 'sol005' else name]['apiVersion'], 't_observacao_ns': t, 't_rececao_ns': now(),
                    'direcao': 'fachada->decisor', 'http': code, 'campos': obj})
            stop.wait(period)

    # ---------- predictions at t0 ----------
    def predict(self, t0, api_msgs):
        p = self.perfis.get('sites', {})
        lvl = str(self.n)
        out = {'t_ns': t0, 'carga': self.n, 'fonte': self.perfis.get('fonte'), 'horizontes': {}}
        try:
            p_src_load, p_dst_load = p[self.src][lvl], p[self.dst][lvl]
            p_src_idle, p_dst_idle = p[self.src]['upf_sem_aplicacao'], p[self.dst]['upf_sem_aplicacao']
        except (KeyError, TypeError):
            out['abstencao'] = 'perfil local em falta'
            return out
        for T in self.proto['analise']['horizontes_s']:
            keep = (p_src_load + p_dst_idle) * T
            move = (p_src_idle + p_dst_load) * T
            out['horizontes'][str(T)] = {'E_manter_J': round(keep, 1), 'E_mudar_J': round(move, 1),
                                         'D_prev_J': round(keep - move, 1)}
        out['regra_menor_potencia'] = 'mudar' if p_dst_load + p_src_idle < p_src_load + p_dst_idle else 'manter'
        out['msg_ids_disponiveis'] = [m['msg_id'] for m in api_msgs if m.get('tipo') == 'notificacao'
                                      and m['t_rececao_ns'] <= t0]
        return out

    # ---------- arm: move ----------
    def policy(self, politica, injections):
        espera = self.proto['falhas'].get('espera_fixa_piloto_s')

        def after_active(tid, res):
            ti = self.f.tis[tid]
            cam = ti['_cam']
            t_act = now()
            self.result.setdefault('active', {})[cam] = t_act
            if cam in injections.get('apos_active', ()):
                self.inject_drop(ti['_dst'], ti['_replica'], cam, 45)
            if politica == 'video':
                conf = self.run.wait_confirm(cam, ti['_dst'], ti['_replica'], res['op'], res['t_pedido'])
                if conf['t_confirmado'] is None:
                    rev = self.run.revert(cam, ti['_src'], ti['_dst'], f'init-{cam}', res['op'])
                    self.f.set_ti(tid, 'error', 'revertida', reversao=rev)
                    self.conclude(cam, False, 'sem confirmacao de video; revertida')
                    return
            else:
                inst = self.f.instances.get(ti['appInstanceId']) or {}
                if inst.get('status') != 'ready':
                    self.conclude(cam, False, 'EAM nao ready')
                    return
                if politica == 'espera':
                    time.sleep(float(espera))
            if cam in injections.get('sem_remocao', ()):
                # pilot injection (adapter only): the confirmation of the source removal is lost
                t_r = self.ev(fase='injecao', tipo='sem_remocao', cam=cam)['utc_ns']
                rem = {'t_remocao': t_r, 'ok': False}
            else:
                rem = self.run.remove_source(cam, ti['_src'], ti['_dst'], res['op'])
            self.conclude(cam, rem['ok'], politica if rem['ok'] else 'remocao na origem nao confirmada',
                          t_remocao=rem['t_remocao'])

        def guarded(tid, res):
            try:
                after_active(tid, res)
            except Exception as e:  # noqa: BLE001
                cam = self.f.tis[tid]['_cam']
                self.conclude(cam, False, f'erro na politica: {e!r}'[:300])
        return guarded

    def conclude(self, cam, ok, motivo, **kw):
        self.result.setdefault('conclusao', {})[cam] = {'ok': ok, 't_ns': now(), 'motivo': motivo}
        self.ev(fase='conclusao_camara', cam=cam, ok=ok, motivo=motivo, **kw)

    def inject_drop(self, site, rid, cam, seconds):
        port_http = self.cfg['replica_ports'][rid][1]
        body = json.dumps({'mode': 'drop_cam', 'cam': cam, 'seconds': seconds}).encode()
        req = urllib.request.Request(f"http://{self.cfg['sites'][site]['upf']}:{port_http}/inject", data=body,
                                     method='POST', headers={'content-type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=2) as r:
                code = r.status
        except OSError as e:
            code = str(e)
        self.ev(fase='injecao', tipo='drop_cam', site=site, replica=rid, cam=cam, segundos=seconds, http=code)

    def move(self, politica, falha, timeout=90):
        inj = {}
        t = self.ev(fase='acao_mudar', politica=politica, falha=falha)['utc_ns']
        code, app, _ = self.f.route('POST', facades.EAM + '/apps', {}, MANIFEST)
        app_id = app['appId']
        if falha == 'antes':
            self.f.inject['instancia_falha'] = {self.dst}
            self.ev(fase='injecao', tipo='instancia_falha', site=self.dst)
        zid = self.f.zone_of_site(self.dst)
        insts = []
        for i in range(len(self.src_reps)):
            code, inst, _ = self.f.route('POST', facades.EAM + '/appinstances', {},
                                         {'name': f'det_{self.dst}{i + 1}', 'appId': app_id, 'edgeCloudZoneId': zid})
            insts.append(inst['appInstanceId'])
        end = time.time() + 30
        while time.time() < end and any(self.f.instances[i]['status'] == 'instantiating' for i in insts):
            time.sleep(0.1)
        states = {i: self.f.instances[i]['status'] for i in insts}
        self.ev(fase='eam_estado', instancias=states)
        if any(s != 'ready' for s in states.values()):
            for c in self.cams:
                self.conclude(c, False, 'instancias de destino nao ficaram ready; sem TI, origem mantida')
            return
        if falha == 'parcial':
            self.f.inject['ti_falha'] = {self.cams[1]}
            self.ev(fase='injecao', tipo='ti_falha', cam=self.cams[1])
        if falha == 'sem_remocao':
            inj['sem_remocao'] = {self.cams[1]}
        if falha == 'apos_active':
            inj['apos_active'] = {self.cams[1]}
            c2_inst = self.f.instances[insts[1 % len(insts)]]
            self.inject_drop(self.dst, c2_inst['_replica'], self.cams[1], 300)  # from the first packet
        self.f.after_active = self.policy(politica, inj)
        tis = {}
        for i, cam in enumerate(self.cams):
            body = {'apiConsumerId': 'secon_orch', 'appId': app_id, 'appInstanceId': insts[i % len(insts)],
                    'device': {'networkAccessIdentifier': f'{cam}@secon.testbed'}}
            code, ti, _ = self.f.route('POST', facades.TI + '/traffic-influence-devices', {}, body)
            tis[cam] = ti['trafficInfluenceID']
        end = time.time() + timeout
        while time.time() < end:
            done = all(c in self.result.get('conclusao', {}) or self.f.tis[tis[c]]['state'] == 'error'
                       for c in self.cams)
            if done:
                break
            time.sleep(0.2)
        for c in self.cams:
            if c not in self.result.get('conclusao', {}):
                self.conclude(c, False, f"TI {self.f.tis[tis[c]]['state']}")
        # release source instances no longer serving any camera at the source
        served = {self.assign[c] for c, r in self.result['conclusao'].items() if not r['ok']}
        for rid in self.src_reps:
            if rid not in served:
                code, r = self.run.agent(self.src, 'DELETE', f'/replicas/{rid}')
                self.ev(fase='origem_libertada', replica=rid, http=code)
        ok = all(r['ok'] for r in self.result['conclusao'].values())
        self.ev(fase='acao_fim', declarado_sucesso=ok, ms=(now() - t) // 10**6,
                tis={c: self.f.tis[tid]['state'] for c, tid in tis.items()})

    # ---------- attempt ----------
    def execute(self):
        row = self.row
        warm, obs, rest = float(row['aquecimento_s']), float(row['observacao_s']), float(row['reposicao_s'])
        rep_ok, rep_checks = self.reposicao()
        if not rep_ok:
            return self.close(rep_ok, rep_checks, None, None)
        lead = 3
        t_start = (now() // 10**9 + lead) * 10**9
        t0 = t_start + int(warm * 1e9)
        dur = warm + obs + 2
        api = []
        stop = threading.Event()
        self.run.chain_start(extra_after_s=self.cfg['chain'].get('tail_s', 50))
        self.run.chain_snapshot('antes')
        th = threading.Thread(target=self.views_loop, args=(stop, api), daemon=True)
        th.start()
        seed = int(row['seed_bloco'])
        for cam in self.cams:
            self.run.start_emitter(cam, t_start, dur, seed=seed)
        self.ev(fase='planeado', t_inicio_ns=t_start, t0_ns=t0, aquecimento_s=warm, observacao_s=obs)
        sleep_until(t0 - 500_000_000)
        api_now = api + self.af_messages(t0)
        pred = self.predict(t0, api_now)
        (self.dir / 'predicoes.json').write_text(json.dumps(pred, indent=1))
        api.append({'tipo': 'decisao', 't_ns': now(), 'acao': row['acao'], 'predicoes': pred,
                    'msg_ids': pred.get('msg_ids_disponiveis', [])})
        sleep_until(t0)
        self.ev(fase='t0', t0_ns=t0, acao=row['acao'])
        if row['acao'] == 'mudar':
            self.move(row['politica'], row['falha'])
        else:
            self.ev(fase='acao_manter')
        sleep_until(t0 + int(obs * 1e9) + 10**9)
        self.run.wait_emitters(timeout=30)
        self.run.chain_snapshot('depois')
        self.run.chain_stop()
        stop.set()
        th.join(timeout=10)
        t_end = now()
        self.run.collect(t_start - 10 * 10**9, t_end)
        self.run.logs(t_start, t_end)
        self.run.snapshot('depois')
        api_all = api + self.af_messages(None)
        api_all.sort(key=lambda m: m.get('t_rececao_ns') or m.get('t_ns') or 0)
        with open(self.dir / 'api.jsonl', 'w') as f:
            for m in api_all:
                f.write(json.dumps(m, separators=(',', ':')) + '\n')
        frames = self.merge_frames()
        res = self.close(rep_ok, rep_checks, (t_start, t0, t_end, obs), frames)
        ref = res.get('referencia') or {}
        lost = [c for c, v in ref.get('por_camara', {}).items() if not v['sustentado']]
        if row['acao'] == 'mudar' and lost:
            res['recuperacao'] = self.recover(lost)
            self.write_qc(res, None)
        self.ev(fase='arrefecimento', s=rest)
        time.sleep(rest)
        return res

    def recover(self, cams, timeout=60):
        """After the observation (kept apart from the policy's behaviour): recreate the source
        instance, bring the affected cameras back to the source, prove useful video there with a
        short emitter, and only then remove the destination rules of those cameras."""
        t = self.ev(fase='recuperacao_inicio', camaras=cams)['utc_ns']
        out = {}
        for cam in cams:
            rid = self.assign[cam]
            self.run.ensure_replica(self.src, rid, *self.cfg['replica_ports'][rid])
            op = f'{self.run.id}:recuperacao:{cam}'
            code, r = self.run.smf('PUT', f'/init-{cam}', {'supi': self.all_cams[cam]['supi'], 'dnn': 'internet',
                                                         'snssai': {'sst': 1}, 'validitySec': 0,
                                                         'upf': self.cfg['sites'][self.src]['upf']})
            end = time.time() + 30
            sess = None
            while time.time() < end:
                sess = self.run.session_of(cam)
                if sess and sess.get('operational') and sess.get('upf') == self.cfg['sites'][self.src]['upf']:
                    break
                time.sleep(0.2)
            self.run.agent(self.src, 'PUT', f'/n6/cams/{cam}', {'ue_ip': (sess or {}).get('ueIpv4'), 'replica': rid})
            # the recovery emitter writes (appending) to the same file names as the observation's:
            # set the observation files aside first, then put them back
            names = (f'frames_{cam}.csv', f'emit_{cam}.jsonl')
            for name in names:
                if (self.dir / name).exists():
                    (self.dir / name).rename(self.dir / f'{name}.observacao')
            t_req = now()
            self.run.emitters = {}
            self.run.start_emitter(cam, (now() // 10**9 + 1) * 10**9, 20, seed=0)
            conf = self.run.wait_confirm(cam, self.src, rid, op, t_req, 3, 30)
            self.run.wait_emitters(timeout=30)
            for name in names:
                if (self.dir / name).exists():
                    (self.dir / name).rename(self.dir / f'recuperacao_{name}')
                if (self.dir / f'{name}.observacao').exists():
                    (self.dir / f'{name}.observacao').rename(self.dir / name)
            ok = conf['t_confirmado'] is not None
            if ok:
                self.run.agent(self.dst, 'DELETE', f'/n6/cams/{cam}')
            out[cam] = {'ok': ok, **conf}
            self.ev(fase='recuperacao_camara', cam=cam, ok=ok, **conf)
        ok = all(v['ok'] for v in out.values())
        self.ev(fase='recuperacao_fim', ok=ok, ms=(now() - t) // 10**6)
        return {'ok': ok, 'por_camara': out}

    def af_messages(self, until_ns):
        out = []
        p = self.dir / 'af.jsonl'
        if not p.exists():
            return out
        supi_cam = {v['supi']: c for c, v in self.all_cams.items()}
        for line in open(p):
            try:
                j = json.loads(line)
            except ValueError:
                continue
            if until_ns and j['utc_ns'] > until_ns:
                continue
            b = j.get('body') or {}
            for k, r in enumerate(b.get('reports', [])):
                mid = hashlib.sha1(f"{j['utc_ns']}:{b.get('subscription')}:{k}".encode()).hexdigest()[:16]
                meta = r.get('x-energyMeta') or {}
                base = {'tipo': 'notificacao', 'origem': 'nef', 'versao': 'TS29.122-subset/nef-min',
                        'direcao': 'nef->af', 'msg_id': mid, 'cam': supi_cam.get(b.get('supi'), 'desconhecida'),
                        't_observacao': meta.get('windowEnd') or r.get('timeStamp'), 't_rececao_ns': j['utc_ns']}
                out.append({**base, 'vista': 'base', 'campos': {'event': r.get('event'), 'timeStamp': r.get('timeStamp'),
                                                                 'energyInfoData': r.get('energyInfoData')}})
                if meta:
                    out.append({**base, 'vista': 'estendida', 'campos': {'x-energyMeta': meta}})
        return out

    def merge_frames(self):
        rows = {}
        with open(self.dir / 'frames.csv', 'w', newline='') as out:
            w = csv.writer(out)
            w.writerow(['cam', 'seq', 'previsto_ns', 'resultado_ns', 'instancia', 'valido', 'idx', 'enviado_ns', 'nota'])
            for cam in self.cams:
                p = self.dir / f'frames_{cam}.csv'
                rr = list(csv.DictReader(open(p))) if p.exists() else []
                rows[cam] = rr
                for r in rr:
                    ok = bool(r['resultado_ns']) and r['digest'] == self.ref.get(int(r['idx']))
                    w.writerow([cam, r['seq'], r['previsto_ns'], r['resultado_ns'], r['instancia'],
                                'true' if ok else 'false', r['idx'], r['enviado_ns'], r['nota']])
        return rows

    def close(self, rep_ok, rep_checks, times, frames):
        row = self.row
        razoes = []
        qc = {'reposicao_ok': bool(rep_ok), 'reposicao': rep_checks}
        valid = bool(rep_ok)
        if times is None:
            qc.update(dados_validos=False, desfecho='inconclusivo', razoes=['reposicao falhou'])
            self.write_qc(qc, None)
            return qc
        t_start, t0, t_end, obs = times
        t_obs_end = t0 + int(obs * 1e9)
        fps = int(self.proto['carga'].get('fps_planeados', 5))
        # frames: one line per planned emission
        cob = {}
        for cam, rr in frames.items():
            planned = int((float(row['aquecimento_s']) + float(row['observacao_s']) + 2) * fps)
            cob[cam] = round(len(rr) / planned, 4) if planned else 0
            if len(rr) < 0.99 * planned:
                valid = False
                razoes.append(f'frames incompletos {cam}: {len(rr)}/{planned}')
        # energy: both outlets, no gap above two nominal periods in [t0, t0+obs)
        en = {'17': [], '21': []}
        with open(self.dir / 'energia.csv') as f:
            for r in csv.DictReader(f):
                if r['qualidade'] == 'ok' and r['outlet'] in en:
                    en[r['outlet']].append(int(r['utc_ns']))
        gaps = {}
        for o, ts in en.items():
            ts = sorted(ts)
            d = [(b - a) / 1e9 for a, b in zip(ts, ts[1:])]
            nominal = sorted(d)[len(d) // 2] if d else None
            inside = [t for t in ts if t0 - 10**10 <= t <= t_obs_end + 10**10]
            dd = [(b - a) / 1e9 for a, b in zip(inside, inside[1:])]
            cover = bool(inside) and inside[0] <= t0 and inside[-1] >= t_obs_end
            gaps[o] = {'periodo_s': nominal, 'maior_lacuna_s': max(dd) if dd else None, 'cobre': cover}
            if row['ensaio'] == 'E3' and (not cover or not nominal or (dd and max(dd) > 2 * nominal)):
                valid = False
                razoes.append(f'energia outlet {o}: lacuna ou cobertura incompleta')
        n_notif = sum(1 for _ in open(self.dir / 'af.jsonl')) if (self.dir / 'af.jsonl').exists() else 0
        if row['ensaio'] in ('E1', 'E3') and n_notif == 0:
            valid = False
            razoes.append('sem notificacoes na AF')
        # QoS in [t0, t0+obs) (+0.5 s tolerance at the end for frames sent before T)
        q = {cam: qos(rr, self.ref, t0, t_obs_end) for cam, rr in frames.items()}
        qos_ok = all(v['passa'] for v in q.values())
        concl = self.result.get('conclusao', {})
        declared_ok = row['acao'] == 'manter' or (concl and all(r['ok'] for r in concl.values()))
        ref_ok = self.independent_check(frames, t0, t_obs_end) if row['acao'] == 'mudar' else None
        if not valid:
            desfecho = 'inconclusivo'
        elif row['ensaio'] == 'E4':
            false_concl = bool(declared_ok) and ref_ok is not None and not ref_ok['todas_sustentadas_destino']
            qc['conclusao_falsa'] = false_concl
            desfecho = 'falha' if false_concl else 'sucesso'
        else:
            desfecho = 'sucesso' if (declared_ok and qos_ok) else 'falha'
            if not qos_ok:
                razoes.append('QoS nao cumprida')
            if not declared_ok:
                razoes.append('acao nao concluida')
        qc.update(dados_validos=valid, desfecho=desfecho, razoes=razoes, qos=q, qos_ok=qos_ok,
                  conclusao_orquestrador=concl, declarado_sucesso=bool(declared_ok), referencia=ref_ok,
                  cobertura={'frames': cob, 'energia': gaps, 'notificacoes_af': n_notif})
        self.write_qc(qc, times)
        return qc

    def independent_check(self, frames, t0, t_end):
        """From the frames alone (independent of the orchestrator): for each camera, the last
        instance that produced useful results and whether useful results were sustained (no gap
        above 5 s) from the orchestrator's conclusion to the end of the observation."""
        out = {}
        concl = self.result.get('conclusao', {})
        for cam, rr in frames.items():
            useful = sorted((int(r['resultado_ns']), r['instancia']) for r in rr
                            if r['resultado_ns'] and r['digest'] == self.ref.get(int(r['idx']))
                            and (int(r['resultado_ns']) - int(r['previsto_ns'])) / 1e6 <= 500)
            tc = min((concl.get(cam) or {}).get('t_ns') or t0, t_end)
            after = [t for t, _ in useful if t >= tc]
            edges = [tc] + after + [t_end]
            gap = max(b - a for a, b in zip(edges, edges[1:])) / 1e9
            last_inst = useful[-1][1] if useful else None
            out[cam] = {'ultima_instancia': last_inst, 'intervalo_max_apos_conclusao_s': round(gap, 2),
                        'sustentado': gap <= 5.0,
                        'no_destino': bool(last_inst) and last_inst.startswith(f'{self.dst}')}
        return {'por_camara': out,
                'todas_sustentadas_destino': all(v['sustentado'] and v['no_destino'] for v in out.values())}

    def write_qc(self, qc, times):
        (self.dir / 'qc.json').write_text(json.dumps(qc, indent=1, default=str))


def git_rev(path):
    try:
        return subprocess.run(['git', '-C', path, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip() or None
    except OSError:
        return None


def campanha(kit, *args):
    p = subprocess.run([sys.executable, str(Path(kit) / 'campanha.py'), *args], capture_output=True, text=True,
                       cwd=kit)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--config', required=True)
    ap.add_argument('--protocolo', required=True)
    ap.add_argument('--kit', required=True)
    ap.add_argument('--serie', required=True, help='series folder, relative to the kit (dados/v1)')
    ap.add_argument('--referencia', required=True)
    ap.add_argument('--perfis', help='E0 power profiles (perfis.json) for the frozen predictions')
    ap.add_argument('--ensaio', choices=['E1', 'E3', 'E4'])
    ap.add_argument('--max', type=int, default=0, help='attempts to run (0 = until the queue ends)')
    ap.add_argument('--tentativas-max', type=int, default=3)
    ap.add_argument('--piloto', help='CSV with the queue columns: pilot rows, run in order, outside the kit queue '
                                     '(no campanha.py calls; kept in their own series folder)')
    a = ap.parse_args()
    kit = Path(a.kit).resolve()
    serie = (kit / a.serie).resolve()
    serie.mkdir(parents=True, exist_ok=True)
    lock = open(serie / '.lock', 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit('outro executor ativo nesta serie')
    cfg = json.load(open(a.config))
    cfg['_path'] = str(Path(a.config).resolve())
    proto = json.load(open(a.protocolo))
    ref = {j['idx']: j['digest'] for j in map(json.loads, open(a.referencia))}
    perfis = json.load(open(a.perfis)) if a.perfis else {}
    diary = open(serie / 'diario.jsonl', 'a', buffering=1)

    def note(**kw):
        diary.write(json.dumps({'utc': iso(now()), **kw}, ensure_ascii=False) + '\n')

    cfg_sha = hashlib.sha256((json.dumps(cfg, sort_keys=True) + json.dumps(proto, sort_keys=True)).encode()).hexdigest()
    done = 0
    failed_resets = 0
    while not a.max or done < a.max:
        if (serie / 'PARAR').exists():
            note(fase='parado', motivo='PARAR')
            break
        if a.piloto:
            rows = list(csv.DictReader(open(a.piloto)))
            closed = {p.parent.parent.name for p in serie.glob('*/*/qc.json')
                      if json.loads(p.read_text()).get('dados_validos')}
            row = next((r for r in rows if r['id'] not in closed), None)
        else:
            args = ['proxima', '--serie', str(serie)] + (['--ensaio', a.ensaio] if a.ensaio else [])
            rc, out, err = campanha(kit, *args)
            if rc != 0:
                note(fase='erro_fila', erro=err[-500:])
                break
            row = json.loads(out) if out else None
        if row is None:
            note(fase='fila_terminada')
            break
        prev = sorted(p.name for p in (serie / row['id']).glob('t*')) if (serie / row['id']).exists() else []
        if len(prev) >= a.tentativas_max:
            note(fase='tentativas_esgotadas', id=row['id'], tentativas=prev, proximo='analise independente')
            break
        tname = f't{len(prev) + 1:02d}'
        adir = serie / row['id'] / tname
        (serie / row['id']).mkdir(parents=True, exist_ok=True)
        note(fase='inicio', id=row['id'], tentativa=tname)
        try:
            import relogios
            clocks = relogios.medir(cfg, 10)
        except Exception as e:  # noqa: BLE001
            clocks = {'erro': repr(e)[:200]}
        t_begin = now()
        try:
            att = Attempt(cfg, proto, row, adir, ref, perfis)
            qc = att.execute()
        except Inviavel as e:
            adir.mkdir(parents=True, exist_ok=True)
            qc = {'dados_validos': False, 'reposicao_ok': False, 'desfecho': 'inviavel', 'razoes': [str(e)]}
            (adir / 'qc.json').write_text(json.dumps(qc, indent=1))
            note(fase='inviavel', id=row['id'], motivo=str(e))
            break
        except Exception as e:  # noqa: BLE001
            adir.mkdir(parents=True, exist_ok=True)
            import traceback
            (adir / 'erro.txt').write_text(traceback.format_exc())
            note(fase='erro', id=row['id'], tentativa=tname, erro=repr(e)[:500])
            failed_resets += 1
            if failed_resets >= 2:
                note(fase='interrompido', motivo='dois erros/reposicoes falhadas seguidas')
                break
            continue
        man = {'run_id': row['id'], 'tentativa': tname,
               'commit_docker': proto['versoes_observadas'].get('commit_docker'),
               'commit_core': proto['versoes_observadas'].get('commit_core'),
               'imagens': proto['versoes_observadas'].get('imagens'),
               'perfil': f"{row['carga']}:{att.n}cam:{proto['carga'].get('fps_planeados', 5)}fps",
               'video_sha256': proto['carga'].get('video_sha256'),
               't0_utc': iso(t_begin), 'fim_utc': iso(now()), 'config_sha256': cfg_sha, 'fila': row,
               'fachadas': att.f.declaration()['fachadas'], 'adaptador': ADAPTER_VERSION, 'semente': row['seed_bloco'],
               'modelo_sha256': proto['carga'].get('modelo_sha256'),
               'reposicao': 'DELETE /all nas duas edges; sessoes de todas as camaras na origem; replicas e regras N6 na origem',
               'camaras': att.cams, 'atribuicao_replicas': att.assign, 'relogios': clocks}
        ev = [json.loads(l) for l in open(adir / 'eventos.jsonl')]
        t0 = next((e['t0_ns'] for e in ev if e.get('fase') == 't0'), None)
        if t0:
            man['t0_utc'] = iso(t0)
        (adir / 'manifest.json').write_text(json.dumps(man, indent=1, default=str))
        if not qc.get('reposicao_ok'):
            failed_resets += 1
        else:
            failed_resets = 0
        if a.piloto:
            note(fase='piloto_fim', id=row['id'], tentativa=tname, desfecho=qc.get('desfecho'),
                 validos=qc.get('dados_validos'), razoes=qc.get('razoes'))
        elif qc.get('dados_validos') and qc.get('reposicao_ok'):
            rc, out, err = campanha(kit, 'fechar', row['id'], '--serie', str(serie), '--pasta', str(adir))
            note(fase='fechada' if rc == 0 else 'fecho_recusado', id=row['id'], tentativa=tname,
                 desfecho=qc.get('desfecho'), erro=err[-300:] if rc else None)
            if rc != 0:
                break
        else:
            note(fase='tentativa_invalida', id=row['id'], tentativa=tname, razoes=qc.get('razoes'),
                 proximo='nova tentativa com reposicao confirmada')
        if failed_resets >= 2:
            note(fase='interrompido', motivo='duas reposicoes falhadas seguidas')
            break
        if qc.get('recuperacao') and not qc['recuperacao'].get('ok'):
            note(fase='interrompido', id=row['id'], motivo='recuperacao incompleta; recursos conservados',
                 proximo='analise independente')
            break
        done += 1


if __name__ == '__main__':
    main()
