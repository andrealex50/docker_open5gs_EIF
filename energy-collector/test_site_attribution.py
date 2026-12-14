"""Tests for site_attribution (corrected per-site mode). Synthetic data only.

Each class mirrors one situation of the reference characterisation (A-G) and states the
corrected behaviour, plus resets and the mixed window of a camera move.
"""
import unittest
from datetime import datetime, timedelta, timezone

import site_attribution as sa

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def t(s):
    return T0 + timedelta(seconds=s)


def tr(supi='cam1', site='A', a=3, b=None, tx=1_000_000, rx=0, **kw):
    return sa.Traffic(supi=supi, site=site, start=t(a), end=t(a if b is None else b), tx_bytes=tx,
                      rx_bytes=rx, dnn='video', snssai='1', **kw)


def en(j, a=0, b=10, site='A', outlet='17'):
    return sa.Energy(site=site, outlet=outlet, start=t(a), end=t(b), joules=j)


OUT = {'A': ['17'], 'B': ['21']}


def rep(traffic, energy, a=0, b=10, supi='cam1', **kw):
    return sa.attribute(supi, t(a), t(b), traffic, energy, OUT, **kw)


class A_Boundary(unittest.TestCase):
    def test_point_sample_on_boundary_counts_once(self):
        x = [tr(a=10)]
        got = [rep(x, [], a, b)['txBytes'] for a, b in [(0, 10), (10, 20), (0, 20)]]
        self.assertEqual(got, [0, 1_000_000, 1_000_000])

    def test_interval_sample_is_prorated(self):
        x = [tr(a=5, b=15)]
        self.assertEqual(rep(x, [])['txBytes'], 500_000)
        self.assertEqual(rep(x, [], 10, 20)['txBytes'], 500_000)


class B_PerSite(unittest.TestCase):
    def test_other_site_traffic_does_not_dilute(self):
        e = [en(100), en(80, site='B', outlet='21')]
        before = rep([tr()], e)['energy']
        after = rep([tr(), tr(supi='cam2', site='B')], e)['energy']
        self.assertEqual([before, after], [100.0, 100.0])

    def test_same_site_traffic_shares(self):
        e = [en(100)]
        self.assertEqual(rep([tr(), tr(supi='cam2')], e)['energy'], 50.0)

    def test_residual_of_idle_site(self):
        r = rep([tr()], [en(100), en(80, site='B', outlet='21')])
        self.assertEqual(r['residual'], [{'site': 'B', 'energy': 80.0, 'coverage': 1.0, 'outlets': ['21']}])


class CD_Coverage(unittest.TestCase):
    def test_partial_coverage_abstains_and_keeps_origin(self):
        r = rep([tr()], [en(40, b=5)], estimator=lambda tx, rx, s: 1.3)
        self.assertTrue(r['abstained'])
        self.assertIsNone(r['energy'])
        self.assertEqual(r['reason'], 'coverage')
        p = r['parts'][0]
        self.assertEqual(p['coverage'], 0.5)
        self.assertEqual(p['estimate'], {'energy': 1.3, 'source': 'traffic-estimator', 'standsForSite': 'A'})

    def test_full_coverage_reports_measured_source(self):
        r = rep([tr()], [en(1.3)])
        self.assertFalse(r['abstained'])
        self.assertEqual((r['parts'][0]['source'], r['energy']), ('external_wattmeter', 1.3))

    def test_adjacent_samples_cover(self):
        r = rep([tr()], [en(40, 0, 5), en(60, 5, 10)])
        self.assertEqual((r['energy'], r['parts'][0]['coverage']), (100.0, 1.0))

    def test_overlapping_samples_same_outlet_are_ambiguous(self):
        r = rep([tr()], [en(40, 0, 6), en(60, 5, 10)])
        self.assertEqual((r['abstained'], r['reason']), (True, 'ambiguous_energy'))


class E_TwoOutlets(unittest.TestCase):
    def test_two_outlets_same_window_both_kept(self):
        out = {'A': ['17', '18']}
        e = [en(100, outlet='17'), en(200, outlet='18')]
        r = sa.attribute('cam1', t(0), t(10), [tr()], e, out)
        self.assertEqual(r['energy'], 300.0)
        self.assertEqual(r['parts'][0]['outlets'], ['17', '18'])

    def test_missing_outlet_of_site_abstains(self):
        out = {'A': ['17', '18']}
        r = sa.attribute('cam1', t(0), t(10), [tr()], [en(100, outlet='17')], out)
        self.assertEqual((r['abstained'], r['reason']), (True, 'coverage'))


class F_FlowFilter(unittest.TestCase):
    def test_flow_query_without_matching_traffic_abstains(self):
        r = rep([tr()], [en(100)], appId='video-core')
        self.assertEqual((r['abstained'], r['reason'], r['energy']), (True, 'no_traffic', None))

    def test_session_query_still_measured(self):
        self.assertEqual(rep([tr()], [en(100)])['energy'], 100.0)


class G_Control(unittest.TestCase):
    def test_matching_appid(self):
        self.assertEqual(rep([tr(appId='video-core')], [en(100)], appId='video-core')['energy'], 100.0)


class MixedWindow(unittest.TestCase):
    def test_camera_on_two_sites_in_one_window(self):
        # cam1 on A for [0,4) then on B for [6,10); cam2 stays on A all window
        x = [tr(a=0, b=4, tx=400), tr(supi='cam2', a=0, b=10, tx=600),
             tr(site='B', a=6, b=10, tx=400)]
        e = [en(100), en(50, site='B', outlet='21')]
        r = rep(x, e)
        self.assertTrue(r['mixedWindow'])
        by = {p['site']: p['energy'] for p in r['parts']}
        self.assertEqual(by, {'A': 40.0, 'B': 50.0})
        self.assertEqual(r['energy'], 90.0)
        self.assertEqual(r['txBytes'], 800)


class Resets(unittest.TestCase):
    def test_counter_reset(self):
        self.assertEqual(sa.deltas_from_counters({'tx': 100, 'rx': 50}, {'tx': 30, 'rx': 70}),
                         {'tx': 30, 'rx': 20, 'reset': True, 'first': False})

    def test_first_reading(self):
        self.assertEqual(sa.deltas_from_counters(None, {'tx': 100, 'rx': 50})['first'], True)

    def test_normal(self):
        d = sa.deltas_from_counters({'tx': 100, 'rx': 50}, {'tx': 130, 'rx': 50})
        self.assertEqual((d['tx'], d['rx'], d['reset']), (30, 0, False))


if __name__ == '__main__':
    unittest.main()


class CoverageRoundingTest(unittest.TestCase):
    def test_full_coverage_at_any_offset(self):
        # pieces of 1 s samples summed as floats used to land just under 1.0 (spurious 'coverage')
        t0 = datetime(2026, 12, 14, 2, 9, 0, tzinfo=timezone.utc)
        e = [sa.Energy(site='A', outlet='17', start=t0 + timedelta(seconds=i), end=t0 + timedelta(seconds=i + 1),
                    joules=10.0, source='external_wattmeter', metric='measured_energy', meta={}) for i in range(30)]
        for us in range(0, 1000000, 7919):
            w0 = t0 + timedelta(seconds=2, microseconds=us)
            self.assertEqual(sa.outlet_energy(e, w0, w0 + timedelta(seconds=10))['coverage'], 1.0)
