"""Per-site energy attribution for the Energy Collector (mode ``site_traffic_share``).

Pure functions, no storage or web framework, so they can be tested in isolation.

Rules (corrections to the reference ``traffic_share`` mode):
- Windows are half-open ``[start, end)``. A traffic sample that is a point in time belongs to
  exactly one window; a sample with an interval is prorated by overlap (uniform bytes in it).
- Energy is split by bytes **within the same site and window**: a camera's share at site S is
  its bytes at S over all bytes at S, times the measured energy of S's outlets in the window.
  A camera that used two sites in one window (mixed window) gets the sum of both parts.
- An energy sample keeps its physical origin (outlet, site). Samples of different outlets never
  replace each other; samples of the same outlet that overlap in time are ambiguous.
- Coverage is explicit. A part whose site energy does not cover the window (or covers it
  ambiguously) abstains; it is never silently replaced by a traffic estimate. An optional
  estimate may be attached, marked as such, keeping the site it stands for.
- Energy of a site with no tracked traffic in the window is reported as residual, not
  attributed to anyone.
- A query with no matching traffic (e.g. a flow filter with no traffic carrying that appId)
  abstains with reason ``no_traffic`` instead of returning an idle estimate.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta


@dataclass
class Traffic:
    supi: str
    site: str
    start: datetime
    end: datetime          # == start for a point sample
    tx_bytes: int
    rx_bytes: int
    dnn: str | None = None
    snssai: str | None = None
    appId: str | None = None
    pduSessionId: str | None = None
    ue_ip: str | None = None
    counter_reset: bool = False

    @property
    def total(self) -> int:
        return self.tx_bytes + self.rx_bytes


@dataclass
class Energy:
    site: str
    outlet: str
    start: datetime
    end: datetime
    joules: float
    source: str = 'external_wattmeter'
    metric: str = 'measured_energy'
    meta: dict = field(default_factory=dict)


def _sec(a: datetime, b: datetime) -> float:
    return (b - a).total_seconds()


def traffic_fraction(t: Traffic, w0: datetime, w1: datetime) -> float:
    """Fraction of the sample's bytes that falls in [w0, w1)."""
    if t.end <= t.start:
        return 1.0 if w0 <= t.start < w1 else 0.0
    o0, o1 = max(t.start, w0), min(t.end, w1)
    if o1 <= o0:
        return 0.0
    return _sec(o0, o1) / _sec(t.start, t.end)


def matches(t: Traffic, supi=None, dnn=None, snssai=None, appId=None, pduSessionId=None) -> bool:
    for want, have in ((supi, t.supi), (dnn, t.dnn), (snssai, t.snssai), (appId, t.appId),
                       (pduSessionId, t.pduSessionId)):
        if want is not None and want != have:
            return False
    return True


def site_bytes(traffic: list[Traffic], site: str, w0: datetime, w1: datetime, **flt) -> tuple[float, float]:
    tx = rx = 0.0
    for t in traffic:
        if t.site != site or not matches(t, **flt):
            continue
        f = traffic_fraction(t, w0, w1)
        tx += t.tx_bytes * f
        rx += t.rx_bytes * f
    return tx, rx


def outlet_energy(samples: list[Energy], w0: datetime, w1: datetime) -> dict:
    """Energy of one outlet in [w0, w1), prorated (uniform power within each sample window).
    coverage = covered seconds / window seconds; overlapping samples make the result ambiguous."""
    span = _sec(w0, w1)
    parts = []
    for s in samples:
        o0, o1 = max(s.start, w0), min(s.end, w1)
        if o1 > o0 and s.end > s.start:
            parts.append((o0, o1, s))
    parts.sort(key=lambda p: (p[0], p[1]))
    joules = 0.0
    covered_us = 0  # integer microseconds: a float sum of pieces can land just under the window
    ambiguous = False
    last = w0
    for o0, o1, s in parts:
        if o0 < last:
            ambiguous = True
            o0 = last
            if o1 <= o0:
                continue
        joules += s.joules * _sec(o0, o1) / _sec(s.start, s.end)
        covered_us += (o1 - o0) // timedelta(microseconds=1)
        last = o1
    span_us = (w1 - w0) // timedelta(microseconds=1)
    return {'joules': joules, 'coverage': covered_us / span_us if span_us > 0 else 0.0, 'ambiguous': ambiguous,
            'inputs': len(parts)}


def site_energy(energy: list[Energy], site: str, outlets: list[str], w0: datetime, w1: datetime) -> dict:
    """All outlets of a site must cover the window; site coverage is the smallest outlet coverage."""
    per = {}
    for o in outlets:
        per[o] = outlet_energy([e for e in energy if e.site == site and e.outlet == o], w0, w1)
    if not per:
        return {'joules': 0.0, 'coverage': 0.0, 'ambiguous': False, 'outlets': {}}
    return {'joules': sum(p['joules'] for p in per.values()),
            'coverage': min(p['coverage'] for p in per.values()),
            'ambiguous': any(p['ambiguous'] for p in per.values()),
            'outlets': per}


def attribute(supi: str, w0: datetime, w1: datetime, traffic: list[Traffic], energy: list[Energy],
              site_outlets: dict[str, list[str]], min_coverage: float = 1.0, estimator=None,
              **flt) -> dict:
    """Energy of ``supi`` (optionally filtered by dnn/snssai/appId/pduSessionId) in [w0, w1).

    Returns a dict with ``energy`` (J, or None when abstaining), ``abstained``, ``reason``,
    ``parts`` per site, ``residual`` per site, ``txBytes``/``rxBytes`` and provenance.
    ``estimator(tx, rx, seconds)`` gives an optional marked estimate for abstaining parts.
    """
    parts, residual = [], []
    tx_all = rx_all = 0.0
    abstain_reasons = []
    for site, outlets in site_outlets.items():
        tx, rx = site_bytes(traffic, site, w0, w1, supi=supi, **flt)
        ttx, trx = site_bytes(traffic, site, w0, w1)
        se = site_energy(energy, site, outlets, w0, w1)
        total = ttx + trx
        if total <= 0:
            residual.append({'site': site, 'energy': round(se['joules'], 6), 'coverage': round(se['coverage'], 6),
                             'outlets': sorted(se['outlets'])})
            continue
        sel = tx + rx
        if sel <= 0:
            continue
        tx_all += tx
        rx_all += rx
        part = {'site': site, 'outlets': sorted(se['outlets']), 'selectedBytes': round(sel, 3),
                'siteBytes': round(total, 3), 'ratio': round(sel / total, 6),
                'siteEnergy': round(se['joules'], 6), 'coverage': round(se['coverage'], 6),
                'ambiguous': se['ambiguous']}
        if se['ambiguous'] or se['coverage'] < min_coverage:
            part['energy'] = None
            part['abstained'] = True
            part['reason'] = 'ambiguous_energy' if se['ambiguous'] else 'coverage'
            abstain_reasons.append(part['reason'])
            if estimator is not None:
                part['estimate'] = {'energy': round(estimator(tx, rx, _sec(w0, w1)), 6),
                                    'source': 'traffic-estimator', 'standsForSite': site}
        else:
            part['energy'] = round(se['joules'] * sel / total, 6)
            part['abstained'] = False
            part['source'] = 'external_wattmeter'
        parts.append(part)
    out = {'supi': supi, 'start': w0, 'end': w1, 'txBytes': round(tx_all), 'rxBytes': round(rx_all),
           'parts': parts, 'residual': residual, 'minCoverage': min_coverage}
    if not parts:
        out.update(energy=None, abstained=True, reason='no_traffic')
    elif abstain_reasons:
        out.update(energy=None, abstained=True, reason=abstain_reasons[0])
    else:
        out.update(energy=round(sum(p['energy'] for p in parts), 6), abstained=False, reason=None)
    out['mixedWindow'] = len(parts) > 1
    return out


def deltas_from_counters(prev: dict | None, cur: dict) -> dict:
    """Byte delta between two cumulative counter readings {'tx':..,'rx':..}.
    A counter that went backwards was reset (rule replaced): the delta is the new reading."""
    if prev is None:
        return {'tx': 0, 'rx': 0, 'reset': False, 'first': True}
    out = {'reset': False, 'first': False}
    for k in ('tx', 'rx'):
        d = cur[k] - prev[k]
        if d < 0:
            out['reset'] = True
            d = cur[k]
        out[k] = d
    return out
