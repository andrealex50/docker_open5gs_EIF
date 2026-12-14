#!/usr/bin/env python3
"""G1 evaluation of one orchestrator run folder (selective move of cam1, cam2 untouched).

Usage: g1_analise.py RUN_DIR REFERENCE_JSONL  -> writes RUN_DIR/g1_resultado.json, prints summary.

QoS rule (plan): per camera at 5 fps planned, >= 4.5 useful unique results/s over the horizon,
p95 latency <= 500 ms over all unique results received (late ones included), max interval
without a useful result <= 5 s. Useful = correct digest for the frame index AND completed within
500 ms of the planned send time.
"""
import csv
import json
import sys
from pathlib import Path

USEFUL_MS = 500
MIN_RATE = 4.5
MAX_P95_MS = 500
MAX_GAP_S = 5.0


def load(run):
    ev = [json.loads(l) for l in open(run / 'eventos.jsonl')]
    mv = [json.loads(l) for l in open(run / 'mudancas.jsonl')]
    man = json.load(open(run / 'manifest.json'))
    st = {k: json.load(open(run / f'estado_{k}.json')) for k in ('antes', 'depois')}
    frames = {}
    for f in run.glob('frames_*.csv'):
        rows = list(csv.DictReader(open(f)))
        frames[f.stem.split('_', 1)[1]] = rows
    return ev, mv, man, st, frames


def qos(rows, ref, t_a, t_b):
    """QoS of one camera in [t_a, t_b) by planned send time."""
    win = [r for r in rows if t_a <= int(r['previsto_ns']) < t_b]
    seen = set()
    lat, useful_t, dup, wrong, lost = [], [], 0, 0, 0
    for r in win:
        key = int(r['seq'])
        if key in seen:
            dup += 1
            continue
        seen.add(key)
        if not r['resultado_ns']:
            lost += 1
            continue
        l_ms = (int(r['resultado_ns']) - int(r['previsto_ns'])) / 1e6
        lat.append(l_ms)
        ok = r['digest'] == ref.get(int(r['idx']))
        if not ok:
            wrong += 1
        if ok and l_ms <= USEFUL_MS:
            useful_t.append(int(r['resultado_ns']))
    span = (t_b - t_a) / 1e9
    lat.sort()
    useful_t.sort()
    edges = [t_a] + useful_t + [t_b]
    gap = max(b - a for a, b in zip(edges, edges[1:])) / 1e9 if win else None
    p95 = lat[min(len(lat) - 1, int(0.95 * len(lat)))] if lat else None
    rate = len(useful_t) / span if span > 0 else 0
    return {'janela_s': round(span, 1), 'planeados': len(win), 'unicos': len(seen), 'perdidos': lost,
            'duplicados': dup, 'errados': wrong, 'uteis': len(useful_t), 'uteis_por_s': round(rate, 2),
            'p50_ms': round(lat[len(lat) // 2], 1) if lat else None, 'p95_ms': round(p95, 1) if p95 else None,
            'intervalo_max_s': round(gap, 2) if gap is not None else None,
            'passa': bool(lat) and rate >= MIN_RATE and p95 <= MAX_P95_MS and gap <= MAX_GAP_S}


def cadeia(run, ev, cyc, cfg):
    af = [json.loads(l) for l in open(run / 'af.jsonl')]
    sub_ev = {e['fase']: e for e in ev if e['fase'] in ('subscricoes_antes', 'subscricoes_depois')}
    ids = {k: sorted((s['id'], s['request']['supi'], s['eifSubId']) for s in (v.get('subs') or []))
           for k, v in sub_ev.items()}
    same = bool(ids.get('subscricoes_antes')) and ids.get('subscricoes_antes') == ids.get('subscricoes_depois')
    supi1 = cfg['cams']['cam1']['supi']
    reps = []
    for n in af:
        b = n['body']
        for r in b.get('reports', []):
            m = r.get('x-energyMeta') or {}
            reps.append({'af_ns': n['utc_ns'], 'supi': b.get('supi'), 'sub': b.get('subscription'),
                         'energy': (r.get('energyInfoData') or r.get('energyInfo') or {}).get('energy'), 'abstained': m.get('abstained'),
                         'reason': m.get('reason'), 'w0': m.get('windowStart'), 'w1': m.get('windowEnd'),
                         'mixed': m.get('mixedWindow'),
                         'parts': {p['site']: p.get('selectedBytes', 0) for p in m.get('parts', [])}})
    from datetime import datetime

    def ns(x):
        return int(datetime.fromisoformat(x.replace('Z', '+00:00')).timestamp() * 1e9) if x else None
    cam1 = [r for r in reps if r['supi'] == supi1]
    subs1 = {r['sub'] for r in cam1}
    after = []
    for m in cyc:
        if not m.get('t_sessao'):
            continue
        hit = [r for r in cam1 if r['w1'] and ns(r['w1']) > m['t_sessao'] and r['parts'].get(m['dst'], 0) > 0]
        first = min(hit, key=lambda r: r['af_ns']) if hit else None
        after.append({'ciclo': m['ciclo'], 'sentido': f"{m['src']}->{m['dst']}",
                      'notificacao_com_trafego_destino': bool(first),
                      'ms_sessao_a_notificacao_af': (first['af_ns'] - m['t_sessao']) // 10**6 if first else None,
                      'energia': first['energy'] if first else None})
    mixed = [r for r in cam1 if r['mixed']]
    # reconciliation, IP layer: UE-side (uesimtun0) vs UPF-side (N6 tunnel interface) per camera
    tr = [json.loads(l) for l in open(run / 'trafego.jsonl')] if (run / 'trafego.jsonl').exists() else []
    rec = {}
    for cam in cfg['cams']:
        ue = [t for t in tr if t['lado'] == 'ue' and t['cam'] == cam]
        up = [t for t in tr if t['lado'] == 'upf' and t['cam'] == cam]
        ue_ul, ue_dl = sum(t['ul'] for t in ue), sum(t['dl'] for t in ue)
        up_ul, up_dl = sum(t['ul'] for t in up), sum(t['dl'] for t in up)
        # windows where the camera had bytes at two sites (mixed): UE vs sum of both sites
        by_w = {}
        for t in up:
            by_w.setdefault(t['w1'] // 10**9, {}).setdefault(t['site'], 0)
            by_w[t['w1'] // 10**9][t['site']] += t['ul']
        ue_w = {t['w1'] // 10**9: t['ul'] for t in ue}
        mixed_w = [{'w1_s': w, 'upf_por_site': v, 'upf_soma': sum(v.values()), 'ue': ue_w.get(w)}
                   for w, v in sorted(by_w.items()) if len(v) > 1]
        tol = max(0.01 * max(ue_ul, 1), 2 * 30_000)
        rec[cam] = {'ue_ul': ue_ul, 'upf_ul': up_ul, 'dif_ul': ue_ul - up_ul,
                    'ue_dl': ue_dl, 'upf_dl': up_dl, 'dif_dl': up_dl - ue_dl,
                    'janelas_mistas': mixed_w, 'tolerancia_bytes': int(tol),
                    'passa': ue_ul > 0 and abs(ue_ul - up_ul) <= tol and abs(up_dl - ue_dl) <= tol}
    return {
        'notificacoes_af': len(af), 'relatorios': len(reps),
        'relatorios_com_energia': sum(1 for r in reps if r['energy'] is not None),
        'abstencoes': sorted({r['reason'] for r in reps if r['abstained']} - {None}),
        'subscricao_mesma': {'ids': ids, 'subscricoes_cam1_nas_notificacoes': sorted(subs1),
                             'passa': same and len(subs1) == 1},
        'notificacao_pos_mudanca': {'mudancas': after, 'passa': bool(after) and all(
            a['notificacao_com_trafego_destino'] for a in after)},
        'janela_mista': {'n': len(mixed), 'exemplo': mixed[0] if mixed else None, 'passa': bool(mixed)},
        'reconciliacao': {'por_camera': rec, 'passa': bool(rec) and all(v['passa'] for v in rec.values())},
    }


def site_of(inst):
    return (inst or '?')[0]


def main():
    run = Path(sys.argv[1])
    ref = {j['idx']: j['digest'] for j in map(json.loads, open(sys.argv[2]))}
    ev, mv, man, st, frames = load(run)
    cfg = man['config']
    upf_site = {v['upf']: k for k, v in cfg['sites'].items()}
    t0 = man['t0_emissores_ns']
    t_end_em = t0 + int(man['duracao_emissores_s'] * 1e9)
    checks = {}
    cyc = [m for m in mv if m.get('ciclo')]
    cases = {m.get('caso'): m for m in mv if m.get('caso')}

    # --- 1. cycles: each move confirmed, new IP, right UPF, source cleaned ---
    per_move = []
    for i, m in enumerate(cyc):
        evs = [e for e in ev if e.get('op') == m['op']]
        sess = next((e for e in evs if e['fase'] == 'sessao_destino'), {})
        rem = next((e for e in evs if e['fase'] == 'remocao_origem'), {})
        rep = [e for e in evs if e['fase'] == 'pedido_repetido']
        exp_src_sessions = sum(1 for c, (s, _) in cfg['initial'].items() if s == m['src'] and c != 'cam1')
        d = {'ciclo': m['ciclo'], 'sentido': f"{m['src']}->{m['dst']}", 'ok': bool(m.get('ok')),
             'ip_novo': sess.get('ip_novo'), 'upf_destino_certo':
                 upf_site.get((sess.get('sessao') or {}).get('upf')) == m['dst'],
             'regras_origem_restantes': (rem.get('resp') or {}).get('rules_left'),
             'sessoes_upf_origem': rem.get('upf_origem_sessoes'), 'sessoes_upf_origem_esperadas': exp_src_sessions,
             'ms_aceite_sessao': (m['t_sessao'] - m['t_aceite']) // 10**6 if m.get('t_sessao') else None,
             'ms_aceite_regras': (m['t_regras'] - m['t_aceite']) // 10**6 if m.get('t_regras') else None,
             'ms_aceite_primeiro_resultado': (m['t_primeiro_resultado'] - m['t_aceite']) // 10**6
             if m.get('t_primeiro_resultado') else None,
             'ms_aceite_confirmado': (m['t_confirmado'] - m['t_aceite']) // 10**6 if m.get('t_confirmado') else None,
             'ms_pedido_remocao': (m['t_remocao'] - m['t_pedido']) // 10**6 if m.get('t_remocao') else None}
        if rep:
            d['pedido_repetido'] = {'http': rep[0]['http'], 'acao': rep[0]['acao'], 'changed': rep[0]['changed']}
        d['passa'] = bool(d['ok'] and d['ip_novo'] and d['upf_destino_certo'] and d['regras_origem_restantes'] == 0
                          and d['sessoes_upf_origem'] == exp_src_sessions)
        per_move.append(d)
    checks['ciclos'] = per_move
    n_cycles = len({m['ciclo'] for m in cyc if m.get('ok')})
    checks['tres_ciclos_consecutivos'] = n_cycles >= 3 and all(d['passa'] for d in per_move)
    rep = [d['pedido_repetido'] for d in per_move if 'pedido_repetido' in d]
    checks['pedido_repetido_sem_efeito'] = bool(rep) and all(r['changed'] is False and r['http'] in (200, 201)
                                                              for r in rep)
    checks['ip_novo_em_todas'] = bool(per_move) and all(d['ip_novo'] for d in per_move)

    # --- 2. correct path for cam1 between moves, cam2 always on its initial replica ---
    def path_ok(cam, intervals):
        bad = 0
        n = 0
        for r in frames.get(cam, []):
            if not r['resultado_ns']:
                continue
            t = int(r['resultado_ns'])
            for a, b, site in intervals:
                if a <= t < b:
                    n += 1
                    if site_of(r['instancia']) != site:
                        bad += 1
        return {'resultados_verificados': n, 'fora_do_sitio': bad, 'passa': n > 0 and bad == 0}

    iv = []
    cur_site, cur_t = cfg['initial']['cam1'][0], t0
    for m in cyc:
        if m.get('t_pedido'):
            iv.append((cur_t, m['t_pedido'], cur_site))
        if m.get('t_confirmado'):
            cur_site, cur_t = m['dst'], m['t_confirmado']
    end_cycles = (cases.get('recusa') or cases.get('reversao_parcial') or {}).get('t_pedido') \
        or next((e['utc_ns'] for e in ev if e['fase'] in ('pedido',) and 'recusa' in e.get('op', '')), t_end_em)
    iv.append((cur_t, end_cycles, cur_site))
    checks['caminho_cam1'] = path_ok('cam1', iv)
    checks['caminho_cam2'] = path_ok('cam2', [(t0, t_end_em, cfg['initial']['cam2'][0])])

    # --- 3. cam2 session never recreated ---
    def pref(state, cam):
        supi = cfg['cams'][cam]['supi']
        for p in state['smf'] or []:
            if p['supi'] == supi:
                return p
        return {}
    a, b = pref(st['antes'], 'cam2'), pref(st['depois'], 'cam2')
    checks['cam2_sessao_mantida'] = {
        'antes': a.get('session'), 'depois': b.get('session'),
        'selecoes': [a.get('selections'), b.get('selections')], 'libertacoes': [a.get('releases'), b.get('releases')],
        'passa': a.get('session') == b.get('session') and a.get('selections') == b.get('selections')
        and a.get('releases') == b.get('releases') == 0}

    # --- 4. both UPFs active, same DNN/slice, no stale state at the end ---
    sa, sd = st['antes']['sites'], st['depois']['sites']
    exp_end = {s: sum(1 for c, (site, _) in cfg['initial'].items() if site == s) for s in cfg['sites']}
    n6_end = {s: sorted((sd[s]['n6'] or {}).get('cams', {}).keys()) for s in cfg['sites']}
    exp_n6 = {s: sorted(c for c, (site, _) in cfg['initial'].items() if site == s) for s in cfg['sites']}
    sessions = [p.get('session') for p in st['depois']['smf'] or []]
    checks['upf_ativos'] = {s: [sa[s]['upf_sessions'], sd[s]['upf_sessions']] for s in cfg['sites']}
    checks['estado_final'] = {'sessoes_upf': {s: sd[s]['upf_sessions'] for s in cfg['sites']},
                              'sessoes_esperadas': exp_end, 'regras_n6': n6_end, 'regras_esperadas': exp_n6,
                              'passa': all(sd[s]['upf_sessions'] == exp_end[s] for s in cfg['sites'])
                              and n6_end == exp_n6}
    dnn = {(p.get('dnn'), json.dumps(p.get('snssai'), sort_keys=True)) for p in st['depois']['smf'] or []}
    checks['mesmo_dnn_slice'] = {'valores': sorted(map(list, dnn)), 'passa': len(dnn) == 1}

    # --- 5. QoS: cycles window (t0 -> end of cycles) per camera; fault-case window reported apart ---
    checks['qos_ciclos'] = {c: qos(frames[c], ref, t0, end_cycles) for c in frames}
    if end_cycles < t_end_em:
        checks['qos_casos'] = {c: qos(frames[c], ref, end_cycles, t_end_em) for c in frames}

    # --- 6. refusal and partial reversal ---
    if 'recusa' in cases:
        r = cases['recusa']
        checks['destino_recusado'] = {'http': r['http'], 'passa': bool(r['ok'])}
    if 'reversao_parcial' in cases:
        r = cases['reversao_parcial']
        evs = [e for e in ev if e.get('op') == r['op']]
        rf = next((e for e in evs if e['fase'] == 'reversao_fim'), {})
        rem = [e for e in evs if e['fase'] == 'remocao_origem']
        checks['reversao_parcial'] = {
            'erro_detetado': r.get('erro'), 'origem_nunca_removida': not rem,
            'sessao_final': rf.get('sessao'), 'regras_destino_restantes': (rf.get('destino_regras') or {}).get('rules_left'),
            'ms': rf.get('ms'),
            'passa': r.get('erro') == 'timeout confirmacao' and not rem and bool(rf.get('ok'))
            and upf_site.get((rf.get('sessao') or {}).get('upf')) == r['src']}

    # --- 7. energy chain: same AF subscription before/after, notifications with the new session's
    #        traffic, mixed window, and UE/UPF byte reconciliation at the IP layer ---
    chain = None
    if (run / 'af.jsonl').exists():
        chain = cadeia(run, ev, cyc, cfg)
        checks['cadeia'] = chain

    core = ['tres_ciclos_consecutivos', 'pedido_repetido_sem_efeito', 'ip_novo_em_todas']
    parts = {k: checks[k] for k in core}
    parts.update({k: checks[k]['passa'] for k in ('caminho_cam1', 'caminho_cam2', 'cam2_sessao_mantida',
                                                  'estado_final', 'mesmo_dnn_slice')})
    parts['qos_ciclos'] = all(q['passa'] for q in checks['qos_ciclos'].values())
    for k in ('destino_recusado', 'reversao_parcial'):
        parts[k] = checks[k]['passa'] if k in checks else None
    checks['resumo_movimento'] = parts
    checks['g1_movimento_passa'] = all(v is True for v in parts.values())
    if chain:
        checks['resumo_cadeia'] = {k: chain[k]['passa'] for k in ('subscricao_mesma', 'notificacao_pos_mudanca',
                                                                  'janela_mista', 'reconciliacao')}
        checks['g1_passa'] = checks['g1_movimento_passa'] and all(checks['resumo_cadeia'].values())
    else:
        checks['g1_pendente'] = ['corrida sem cadeia EIF->NEF->AF (usar --cadeia)']
    (run / 'g1_resultado.json').write_text(json.dumps(checks, indent=1))
    print(json.dumps({'run': run.name, 'resumo': parts, 'g1_movimento_passa': checks['g1_movimento_passa'],
                      'resumo_cadeia': checks.get('resumo_cadeia'), 'g1_passa': checks.get('g1_passa'),
                      'qos_ciclos': {c: {k: q[k] for k in ('uteis_por_s', 'p95_ms', 'intervalo_max_s', 'perdidos',
                                                            'errados', 'passa')}
                                     for c, q in checks['qos_ciclos'].items()},
                      'mudancas': [{k: d[k] for k in ('ciclo', 'sentido', 'ms_aceite_sessao', 'ms_aceite_regras',
                                                      'ms_aceite_confirmado', 'passa')} for d in per_move]},
                     indent=1))


if __name__ == '__main__':
    main()
