#!/usr/bin/env python3
"""E3 analysis over a series folder (closed attempts only, as recorded by campanha.py fechar).

Per attempt: E_action(T) = E17[t0, t0+T) + E21[t0, t0+T) (trapezoid over the instantaneous power
samples with linear interpolation at the bounds; windows with a gap above two nominal periods or
without support at a bound are rejected, never zero-filled), QoS per camera in [t0, t0+T) by planned
send time (results of frames planned before T are counted even if they arrive up to 0.5 s later).
Per block (keep/move pair): D(T) = E_keep(T) - E_move(T) (D > 0 favours moving).
Per condition (direction x load) and horizon: mean D, 95 % CI by resampling blocks (10 000,
seed from the protocol), decision against the margin of the condition:
  CI > +margin -> mudar ; CI < -margin -> manter ; CI inside [-margin, +margin] -> empate ;
  otherwise inconclusivo. Admissibility: an action must meet QoS in every technically valid
  repetition; if only one does, that one; if none, inviavel.
Primary comparison: T = 900 s. Frames, cameras and horizons of one run are not replicas.

Usage: e3_analise.py SERIE_DIR PROTOCOLO_JSON REFERENCE_JSONL OUT_DIR
Writes OUT_DIR/r4_pares.csv, OUT_DIR/r4_condicoes.json.
"""
import csv
import json
import random
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from g1_analise import qos  # noqa: E402


def load_power(adir):
    per = {'17': [], '21': []}
    for r in csv.DictReader(open(adir / 'energia.csv')):
        if r['qualidade'] == 'ok' and r['outlet'] in per:
            per[r['outlet']].append((int(r['utc_ns']), float(r['valor'])))
    for v in per.values():
        v.sort()
    return per


def energy(s, a, b):
    if len(s) < 2:
        return None, 'sem_amostras'
    d = sorted((t2 - t1) for (t1, _), (t2, _) in zip(s, s[1:]))
    nominal = d[len(d) // 2]
    before = [x for x in s if x[0] <= a]
    after = [x for x in s if x[0] >= b]
    if not before or not after:
        return None, 'fronteira_sem_suporte'
    pts_raw = [before[-1]] + [x for x in s if a < x[0] < b] + [after[0]]
    if any(t2 - t1 > 2 * nominal for (t1, _), (t2, _) in zip(pts_raw, pts_raw[1:])):
        return None, 'lacuna'

    def at(t, p1, p2):
        (t1, w1), (t2, w2) = p1, p2
        return w1 + (w2 - w1) * (t - t1) / (t2 - t1) if t2 > t1 else w1
    pts = [(a, at(a, pts_raw[0], pts_raw[1]))] + pts_raw[1:-1] + [(b, at(b, pts_raw[-2], pts_raw[-1]))]
    return sum((t2 - t1) / 1e9 * (w1 + w2) / 2 for (t1, w1), (t2, w2) in zip(pts, pts[1:])), None


def attempts(serie):
    for fz in sorted(Path(serie).glob('*/FECHADO.json')):
        j = json.load(open(fz))
        adir = fz.parent / j['tentativa']
        man = json.load(open(adir / 'manifest.json'))
        if man['fila']['ensaio'] == 'E3':
            yield adir, man, json.load(open(adir / 'qc.json'))


def boot_ci(xs, n, seed):
    rng = random.Random(seed)
    means = sorted(st.mean(rng.choice(xs) for _ in xs) for _ in range(n))
    return means[int(0.025 * n)], means[int(0.975 * n) - 1]


def main():
    serie, proto, out = Path(sys.argv[1]), json.load(open(sys.argv[2])), Path(sys.argv[4])
    ref = {j['idx']: j['digest'] for j in map(json.loads, open(sys.argv[3]))}
    out.mkdir(parents=True, exist_ok=True)
    H = proto['analise']['horizontes_s']
    runs = {}
    for adir, man, qc in attempts(serie):
        row = man['fila']
        ev = [json.loads(l) for l in open(adir / 'eventos.jsonl')]
        t0 = next(e['t0_ns'] for e in ev if e.get('fase') == 't0')
        pw = load_power(adir)
        raw = {cam: list(csv.DictReader(open(adir / f'frames_{cam}.csv'))) for cam in man.get('camaras', [])
               if (adir / f'frames_{cam}.csv').exists()}
        res = {'id': row['id'], 'tentativa': adir.name, 'bloco': row['bloco'], 'acao': row['acao'],
               'cond': f"{row['origem']}{row['destino']}-{row['carga']}", 'desfecho': qc['desfecho'], 'T': {}}
        for T in H:
            b = t0 + int(T * 1e9)
            e17, w17 = energy(pw['17'], t0, b)
            e21, w21 = energy(pw['21'], t0, b)
            q = {cam: qos(rr, ref, t0, b) for cam, rr in raw.items()}
            res['T'][str(T)] = {'E17': e17, 'E21': e21, 'E': (e17 + e21) if None not in (e17, e21) else None,
                                'rejeicao': w17 or w21, 'qos_ok': all(v['passa'] for v in q.values()),
                                'pior_uteis_s': min((v['uteis_por_s'] for v in q.values()), default=None)}
        runs[row['id']] = res
    pairs = {}
    for r in runs.values():
        pairs.setdefault(r['bloco'], {})[r['acao']] = r
    rows = []
    cond = {}
    for blk, p in sorted(pairs.items()):
        if set(p) != {'manter', 'mudar'}:
            continue
        for T in H:
            k, m = p['manter']['T'][str(T)], p['mudar']['T'][str(T)]
            D = k['E'] - m['E'] if None not in (k['E'], m['E']) else None
            rows.append({'bloco': blk, 'cond': p['manter']['cond'], 'T_s': T, 'E_manter_J': k['E'], 'E_mudar_J': m['E'],
                         'D_J': D, 'qos_manter': k['qos_ok'], 'qos_mudar': m['qos_ok'],
                         'id_manter': p['manter']['id'], 'id_mudar': p['mudar']['id'],
                         'rejeicao': k['rejeicao'] or m['rejeicao']})
            cond.setdefault(p['manter']['cond'], {}).setdefault(str(T), []).append(rows[-1])
    with open(out / 'r4_pares.csv', 'w', newline='') as f:
        if rows:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    seed = proto['analise'].get('bootstrap_semente', 20261213)
    nb = proto['analise'].get('bootstrap_blocos_replicas', 10000)
    margins = proto['analise'].get('margem_j_por_condicao') or {}
    summary = {}
    for c, byT in cond.items():
        for T, rr in byT.items():
            ds = [r['D_J'] for r in rr if r['D_J'] is not None]
            keep_ok = all(r['qos_manter'] for r in rr)
            move_ok = all(r['qos_mudar'] for r in rr)
            m = (margins.get(c, {}).get(T) or {}).get('1%')
            s = {'n_pares': len(ds), 'D_media_J': round(st.mean(ds), 1) if ds else None,
                 'qos_manter_todas': keep_ok, 'qos_mudar_todas': move_ok, 'margem_J': m}
            if len(ds) >= 2:
                lo, hi = boot_ci(ds, nb, seed)
                s['IC95_J'] = [round(lo, 1), round(hi, 1)]
                if m is None:
                    s['energia'] = 'sem_margem'
                elif lo > m:
                    s['energia'] = 'mudar'
                elif hi < -m:
                    s['energia'] = 'manter'
                elif -m <= lo and hi <= m:
                    s['energia'] = 'empate'
                else:
                    s['energia'] = 'inconclusivo'
            if keep_ok and move_ok:
                s['referencia'] = s.get('energia')
            elif keep_ok or move_ok:
                s['referencia'] = 'manter' if keep_ok else 'mudar'
            else:
                s['referencia'] = 'inviavel'
            summary.setdefault(c, {})[T] = s
    json.dump({'runs': runs, 'condicoes': summary, 'primario_s': proto['analise'].get('primario_s', 900)},
              open(out / 'r4_condicoes.json', 'w'), indent=1)
    for c, byT in summary.items():
        for T, s in sorted(byT.items(), key=lambda x: int(x[0])):
            print(c, T, s)


if __name__ == '__main__':
    main()
