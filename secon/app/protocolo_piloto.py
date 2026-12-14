#!/usr/bin/env python3
"""Freeze protocolo.json from the kit template, E0/G2 and the pilot (before the campaign).

Usage (central):
  protocolo_piloto.py --modelo KIT/protocolo.modelo.json --out KIT/protocolo.json \
      --perfis perfis.json --g2 g2.json --piloto PILOT_SERIES_DIR --config ORCH_JSON \
      --video VIDEO_DIR --commit-docker SHA --commit-core SHA [--h N]

Rules applied (OPERACAO.md §3):
  margin per condition and horizon = 1 % of the pilot's mean keep energy (E17+E21 over [t0, t0+T)),
      with 0.5 % and 2 % kept for sensitivity;
  fixed wait (E4 'espera') = largest non-negative delay, over the pilot's normal moves, between the
      double confirmation (TI active of every camera) and the verification of every camera (video);
  stable band = 10 s power windows; width from the E0 spread of the destination at the same load;
  H = largest level of 3..5 within capacity in both sites in E0 (None if none);
  G2 transition: no calibrated independent pulse reference available -> marked unavailable.
Nothing is filled when its evidence is missing: the field stays null and is listed in 'pendentes'.
"""
import argparse
import csv
import hashlib
import json
import statistics as st
import subprocess
import time
from pathlib import Path


def trapezoid(samples, a, b):
    s = sorted((t, w) for t, w in samples if a - 10e9 <= t <= b + 10e9)
    if len(s) < 2 or s[0][0] > a or s[-1][0] < b:
        return None

    def at(t):
        for (t1, w1), (t2, w2) in zip(s, s[1:]):
            if t1 <= t <= t2:
                return w1 + (w2 - w1) * (t - t1) / (t2 - t1) if t2 > t1 else w1
    pts = [(a, at(a))] + [(t, w) for t, w in s if a < t < b] + [(b, at(b))]
    return sum((t2 - t1) / 1e9 * (w1 + w2) / 2 for (t1, w1), (t2, w2) in zip(pts, pts[1:]))


def energy_pair(adir, t0, T):
    per = {'17': [], '21': []}
    for r in csv.DictReader(open(adir / 'energia.csv')):
        if r['qualidade'] == 'ok' and r['outlet'] in per:
            per[r['outlet']].append((int(r['utc_ns']), float(r['valor'])))
    e = [trapezoid(v, t0, t0 + int(T * 1e9)) for v in per.values()]
    return None if None in e else sum(e)


def video_sha(d):
    h = hashlib.sha256()
    for f in sorted(Path(d).rglob('*')):
        if f.is_file():
            h.update(f.name.encode())
            h.update(f.read_bytes())
    return h.hexdigest()


def image_ids(cfg):
    out = {}
    for name in ('secon_app:dev', 'docker_open5gs:secon', 'secon_nef:dev', 'secon_collector:dev'):
        r = subprocess.run(['docker', 'image', 'inspect', '-f', '{{.Id}}', name], capture_output=True, text=True)
        out[f'central:{name}'] = r.stdout.strip() or None
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--modelo', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--perfis', required=True)
    ap.add_argument('--g2', required=True)
    ap.add_argument('--piloto', required=True)
    ap.add_argument('--config', required=True)
    ap.add_argument('--video', required=True)
    ap.add_argument('--commit-docker', required=True)
    ap.add_argument('--commit-core', required=True)
    ap.add_argument('--h', type=int, help='override H (only with a documented reason)')
    a = ap.parse_args()
    p = json.load(open(a.modelo))
    cfg = json.load(open(a.config))
    perfis = json.load(open(a.perfis))
    g2 = json.load(open(a.g2))
    pend = []
    p['modelo'] = False
    p['congelado_utc'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    # MQTT (P1 + G2)
    periods = [ch['periodo_nominal_s'] for r in g2['runs'].values() for ch in r['canais'].values()
               if ch.get('periodo_nominal_s')]
    p['mqtt'].update(mapeamento_verificado={str(v): k for k, v in cfg['outlets'].items()}, unidade='W',
                     tipo_leitura='activePower instantanea publicada pela PDU; integrada por trapezio com o '
                                  'instante de rececao', periodo_s=round(st.median(periods), 2) if periods else None)
    # load
    h = a.h if a.h else perfis.get('H_proposto')
    p['carga']['H'] = {'camaras': h} if h else None
    if not h:
        pend.append('carga.H: nenhum nivel 3..5 dentro da capacidade nos dois sites')
    p['carga']['video_sha256'] = video_sha(a.video)
    ids = image_ids(cfg)
    p['carga']['modelo_sha256'] = ids.get('central:secon_app:dev')
    p['evento'].update(dnn='internet', snssai={'sst': 1}, janela_s_efetiva=cfg['chain'].get('window_s', 10))
    # pilot
    pil = Path(a.piloto)
    keep = {}
    waits = []
    clock_err = []
    for adir in sorted(pil.glob('*/t*')):
        qc_p, man_p = adir / 'qc.json', adir / 'manifest.json'
        if not qc_p.exists() or not man_p.exists():
            continue
        qc, man = json.load(open(qc_p)), json.load(open(man_p))
        if not qc.get('dados_validos'):
            continue
        row = man['fila']
        if (man.get('relogios') or {}).get('max_erro_ms') is not None:
            clock_err.append(man['relogios']['max_erro_ms'])
        ev = [json.loads(l) for l in open(adir / 'eventos.jsonl')]
        t0 = next((e['t0_ns'] for e in ev if e.get('fase') == 't0'), None)
        if row['ensaio'] == 'E3' and row['acao'] == 'manter' and t0:
            for T in p['analise']['horizontes_s']:
                e = energy_pair(adir, t0, T)
                if e is not None:
                    keep.setdefault(f"{row['origem']}{row['destino']}-{row['carga']}", {}).setdefault(str(T), []).append(e)
        if row['acao'] == 'mudar' and row['falha'] == 'normal' and row['politica'] == 'video':
            act = [e['utc_ns'] for e in ev if e.get('fase') == 'ti_active']
            conf = [e['utc_ns'] for e in ev if e.get('fase') == 'conclusao_camara' and e.get('ok')]
            if act and conf and len(conf) == len(man.get('camaras', [])):
                waits.append(max(0, (max(conf) - max(act)) / 1e9))
    if keep:
        p['analise']['margem_j_por_condicao'] = {
            c: {T: {'1%': round(0.01 * st.mean(v), 1), '0.5%': round(0.005 * st.mean(v), 1),
                    '2%': round(0.02 * st.mean(v), 1), 'E_manter_media_J': round(st.mean(v), 1), 'n': len(v)}
                for T, v in d.items()} for c, d in keep.items()}
    else:
        pend.append('analise.margem_j_por_condicao: sem bracos manter validos no piloto')
    if waits:
        p['falhas']['espera_fixa_piloto_s'] = round(max(waits), 2)
        p['falhas']['espera_fixa_amostras_s'] = [round(w, 2) for w in waits]
    else:
        pend.append('falhas.espera_fixa_piloto_s: sem mudancas normais validas com politica video')
    # stable band from E0 spread at each load (10 s windows)
    disp = perfis.get('dispersao', {})
    band = {}
    for site, lv in disp.items():
        for k, v in lv.items():
            band.setdefault(site, {})[k] = round(max(2.0, 2 * v.get('dp_entre_series_w', 0)), 2)
    p['analise']['banda_estavel_W'] = band or None
    p['analise']['janela_estavel_s'] = 10
    p['analise']['g2_horizontes_validos'] = [int(T) for T, v in g2.get('agregado', {}).items() if v.get('n')]
    p['analise']['g2_transicao_individual'] = False
    p['analise']['g2_nota'] = ('sem referencia independente calibrada para pulsos de energia conhecida; '
                               'a transicao individual fica por resolver; mantem-se a comparacao de horizontes')
    p['analise']['id_treino'] = perfis.get('fonte')
    if clock_err:
        p['analise']['max_erro_relogios_ms'] = max(clock_err)
    if p['analise'].get('max_erro_relogios_ms') is None:
        pend.append('analise.max_erro_relogios_ms: medir desvios dos relogios das tres maquinas')
    p['versoes_observadas'].update(commit_docker=a.commit_docker, commit_core=a.commit_core, imagens=ids,
                                   adaptador='secon-adaptador/1', revisao_analise=a.commit_docker)
    p['pendentes'] = pend
    json.dump(p, open(a.out, 'w'), indent=1)
    print(json.dumps({'pendentes': pend, 'H': p['carga']['H'], 'espera': p['falhas']['espera_fixa_piloto_s'],
                      'margens': p['analise']['margem_j_por_condicao']}, indent=1))


if __name__ == '__main__':
    main()
