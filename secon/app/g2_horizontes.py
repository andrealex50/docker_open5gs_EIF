#!/usr/bin/env python3
"""G2, horizon part: continuity of the two PDU channels and noise of energy differences between
equal windows with no change, from E0 series folders.

Usage: g2_horizontes.py OUT_JSON E0_RUN_DIR [E0_RUN_DIR ...]

For each run and outlet:
  - continuity: inter-arrival of non-retained samples (median = nominal period), gaps above two
    nominal periods (these invalidate any window that contains them), retained samples;
  - noise: inside each constant-load span (the base period and each level after the discard, and,
    for the idle edge, the whole series), split into consecutive windows of T s (60, 300, 900),
    integrate power by trapezoid (linear interpolation at the bounds) and take the differences
    between adjacent windows of the same span. Reported: n, mean, sd and p95 of |dE| in J, and the
    same relative to the window energy. No transition, no change of load inside a pair.
"""
import csv
import json
import statistics as st
import sys
from pathlib import Path

HORIZONS = (60, 300, 900)


def interp(s, t):
    for (t1, w1), (t2, w2) in zip(s, s[1:]):
        if t1 <= t <= t2:
            return w1 + (w2 - w1) * (t - t1) / (t2 - t1) if t2 > t1 else w1
    return None


def energy(s, a, b, max_gap_ns):
    """Trapezoid energy in [a, b); None if the window is not covered or contains a gap."""
    if not s or s[0][0] > a or s[-1][0] < b:
        return None
    inner = [(t, w) for t, w in s if a < t < b]
    pts = [(a, interp(s, a))] + inner + [(b, interp(s, b))]
    # gaps: include the samples that bracket the bounds
    br = [t for t, _ in s if t <= a][-1:] + [t for t, _ in inner] + [t for t, _ in s if t >= b][:1]
    if any(t2 - t1 > max_gap_ns for t1, t2 in zip(br, br[1:])):
        return None
    return sum((t2 - t1) / 1e9 * (w1 + w2) / 2 for (t1, w1), (t2, w2) in zip(pts, pts[1:]))


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else None


def main():
    out = Path(sys.argv[1])
    res = {'runs': {}, 'agregado': {}}
    agg = {}
    for rd in map(Path, sys.argv[2:]):
        ev = [json.loads(l) for l in open(rd / 'eventos.jsonl')]
        man = json.load(open(rd / 'manifest.json'))
        outlets = {str(v): k for k, v in man['config']['outlets'].items()}
        plan = next(e for e in ev if e['fase'] == 'e0_plano')
        site, discard = plan['site'], int(plan['descarte_min'] * 60e9)
        raw = {k: [] for k in outlets.values()}
        retained = {k: 0 for k in outlets.values()}
        for r in csv.DictReader(open(rd / 'energia.csv')):
            k = outlets[r['outlet']]
            if r['qualidade'] != 'ok':
                retained[k] += 1
                continue
            raw[k].append((int(r['utc_ns']), float(r['valor'])))
        starts = [e for e in ev if e['fase'] == 'patamar_inicio']
        ends = {e['patamar']: e['utc_ns'] for e in ev if e['fase'] == 'patamar_fim'}
        spans = {}
        for s in starts:
            t0 = s.get('t0_ns') or s['utc_ns']
            t1 = ends.get(s['patamar'], t0 + int(s['duracao_s'] * 1e9))
            if s['patamar'] != 'upf_sem_aplicacao':
                t1 = min(t1, t0 + int(s['duracao_s'] * 1e9))
            spans[s['patamar']] = (t0 + discard, t1)
        run = {'site': site, 'canais': {}}
        for k, s in raw.items():
            s.sort()
            d = [(t2 - t1) / 1e9 for (t1, _), (t2, _) in zip(s, s[1:])]
            nominal = st.median(d) if d else None
            max_gap = int(2 * nominal * 1e9) if nominal else 0
            gaps = [x for x in d if nominal and x > 2 * nominal]
            ch = {'amostras': len(s), 'retidas': retained[k], 'periodo_nominal_s': round(nominal, 3) if nominal else None,
                  'periodo_p95_s': round(pct(d, 0.95), 3) if d else None, 'lacunas_acima_2p': len(gaps),
                  'maior_lacuna_s': round(max(d), 2) if d else None, 'ruido': {}}
            # constant-load spans: the measured edge per level; the idle edge over the whole series
            if k == site:
                use = spans
            else:
                a = min(v[0] for v in spans.values())
                b = max(v[1] for v in spans.values())
                use = {'repouso_serie': (a, b)}
            for T in HORIZONS:
                diffs, rel = [], []
                for name, (a, b) in use.items():
                    es = []
                    t = a
                    while t + T * 1e9 <= b:
                        es.append(energy(s, int(t), int(t + T * 1e9), max_gap))
                        t += T * 1e9
                    for e1, e2 in zip(es, es[1:]):
                        if e1 is not None and e2 is not None:
                            diffs.append(abs(e2 - e1))
                            rel.append(abs(e2 - e1) / ((e1 + e2) / 2))
                ch['ruido'][str(T)] = {'n': len(diffs), 'media_j': round(st.mean(diffs), 2) if diffs else None,
                                       'dp_j': round(st.pstdev(diffs), 2) if diffs else None,
                                       'p95_j': round(pct(diffs, 0.95), 2) if diffs else None,
                                       'p95_rel': round(pct(rel, 0.95), 5) if rel else None}
                agg.setdefault(str(T), []).extend(diffs)
            run['canais'][k] = ch
        res['runs'][man['run_id']] = run
    res['agregado'] = {T: {'n': len(v), 'p95_j': round(pct(v, 0.95), 2) if v else None} for T, v in agg.items()}
    out.write_text(json.dumps(res, indent=1))
    for rid, r in res['runs'].items():
        for k, ch in r['canais'].items():
            print(rid, k, 'medida' if k == r['site'] else 'repouso', 'n', ch['amostras'], 'T~', ch['periodo_nominal_s'],
                  'lacunas', ch['lacunas_acima_2p'], 'max', ch['maior_lacuna_s'],
                  {T: (v['n'], v['p95_j'], v['p95_rel']) for T, v in ch['ruido'].items()})
    print('agregado', res['agregado'])


if __name__ == '__main__':
    main()
