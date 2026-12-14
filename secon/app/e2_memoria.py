#!/usr/bin/env python3
"""E2 in memory (synthetic data, identified as such): controls B and C/D on the collector's own
handlers, in the reference mode (traffic_share) and in the per-site mode (site_traffic_share).

  B: 100 J and two emitters of 1 000 000 bytes in [0, 10) s; same site, then different sites.
     Requirement: A's share must not fall because of traffic that is only at B.
  C: 1 000 000 bytes in 10 s; 40 J injected only for the first 5 s (incomplete coverage).
  D: same traffic; 1.3 J injected over the whole 10 s (external input deliberately equal to the
     reference estimate of C).
  Compared: what each consumer receives (energy, source, abstention, provenance) for C and D.

Usage: e2_memoria.py COLLECTOR_DIR OUT_JSON
"""
import importlib
import json
import os
import sys
from unittest.mock import patch

BASE = dict(ENERGY_COLLECTOR_STORAGE='memory', ENERGY_SOURCE='external_wattmeter',
            POWERAPI_COMPARISON_ENABLED='false', EXTERNAL_ENERGY_SOURCE='external_wattmeter',
            EXTERNAL_ENERGY_METRIC='measured_energy', ENERGY_SITE_OUTLETS='A:17;B:21')
MODES = {'referencia': dict(BASE, ENERGY_ATTRIBUTION_MODE='traffic_share'),
         'por_site': dict(BASE, ENERGY_ATTRIBUTION_MODE='site_traffic_share')}


def t(s):
    return f'2026-01-01T00:00:{s:02d}Z'


def run(app, env, scenario):
    for store in (app.traffic_samples, app.external_energy_samples, app.energy_source_samples,
                  app.energy_attributions, app.ue_mapping_history):
        store.clear()
    app.ue_mappings.clear()
    site_mode = env['ENERGY_ATTRIBUTION_MODE'] == 'site_traffic_share'

    def traffic(ue, site, tx=1_000_000):
        kw = dict(supi=ue, tx_bytes=tx, rx_bytes=0, dnn='video', snssai='1', timestamp=t(5))
        if site_mode:
            kw.update(site=site, window_start=t(0), window_end=t(10))
        app.add_traffic_sample(app.TrafficSample(**kw))

    def energy(v, a, b, outlet):
        md = {'outlet': outlet} if site_mode else {}
        app.add_external_energy_source_sample(app.ExternalEnergySample(window_start=t(a), window_end=t(b), value=v,
                                                                       metadata=md))

    def report(ue):
        r = app.get_energy_report(event='PDU_SESSION_ENERGY', start=t(0), end=t(10), supi=ue, dnn='video',
                                  snssai='1', appId=None, flowDescs=None)
        r = json.loads(json.dumps(r, default=str))
        return {'energia_J': (r.get('energyInfo') or {}).get('energy'), 'fonte': r.get('source'),
                'abstencao': (r.get('attribution') or {}).get('abstained'),
                'razao': (r.get('attribution') or {}).get('reason'),
                'estimativa_marcada': [p.get('estimate') for p in (r.get('attribution') or {}).get('parts', [])
                                       if p.get('estimate')], 'bruto': r}

    if scenario == 'B_mesmo_site':
        traffic('camA', 'A')
        traffic('camB', 'A')
        energy(100, 0, 10, '17')
        return {'camA': report('camA'), 'camB': report('camB')}
    if scenario == 'B_sites_diferentes':
        traffic('camA', 'A')
        traffic('camB', 'B')
        energy(100, 0, 10, '17')
        energy(100, 0, 10, '21')
        return {'camA': report('camA'), 'camB': report('camB')}
    if scenario == 'B_so_A':
        traffic('camA', 'A')
        energy(100, 0, 10, '17')
        energy(100, 0, 10, '21')
        return {'camA': report('camA')}
    if scenario == 'C':
        traffic('cam', 'A')
        energy(40, 0, 5, '17')
        return {'cam': report('cam')}
    if scenario == 'D':
        traffic('cam', 'A')
        energy(1.3, 0, 10, '17')
        return {'cam': report('cam')}


def main():
    sys.path.insert(0, sys.argv[1])
    out = {'dados': 'sinteticos', 'cenarios': {}}
    for mode, env in MODES.items():
        with patch.dict(os.environ, env):
            if 'app' in sys.modules:
                app = importlib.reload(sys.modules['app'])
            else:
                import app
            for sc in ('B_mesmo_site', 'B_so_A', 'B_sites_diferentes', 'C', 'D'):
                out['cenarios'].setdefault(sc, {})[mode] = run(app, env, sc)
    chk = {}
    ref, site = out['cenarios'], out['cenarios']
    a_alone = site['B_so_A']['por_site']['camA']['energia_J']
    a_mixed = site['B_sites_diferentes']['por_site']['camA']['energia_J']
    chk['por_site_quota_A_nao_cai_por_B'] = a_alone is not None and a_mixed is not None and a_mixed >= a_alone - 1e-9
    r_alone = ref['B_so_A']['referencia']['camA']['energia_J']
    r_mixed = ref['B_sites_diferentes']['referencia']['camA']['energia_J']
    chk['referencia_quota_A_nao_cai_por_B'] = r_alone is not None and r_mixed is not None and r_mixed >= r_alone - 1e-9
    c_ref, d_ref = ref['C']['referencia']['cam'], ref['D']['referencia']['cam']
    chk['referencia_C_e_D_indistinguiveis'] = (c_ref['energia_J'], c_ref['fonte']) == (d_ref['energia_J'], d_ref['fonte'])
    c_s, d_s = site['C']['por_site']['cam'], site['D']['por_site']['cam']
    chk['por_site_C_abstem'] = c_s['energia_J'] is None and bool(c_s['abstencao'])
    chk['por_site_D_medido'] = d_s['energia_J'] == 1.3 and d_s['fonte'] == 'external_wattmeter'
    out['verificacoes'] = chk
    json.dump(out, open(sys.argv[2], 'w'), indent=1, default=str)
    for sc, v in out['cenarios'].items():
        for mode, r in v.items():
            print(sc, mode, {k: (x['energia_J'], x['fonte'], x['abstencao'], x['razao']) for k, x in r.items()})
    print(json.dumps(chk, indent=1))


if __name__ == '__main__':
    main()
