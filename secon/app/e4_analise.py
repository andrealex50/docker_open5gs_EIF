#!/usr/bin/env python3
"""E4 analysis over a series folder (closed attempts).

Per attempt and camera: reception of TI active (orchestrator), first useful result at the
destination after it (independent frames), signed delay = first useful - active, no result,
largest interruption without a useful result in [t0, t0+obs), lost frames, conclusion of the
orchestrator and whether it was false (declared success while the independent reference does not
confirm sustained processing of every camera on the right replica or the source removal),
recovery (kept apart from the policy).
Per condition x policy: counts of false conclusions, failures and absent results, median per run
of the delays (tail percentiles are exploratory with ten repetitions).

Usage: e4_analise.py SERIE_DIR REFERENCE_JSONL OUT_DIR -> OUT_DIR/r5_servico.csv, r5_resumo.json
"""
import csv
import json
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from serie_util import closed_attempts  # noqa: E402


def main():
    serie, out = Path(sys.argv[1]), Path(sys.argv[3])
    ref = {j['idx']: j['digest'] for j in map(json.loads, open(sys.argv[2]))}
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for adir in closed_attempts(serie):
        man = json.load(open(adir / 'manifest.json'))
        row = man['fila']
        if row['ensaio'] != 'E4':
            continue
        qc = json.load(open(adir / 'qc.json'))
        ev = [json.loads(l) for l in open(adir / 'eventos.jsonl')]
        t0 = next(e['t0_ns'] for e in ev if e.get('fase') == 't0')
        t_end = t0 + int(float(row['observacao_s']) * 1e9)
        active = {e['cam']: e['utc_ns'] for e in ev if e.get('fase') == 'ti_active'}
        concl = qc.get('conclusao_orquestrador') or {}
        for cam in man.get('camaras', []):
            rr = list(csv.DictReader(open(adir / f'frames_{cam}.csv')))
            win = [r for r in rr if t0 <= int(r['previsto_ns']) < t_end]
            useful = sorted((int(r['resultado_ns']), r['instancia']) for r in win if r['resultado_ns']
                            and r['digest'] == ref.get(int(r['idx']))
                            and (int(r['resultado_ns']) - int(r['previsto_ns'])) / 1e6 <= 500)
            ta = active.get(cam)
            first_dst = next((t for t, i in useful if ta and t >= ta and i.startswith(row['destino'])), None)
            edges = [t0] + [t for t, _ in useful] + [t_end]
            gap = max(b - a for a, b in zip(edges, edges[1:])) / 1e9
            rows.append({'id': row['id'], 'tentativa': adir.name, 'falha': row['falha'], 'politica': row['politica'],
                         'cam': cam, 'active_ns': ta, 'primeiro_util_destino_ns': first_dst,
                         'atraso_com_sinal_s': round((first_dst - ta) / 1e9, 3) if first_dst and ta else None,
                         'sem_resultado_destino': ta is not None and first_dst is None,
                         'interrupcao_max_s': round(gap, 2),
                         'perdidos': sum(1 for r in win if not r['resultado_ns']),
                         'conclusao_ok': (concl.get(cam) or {}).get('ok'),
                         'conclusao_motivo': (concl.get(cam) or {}).get('motivo'),
                         'conclusao_falsa_corrida': qc.get('conclusao_falsa'),
                         'recuperacao_ok': (qc.get('recuperacao') or {}).get('ok'),
                         'desfecho': qc.get('desfecho')})
    with open(out / 'r5_servico.csv', 'w', newline='') as f:
        if rows:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    summ = {}
    runs = {}
    for r in rows:
        runs.setdefault((r['falha'], r['politica'], r['id']), []).append(r)
    for (falha, pol, rid), rr in runs.items():
        s = summ.setdefault(f'{falha}|{pol}', {'corridas': 0, 'conclusoes_falsas': 0, 'sem_resultado': 0,
                                               'mediana_atraso_por_corrida_s': [], 'interrupcao_max_s': []})
        s['corridas'] += 1
        s['conclusoes_falsas'] += bool(rr[0]['conclusao_falsa_corrida'])
        s['sem_resultado'] += sum(r['sem_resultado_destino'] for r in rr)
        d = [r['atraso_com_sinal_s'] for r in rr if r['atraso_com_sinal_s'] is not None]
        if d:
            s['mediana_atraso_por_corrida_s'].append(round(st.median(d), 3))
        s['interrupcao_max_s'].append(max(r['interrupcao_max_s'] for r in rr))
    json.dump(summ, open(out / 'r5_resumo.json', 'w'), indent=1)
    for k, v in sorted(summ.items()):
        print(k, v)


if __name__ == '__main__':
    main()
