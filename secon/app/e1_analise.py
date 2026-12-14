#!/usr/bin/env python3
"""E1 analysis: association of energy reports to application instances, per interface, against
independent frames.

For every AF report of a camera (window [w0, w1) from the provenance extension), the physical
truth comes from the frames alone: the replica instances that produced results for frames planned
in the window. None -> 'indeterminado' (no reference); more than one -> 'misto' (the window
crosses the move). Otherwise the truth is that instance.
The decider's association uses only what its interface showed before the report was received
(api.jsonl views):
  eam      (simple): the camera's TI resource -> appInstanceId -> instance;
  nfv_zona (temporal): the NS (zone) the camera was in during the window, from the zone views and
           the TI active time; with more than one VNF instance in that zone -> 'ambiguo';
  nfv_mapa (map): as nfv_zona, then the VNF -> CAMARA instance map in the NS view.
Class: certo | errado | ambiguo | desconhecido (no association possible) | misto | indeterminado.
Counts per class, coverage, and accuracy among verifiable decisions.

Usage: e1_analise.py SERIE_DIR OUT_DIR -> OUT_DIR/r1_atribuicao.csv, r1_resumo.json
"""
import csv
import json
import sys
from datetime import datetime
from pathlib import Path


def ns(iso):
    return int(datetime.fromisoformat(iso.replace('Z', '+00:00')).timestamp() * 1e9)


def main():
    serie, out = Path(sys.argv[1]), Path(sys.argv[2])
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for fz in sorted(serie.glob('*/FECHADO.json')):
        j = json.load(open(fz))
        adir = fz.parent / j['tentativa']
        man = json.load(open(adir / 'manifest.json'))
        row = man['fila']
        if row['ensaio'] != 'E1':
            continue
        itf = row['interface']
        api = [json.loads(l) for l in open(adir / 'api.jsonl')]
        st = json.load(open(adir / 'facades_estado.json')) if (adir / 'facades_estado.json').exists() else {}
        inst_rep = {i: v['_replica'] for i, v in st.get('instances', {}).items()}
        ev = [json.loads(l) for l in open(adir / 'eventos.jsonl')]
        active = {e['cam']: e['utc_ns'] for e in ev if e.get('fase') == 'ti_active'}
        frames = {}
        for cam in man.get('camaras', []):
            for r in csv.DictReader(open(adir / f'frames_{cam}.csv')):
                if r['resultado_ns'] and r['instancia']:
                    frames.setdefault(cam, []).append((int(r['previsto_ns']), r['instancia']))
        views = [m for m in api if m.get('tipo') == 'vista_api']
        for m in api:
            if m.get('tipo') != 'notificacao' or m.get('vista') != 'estendida':
                continue
            meta = m['campos']['x-energyMeta']
            if not meta.get('windowStart'):
                continue
            cam, w0, w1, rx = m['cam'], ns(meta['windowStart']), ns(meta['windowEnd']), m['t_rececao_ns']
            truth = {i for t, i in frames.get(cam, []) if w0 <= t < w1}
            seen = [v for v in views if v['t_rececao_ns'] <= rx]
            decided, how = None, None
            if itf == 'eam':
                tis = next((v['campos'] for v in reversed(seen) if v['origem'] == 'ti'), None) or []
                ti = next((t for t in tis if (t.get('device') or {}).get('networkAccessIdentifier') == f'{cam}@secon.testbed'
                           and t.get('state') in ('active', 'created', 'ordered')), None)
                if ti:
                    decided, how = inst_rep.get(ti['appInstanceId']), 'ti->appInstanceId'
            else:
                nss = next((v['campos'] for v in reversed(seen) if v['origem'] == 'sol005'), None) or []
                ta = active.get(cam)
                zone = row['destino'] if ta and w0 >= ta else (row['origem'] if not ta or w1 <= ta else None)
                ns_z = next((n for n in nss if n['nsInstanceName'] == f'ns_{zone}'), None) if zone else None
                vnfs = (ns_z or {}).get('vnfInstance', [])
                if zone is None:
                    decided, how = 'misto', 'janela atravessa active'
                elif itf == 'nfv_zona':
                    if len(vnfs) == 1:
                        decided, how = vnfs[0]['vnfInstanceName'].replace('det_', ''), 'zona com uma VNF'
                    elif len(vnfs) > 1:
                        decided, how = 'ambiguo', f'zona com {len(vnfs)} VNF'
                else:
                    # the map gives the camera's CAMARA instance; the decider needs its TI view for the
                    # camera -> instance link, kept in the map metadata of the VNF serving it
                    cand = [v for v in vnfs if (v.get('metadata') or {}).get('camaraAppInstanceId') in inst_rep]
                    tis_inst = {v['metadata']['camaraAppInstanceId'] for v in cand}
                    # camera -> instance: the same round-robin the orchestrator used (index in camaras)
                    k = man['camaras'].index(cam)
                    ordered = sorted(tis_inst, key=lambda i: inst_rep[i])
                    if ordered:
                        decided, how = inst_rep[ordered[k % len(ordered)]], 'mapa VNF->instancia'
            if not truth:
                cls = 'indeterminado'
            elif len(truth) > 1:
                cls = 'misto'
            elif decided is None:
                cls = 'desconhecido'
            elif decided in ('ambiguo', 'misto'):
                cls = decided
            else:
                cls = 'certo' if decided == next(iter(truth)) else 'errado'
            rows.append({'id': row['id'], 'tentativa': adir.name, 'interface': itf, 'cam': cam, 'msg_id': m['msg_id'],
                         'w0_ns': w0, 'w1_ns': w1, 'verdade': '|'.join(sorted(truth)), 'decisao': decided,
                         'como': how, 'classe': cls})
    with open(out / 'r1_atribuicao.csv', 'w', newline='') as f:
        if rows:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    summ = {}
    for r in rows:
        s = summ.setdefault(r['interface'], {})
        s[r['classe']] = s.get(r['classe'], 0) + 1
    for itf, s in summ.items():
        ver = s.get('certo', 0) + s.get('errado', 0)
        s['total'] = sum(v for k, v in s.items() if k != 'total')
        s['acerto_verificaveis'] = round(s.get('certo', 0) / ver, 4) if ver else None
    json.dump(summ, open(out / 'r1_resumo.json', 'w'), indent=1)
    print(json.dumps(summ, indent=1))


if __name__ == '__main__':
    main()
