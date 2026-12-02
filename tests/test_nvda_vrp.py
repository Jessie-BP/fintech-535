import importlib.util
import math
import unittest
from datetime import date, timedelta
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "nvda_vrp", Path(__file__).resolve().parents[1] / "scripts" / "nvda_vrp.py"
)
vrp = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vrp)

TODAY = date(2026, 12, 2)


class VrpTests(unittest.TestCase):
    def test_opra_ric_matches_lseg(self):
        # Verified against LSEG on 2026-12-02.
        self.assertEqual(vrp.opra_ric(date(2027, 1, 15), 155, "C", TODAY), "NVDAA152715500.U")
        self.assertEqual(vrp.opra_ric(date(2027, 1, 15), 155, "P", TODAY), "NVDAM152715500.U")
        self.assertEqual(vrp.opra_ric(date(2026, 11, 20), 180, "P", TODAY), "NVDAW202618000.U^K26")
        self.assertEqual(vrp.opra_ric(date(2026, 11, 20), 180, "C", TODAY), "NVDAK202618000.U^K26")

    def test_monthly_expiries_skip_good_friday(self):
        try:
            import pandas_market_calendars  # noqa: F401
        except ImportError:
            self.skipTest("pandas_market_calendars not installed")
        exps = vrp.monthly_expiries(date(2025, 3, 1), date(2025, 5, 1))
        self.assertIn(date(2025, 3, 21), exps)
        self.assertIn(date(2025, 4, 17), exps)  # Good Friday 2025-04-18
        self.assertNotIn(date(2025, 4, 18), exps)

    def test_pick_expiry_nearest_thirty_days(self):
        exps = [date(2026, 12, 18), date(2027, 1, 15), date(2027, 2, 19)]
        self.assertEqual(vrp.pick_expiry(date(2026, 12, 1), exps), date(2026, 12, 18))  # 17 DTE beats 45
        self.assertEqual(vrp.pick_expiry(date(2026, 12, 4), exps), date(2027, 1, 15))   # 14 DTE loses to 42
        self.assertEqual(vrp.pick_expiry(date(2026, 11, 20), exps), date(2026, 12, 18))
        self.assertIsNone(vrp.pick_expiry(date(2026, 12, 1), [date(2026, 12, 5)]))

    def test_atm_iv_interpolates_call_put_average(self):
        e = date(2027, 1, 15)
        d = date(2026, 12, 1)
        ivs = {
            (vrp.opra_ric(e, 155, "C", TODAY), d): 50.0, (vrp.opra_ric(e, 155, "P", TODAY), d): 52.0,
            (vrp.opra_ric(e, 160, "C", TODAY), d): 48.0, (vrp.opra_ric(e, 160, "P", TODAY), d): 50.0,
        }
        self.assertAlmostEqual(vrp.atm_iv(d, 156.0, e, ivs, TODAY), 51 + (49 - 51) * 0.2)
        # One strike missing: use the other.
        only = {k: v for k, v in ivs.items() if "155" in k[0]}
        self.assertAlmostEqual(vrp.atm_iv(d, 156.0, e, only, TODAY), 51.0)
        self.assertIsNone(vrp.atm_iv(d, 156.0, e, {}, TODAY))

    def test_realized_vol_windows(self):
        days = [date(2026, 1, 1) + timedelta(days=i) for i in range(50)]
        closes = [(d, 100 * math.exp(0.01 * (i % 2))) for i, d in enumerate(days)]  # +-1% alternating
        rv = vrp.realized(closes)
        self.assertIsNone(rv[days[20]]["rv"])
        self.assertIsNotNone(rv[days[21]]["rv"])
        self.assertIsNotNone(rv[days[44]]["rvf"])   # needs the next 5 returns
        self.assertIsNone(rv[days[45]]["rvf"])
        self.assertIsNotNone(rv[days[28]]["rvf21"])
        self.assertIsNone(rv[days[29]]["rvf21"])
        self.assertAlmostEqual(rv[days[21]]["rv"], 0.01 * 1.0247 * math.sqrt(252) * 100, delta=1.0)

    def test_summary_splits_by_trend(self):
        rows = [{"d": f"2026-01-{i:02d}", "iv": 50.0, "rvf": 40.0 if i % 2 else 60.0,
                 "trend": "up" if i % 2 else "down", "c": 1, "rv": 1} for i in range(1, 11)]
        s = vrp.summarize(rows)
        self.assertEqual(s["trend_up"]["mean_spread"], 10.0)
        self.assertEqual(s["trend_down"]["mean_spread"], -10.0)
        self.assertEqual(s["all"]["hit_rate"], 0.5)


if __name__ == "__main__":
    unittest.main()
