#!/usr/bin/env python3
"""E2 C/D through an isolated EIF/NEF circuit (lab/e2.compose.yaml), synthetic data only.

For each configuration (reference: collector traffic_share + EIF without provenance; corrected:
collector site_traffic_share + EIF with provenance) and each scenario, for --duracao seconds:
  traffic: 100 000 bytes per second for one synthetic UE (1 000 000 bytes per 10 s window)
  C: 8 J per second only in the first half of every 10 s (40 J in 5 s of each 10 s window)
  D: 0.13 J per second all the time (1.3 J per 10 s window)
  B: the subscribed camera at site A and another camera at site B, same traffic; both outlets
     measured at 10 J/s (100 J per 10 s window each). Correct answer for the camera: 100 J.
The EIF windows are not aligned with the 10 s pattern; every 10 s window holds exactly 5 s of
C's energy (half coverage) and exactly 1.3 J of D's.

Evidence kept apart (OUT/<config>_<scenario>/):
  coletor_pedidos.jsonl  samples sent to the collector (request and response)
  coletor_atribuicoes.json  the collector's own attribution records (raw answers to the EIF)
  nef.jsonl              EIF output as received by the NEF (hop eif->nef) and delivery (nef->af)
  af.jsonl               what the AF received
and OUT/e2_circuito.json with what reached each consumer per configuration and scenario.

Usage (central, repo root as cwd): e2_circuito.py OUT_DIR [--duracao 70]
"""
import argparse
import json
import os
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
COMPOSE = str(HERE.parent / 'lab' / 'e2.compose.yaml')
COLL = 'http://127.0.0.1:8089'
NEF = 'http://127.0.0.1:7798'
AF_BIND, AF_PORT = '172.23.0.1', 7096
# E2_DELAY: the EIF asks the collector this long after each window ends (the lab uses 25 s), so the
# last 1 s samples of the window are already stored; with 0 the window always looks ~94 % covered.
CONFIGS = {'referencia': {'E2_MODE': 'traffic_share', 'E2_META': '0', 'E2_DELAY': '5'},
           'referencia_com_meta': {'E2_MODE': 'traffic_share', 'E2_META': '1', 'E2_DELAY': '5'},
           'por_site': {'E2_MODE': 'site_traffic_share', 'E2_META': '1', 'E2_DELAY': '5'}}
SUPI = {'C': 'imsi-999990000000001', 'D': 'imsi-999990000000002', 'B': 'imsi-999990000000003',
        'B_outro': 'imsi-999990000000004'}


def iso(t):
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(t)) + f'.{int(t * 1000) % 1000:03d}Z'


def http(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={'content-type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            txt = r.read()
            return r.status, json.loads(txt) if txt else None
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors='replace')[:500]
    except OSError as e:
        return None, str(e)


def compose(env, *args):
    return subprocess.run(['docker', 'compose', '-f', COMPOSE, *args], env={**os.environ, **env},
                          capture_output=True, text=True)


def wait_up(timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        c, _ = http('GET', COLL + '/health')
        if c == 200:
            return True
        time.sleep(1)
    return False


def feed(scenario, site_mode, stop, log):
    t = int(time.time())
    while not stop.is_set():
        nxt = t + 1
        while time.time() < nxt + 0.2:
            if stop.wait(0.05):
                return
        posts = []
        if scenario == 'B':
            # control B: camera B at site A, another camera at site B, both sites measured (10 J/s each)
            for supi, site in ((SUPI['B'], 'A'), (SUPI['B_outro'], 'B')):
                tr = {'supi': supi, 'timestamp': iso(nxt), 'tx_bytes': 100_000, 'rx_bytes': 0,
                      'dnn': 'internet', 'snssai': '1', 'source': 'manual'}
                if site_mode:
                    tr.update(site=site, window_start=iso(t), window_end=iso(nxt))
                posts.append(('traffic', '/samples/traffic', tr))
            for outlet, site in (('17', 'A'), ('21', 'B')):
                posts.append(('energy', '/energy-sources/samples',
                              {'source': 'external_wattmeter', 'metric': 'measured_energy', 'unit': 'joules',
                               'window_start': iso(t), 'window_end': iso(nxt), 'value': 10.0,
                               'metadata': {'outlet': outlet, 'site': site, 'sintetico': True}}))
        else:
            tr = {'supi': SUPI[scenario], 'timestamp': iso(nxt), 'tx_bytes': 100_000, 'rx_bytes': 0,
                  'dnn': 'internet', 'snssai': '1', 'source': 'manual'}
            if site_mode:
                tr.update(site='A', window_start=iso(t), window_end=iso(nxt))
            # the same samples go to every configuration (site fields are ignored by traffic_share)
            posts.append(('traffic', '/samples/traffic', tr))
            value = 0.13 if scenario == 'D' else (8.0 if t % 10 < 5 else None)
            if value is not None:
                posts.append(('energy', '/energy-sources/samples',
                              {'source': 'external_wattmeter', 'metric': 'measured_energy', 'unit': 'joules',
                               'window_start': iso(t), 'window_end': iso(nxt), 'value': value,
                               'metadata': {'outlet': '17', 'site': 'A', 'sintetico': True}}))
        for kind, path, body in posts:
            c, r = http('POST', COLL + path, body)
            log.write(json.dumps({'pedido': kind, 'corpo': body, 'http': c, 'resposta': r}) + '\n')
        t = nxt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('out')
    ap.add_argument('--duracao', type=float, default=70)
    ap.add_argument('--cenarios', default='C,D,B')
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    summary = {'dados': 'sinteticos (E2), circuito isolado', 'resultados': {}}
    for cname, env in CONFIGS.items():
        data_dir = out / f'nef_{cname}'
        data_dir.mkdir(exist_ok=True)
        env = {**env, 'E2_DATA': str(data_dir.resolve())}
        compose(env, 'down', '-t', '2')
        r = compose(env, 'up', '-d')
        if r.returncode or not wait_up():
            summary['resultados'][cname] = {'erro': r.stderr[-500:]}
            continue
        time.sleep(15)      # EIF init waits 10 s, then registers at the NRF
        for sc in a.cenarios.split(','):
            d = out / f'{cname}_{sc}'
            d.mkdir(exist_ok=True)
            af = subprocess.Popen(['python3', str(HERE / 'af.py'), '--bind', AF_BIND, '--port', str(AF_PORT),
                                   '--log', str(d / 'af.jsonl')], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            stop = threading.Event()
            log = open(d / 'coletor_pedidos.jsonl', 'w', buffering=1)
            th = threading.Thread(target=feed, args=(sc, env['E2_MODE'] == 'site_traffic_share', stop, log), daemon=True)
            th.start()
            time.sleep(12)
            body = {'notificationDestination': f'http://{AF_BIND}:{AF_PORT}/af/v1/energy', 'supi': SUPI[sc],
                    'dnn': 'internet', 'snssai': {'sst': 1}, 'event': 'PDU_SESSION_ENERGY', 'repPeriod': 10,
                    'propagateMeta': env['E2_META'] == '1'}
            c, sub = http('POST', NEF + '/3gpp-energy/v1/e2-af/subscriptions', body)
            time.sleep(a.duracao)
            if isinstance(sub, dict) and sub.get('id'):
                http('DELETE', NEF + f"/3gpp-energy/v1/e2-af/subscriptions/{sub['id']}")
            stop.set()
            th.join(timeout=5)
            c2, attrs = http('GET', COLL + '/energy-sources/attributions?limit=100')
            (d / 'coletor_atribuicoes.json').write_text(json.dumps(attrs, indent=1, default=str))
            af.terminate()
            af.wait(timeout=5)
            got = []
            for line in open(d / 'af.jsonl') if (d / 'af.jsonl').exists() else []:
                j = json.loads(line)
                for rep in (j.get('body') or {}).get('reports', []):
                    meta = rep.get('x-energyMeta') or {}
                    got.append({'energia_J': (rep.get('energyInfoData') or {}).get('energy'),
                                'subscSetId_visivel': 'subscSetId' in rep,
                                'fonte': meta.get('source'), 'abstencao': meta.get('abstained'),
                                'razao': meta.get('reason'),
                                'estimativa': [p.get('estimate') for p in meta.get('parts', []) if p.get('estimate')]})
            summary['resultados'].setdefault(cname, {})[sc] = {'subscricao_http': c, 'notificacoes': got}
            log.close()
        nef_log = data_dir / 'nef.jsonl'
        if nef_log.exists():
            (out / f'{cname}_nef.jsonl').write_text(nef_log.read_text())
        compose(env, 'down', '-t', '2')
    res = summary['resultados']

    def vals(c, s):
        return [(g['energia_J'], g['fonte']) for g in res.get(c, {}).get(s, {}).get('notificacoes', [])[1:]]
    summary['comparacao'] = {
        'referencia_C': vals('referencia', 'C'), 'referencia_D': vals('referencia', 'D'),
        'por_site_C': vals('por_site', 'C'), 'por_site_D': vals('por_site', 'D'),
        'referencia_B': vals('referencia', 'B'), 'por_site_B': vals('por_site', 'B')}
    rc, rd = summary['comparacao']['referencia_C'], summary['comparacao']['referencia_D']
    summary['referencia_AF_nao_distingue_C_de_D'] = bool(rc and rd) and {round(x[0] or -1, 3) for x in rc} == {
        round(x[0] or -1, 3) for x in rd}
    for c in ('referencia', 'por_site'):
        b = [x[0] for x in summary['comparacao'][f'{c}_B'] if x[0] is not None]
        summary[f'{c}_B_camara_recebe_100J'] = bool(b) and all(abs(x - 100) < 1 for x in b)
    pc = res.get('por_site', {}).get('C', {}).get('notificacoes', [])[1:]
    summary['por_site_C_sem_energia_e_marcado'] = bool(pc) and all(g['energia_J'] is None and g['abstencao'] for g in pc)
    (out / 'e2_circuito.json').write_text(json.dumps(summary, indent=1, default=str))
    print(json.dumps({k: v for k, v in summary.items() if k != 'resultados'}, indent=1, default=str))


if __name__ == '__main__':
    main()
