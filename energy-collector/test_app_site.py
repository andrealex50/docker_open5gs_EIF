"""End-to-end tests of the site_traffic_share mode through the collector's own handlers
(in-memory storage, synthetic data only)."""
import os
import unittest
from unittest.mock import patch

ENV = dict(ENERGY_COLLECTOR_STORAGE="memory", ENERGY_SOURCE="external_wattmeter",
           ENERGY_ATTRIBUTION_MODE="site_traffic_share", ENERGY_SITE_OUTLETS="A:17;B:21",
           POWERAPI_COMPARISON_ENABLED="false", EXTERNAL_ENERGY_SOURCE="external_wattmeter",
           EXTERNAL_ENERGY_METRIC="measured_energy")

with patch.dict(os.environ, ENV):
    import app


def t(s):
    return f"2026-01-01T00:00:{s:02d}Z"


class SiteModeApp(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, ENV)
        self.env.start()
        for store in (app.traffic_samples, app.external_energy_samples, app.energy_source_samples,
                      app.energy_attributions, app.ue_mapping_history):
            store.clear()
        app.ue_mappings.clear()

    def tearDown(self):
        self.env.stop()

    def traffic(self, ue="cam1", site="A", a=3, b=None, tx=1_000_000, ue_ip=None, app_id=None):
        return app.add_traffic_sample(app.TrafficSample(
            supi=ue if ue_ip is None else None, ue_ip=ue_ip, site=site, tx_bytes=tx, rx_bytes=0,
            dnn="video", snssai="1", appId=app_id, timestamp=t(a),
            window_start=t(a) if b is not None else None, window_end=t(b) if b is not None else None))

    def energy(self, value, a=0, b=10, outlet="17"):
        app.add_external_energy_source_sample(app.ExternalEnergySample(
            window_start=t(a), window_end=t(b), value=value, metadata={"outlet": outlet}))

    def report(self, a=0, b=10, ue="cam1", app_id=None):
        return app.get_energy_report(event="PDU_SESSION_ENERGY", start=t(a), end=t(b), supi=ue,
                                     dnn="video", snssai="1", appId=app_id, flowDescs=None)

    def test_two_outlets_same_window_are_both_stored(self):
        self.energy(100, outlet="17")
        self.energy(200, outlet="21")
        self.assertEqual(sorted((s["metadata"]["outlet"], s["value"]) for s in app.external_energy_samples),
                         [("17", 100.0), ("21", 200.0)])

    def test_resubmitted_sample_of_same_outlet_replaces(self):
        self.energy(100)
        self.energy(110)
        self.assertEqual([s["value"] for s in app.external_energy_samples], [110.0])

    def test_per_site_share_and_residual(self):
        self.traffic()
        self.traffic(ue="cam2", site="B")
        self.energy(100, outlet="17")
        self.energy(80, outlet="21")
        r = self.report()
        self.assertEqual(r["energyInfo"]["energy"], 100.0)
        self.assertEqual(r["source"], "external_wattmeter")
        self.assertFalse(r["attribution"]["abstained"])

    def test_abstention_has_no_energy_field(self):
        self.traffic()
        self.energy(40, b=5)
        r = self.report()
        self.assertNotIn("energyInfo", r)
        self.assertEqual((r["source"], r["attribution"]["reason"]), ("abstention", "coverage"))
        self.assertIn("estimate", r["attribution"]["parts"][0])

    def test_flow_query_without_traffic_abstains(self):
        self.traffic()
        self.energy(100)
        r = self.report(app_id="video-core")
        self.assertNotIn("energyInfo", r)
        self.assertEqual(r["attribution"]["reason"], "no_traffic")

    def test_half_open_boundary(self):
        self.traffic(a=10)
        self.energy(100, 0, 10)
        self.energy(100, 10, 20)
        self.assertEqual([self.report(0, 10)["txBytes"], self.report(10, 20)["txBytes"]], [0, 1_000_000])

    def test_site_required_in_site_mode(self):
        with self.assertRaises(app.HTTPException):
            app.add_traffic_sample(app.TrafficSample(supi="cam1", tx_bytes=1, rx_bytes=0, timestamp=t(1)))

    def test_ip_reuse_resolved_by_mapping_history(self):
        # 10.0.0.5 belongs to cam1 until t=4, then cam1 moves to .6 and cam2 gets .5 at t=6
        app.upsert_ue_mapping(app.UeMapping(supi="cam1", ue_ip="10.0.0.5", timestamp=t(0), site="A"))
        app.upsert_ue_mapping(app.UeMapping(supi="cam1", ue_ip="10.0.0.6", timestamp=t(4), site="B"))
        app.upsert_ue_mapping(app.UeMapping(supi="cam2", ue_ip="10.0.0.5", timestamp=t(6), site="A"))
        a = self.traffic(ue_ip="10.0.0.5", a=1, b=3)["sample"].supi
        b = self.traffic(ue_ip="10.0.0.5", a=7, b=9)["sample"].supi
        self.assertEqual((a, b), ("cam1", "cam2"))
        hist = app.get_ue_mapping_history(supi="cam1")
        self.assertEqual([h["ue_ip"] for h in hist], ["10.0.0.5", "10.0.0.6"])

    def test_mixed_window_through_handlers(self):
        self.traffic(a=0, b=4, tx=400)
        self.traffic(ue="cam2", a=0, b=10, tx=600)
        self.traffic(site="B", a=6, b=10, tx=400)
        self.energy(100, outlet="17")
        self.energy(50, outlet="21")
        r = self.report()
        self.assertEqual(r["energyInfo"]["energy"], 90.0)
        self.assertTrue(r["attribution"]["mixedWindow"])


if __name__ == "__main__":
    unittest.main()
