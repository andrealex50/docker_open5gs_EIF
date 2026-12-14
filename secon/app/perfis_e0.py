#!/usr/bin/env python3
"""Local power profiles per site and load level from E0 results (training history for the frozen
predictions of E3). Each level: mean over the series of the level's mean PDU power of the measured
edge (after the stabilisation discard); the spread across series is kept.

Usage: perfis_e0.py OUT_JSON E0_RESULT_JSON [...]
"""
import json
import statistics as st
import sys


def main():
    out = {'fonte': [], 'sites': {}, 'dispersao': {}, 'qos_capacidade': {}}
    acc = {}
    cap = {}
    for p in sys.argv[2:]:
        r = json.load(open(p))
        out['fonte'].append(r['run'])
        site = r['site']
        for lv in r['patamares']:
            w = lv['potencia'][site].get('media_w')
            if w is not None:
                acc.setdefault(site, {}).setdefault(lv['patamar'], []).append(w)
            if 'dentro_capacidade' in lv:
                cap.setdefault(site, {}).setdefault(lv['patamar'], []).append(lv['dentro_capacidade'])
    for site, lvls in acc.items():
        out['sites'][site] = {k: round(st.mean(v), 2) for k, v in lvls.items()}
        out['dispersao'][site] = {k: {'n': len(v), 'dp_entre_series_w': round(st.pstdev(v), 2)} for k, v in lvls.items()}
    for site, lvls in cap.items():
        out['qos_capacidade'][site] = {k: all(v) for k, v in lvls.items()}
    both = [int(k) for k in ('3', '4', '5')
            if all(out['qos_capacidade'].get(s, {}).get(k) for s in ('A', 'B'))]
    out['H_proposto'] = max(both) if both else None
    json.dump(out, open(sys.argv[1], 'w'), indent=1)
    print(json.dumps(out, indent=1))


if __name__ == '__main__':
    main()
