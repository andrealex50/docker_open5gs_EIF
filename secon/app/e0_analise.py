#!/usr/bin/env python3
"""E0 evaluation of one series on one edge (orch.py e0 run folder).

Usage: e0_analise.py RUN_DIR REFERENCE_JSONL [DISCARD_MIN]  -> RUN_DIR/e0_resultado.json (+ printed summary)

Per level (base period 'upf_sem_aplicacao', 'app_sem_video', 1..N cameras), after discarding the
stabilisation minutes at the start of the level:
  - power per outlet (measured site and idle site): mean, std, median, p05/p95 and sample count of
    the PDU activePower as received over MQTT (instantaneous power, about one sample every 4 s);
    energy over the kept span by trapezoid, and the largest gap between samples;
  - host state of the measured edge: CPU utilisation from /proc/stat deltas, load, frequency,
    package temperature (mean, max);
  - QoS per camera (same rule as G1) and the worst camera; the level is within capacity when every
    camera passes.
Nothing is fitted or extrapolated here; the levels are reported as measured.
"""
import csv
import json
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from g1_analise import qos  # noqa: E402


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else None


def power_stats(samples, t_a, t_b):
    s = sorted((t, w) for t, w in samples if t_a <= t < t_b)
    if len(s) < 2:
        return {'n': len(s)}
    ws = [w for _, w in s]
    e = sum((t2 - t1) / 1e9 * (w1 + w2) / 2 for (t1, w1), (t2, w2) in zip(s, s[1:]))
    gaps = [(t2 - t1) / 1e9 for (t1, _), (t2, _) in zip(s, s[1:])]
    return {'n': len(s), 'media_w': round(st.mean(ws), 2), 'dp_w': round(st.pstdev(ws), 2),
            'mediana_w': round(st.median(ws), 2), 'p05_w': pct(ws, 0.05), 'p95_w': pct(ws, 0.95),
            'energia_j': round(e, 1), 'span_s': round((s[-1][0] - s[0][0]) / 1e9, 1),
            'lacuna_max_s': round(max(gaps), 1)}


def host_stats(rows, t_a, t_b):
    r = [h for h in rows if t_a <= h['utc_ns'] < t_b]
    if len(r) < 2:
        return {'n': len(r)}
    util = []
    for a, b in zip(r, r[1:]):
        da = [y - x for x, y in zip(a['cpu_jiffies'], b['cpu_jiffies'])]
        tot = sum(da)
        if tot > 0:
            util.append(1 - (da[3] + da[4]) / tot)
    pkg = [v for h in r for k, v in h.get('temp_c', {}).items() if k.startswith(('x86_pkg_temp', 'k10temp'))]
    freq = [st.mean(h['freq_khz']) / 1000 for h in r if h.get('freq_khz')]
    return {'n': len(r), 'cpu_util_media': round(st.mean(util), 4) if util else None,
            'cpu_util_p95': round(pct(util, 0.95), 4) if util else None,
            'load1_media': round(st.mean(h['loadavg'][0] for h in r), 2),
            'temp_pkg_media_c': round(st.mean(pkg), 1) if pkg else None,
            'temp_pkg_max_c': max(pkg) if pkg else None,
            'freq_media_mhz': round(st.mean(freq)) if freq else None}


def main():
    run = Path(sys.argv[1])
    ref = {j['idx']: j['digest'] for j in map(json.loads, open(sys.argv[2]))}
    ev = [json.loads(l) for l in open(run / 'eventos.jsonl')]
    man = json.load(open(run / 'manifest.json'))
    cfg = man['config']
    plan = next(e for e in ev if e['fase'] == 'e0_plano')
    site = plan['site']
    discard_min = float(sys.argv[3]) if len(sys.argv) > 3 else plan['descarte_min']  # override only for short trials
    discard = discard_min * 60e9
    outlets = {str(v): k for k, v in cfg['outlets'].items()}
    power = {s: [] for s in cfg['outlets']}
    for r in csv.DictReader(open(run / 'energia.csv')):
        if r['qualidade'] == 'ok':
            power[outlets[r['outlet']]].append((int(r['utc_ns']), float(r['valor'])))
    host = [h for h in map(json.loads, open(run / 'host.jsonl')) if h['site'] == site]
    starts = [e for e in ev if e['fase'] == 'patamar_inicio']
    ends = {e['patamar']: e for e in ev if e['fase'] == 'patamar_fim'}
    out = []
    for s in starts:
        lv = s['patamar']
        t0 = s.get('t0_ns') or s['utc_ns']
        t1 = ends[lv]['utc_ns'] if lv in ends else t0 + int(s['duracao_s'] * 1e9)
        if lv != 'upf_sem_aplicacao':
            t1 = min(t1, t0 + int(s['duracao_s'] * 1e9))
        ta = t0 + int(discard)
        row = {'patamar': lv, 'inicio_ns': t0, 'fim_ns': t1, 'mantido_s': round((t1 - ta) / 1e9, 1),
               'potencia': {k: power_stats(v, ta, t1) for k, v in power.items()},
               'host': host_stats(host, ta, t1)}
        q = {}
        for cam in s.get('camaras', []):
            f = run / f'frames_{cam}_p{lv}.csv'
            if f.exists():
                q[cam] = qos(list(csv.DictReader(open(f))), ref, ta, t1)
        if q:
            row['qos'] = q
            row['pior_camara'] = min(q.items(), key=lambda kv: kv[1]['uteis_por_s'])[0]
            row['dentro_capacidade'] = all(v['passa'] for v in q.values())
        out.append(row)
    cap = [int(r['patamar']) for r in out if r['patamar'].isdigit() and r.get('dentro_capacidade')]
    res = {'run': man['run_id'], 'site': site, 'ordem': plan['ordem'], 'descarte_min': discard_min,
           'patamares': out, 'maior_nivel_dentro_capacidade': max(cap) if cap else None}
    (run / 'e0_resultado.json').write_text(json.dumps(res, indent=1))
    print(f"{res['run']} site {site} ordem {plan['ordem']}")
    for r in out:
        p = r['potencia'][site]
        o = {k: v.get('media_w') for k, v in r['potencia'].items() if k != site}
        h = r['host']
        qs = ' '.join(f"{c}:{v['uteis_por_s']}/{v['p95_ms']}/{v['intervalo_max_s']}" for c, v in r.get('qos', {}).items())
        print(f"  {r['patamar']:>18} {r['mantido_s']:>6}s  P={p.get('media_w')}±{p.get('dp_w')} W (n={p.get('n')}) "
              f"repouso={o}  cpu={h.get('cpu_util_media')} T={h.get('temp_pkg_media_c')}  {qs} "
              f"{'ok' if r.get('dentro_capacidade', True) else 'FORA'}")
    print('maior nivel dentro da capacidade:', res['maior_nivel_dentro_capacidade'])


if __name__ == '__main__':
    main()
