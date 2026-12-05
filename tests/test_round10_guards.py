import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "data/local/daban-research-2024-2026"))
sys.path.insert(0, str(ROOT / "scripts"))

from blind_round10_multivar_2024_2025 import buy_cost_rmb, sell_proceeds_rmb
from rule_agent_hybrid_harness import quantize_pit_features, validate_agent_decision


class TestRound10Guards(unittest.TestCase):
    def test_statutory_fees_and_min_commission(self):
        # Small ticket triggers 5 RMB min commission
        notional = 5_000.0
        b_cost = buy_cost_rmb(notional, buy_slip_bps=5.0)
        # 5000 + 5.0 (min comm) + 0.05 (transfer) + 2.5 (5bps slip)
        self.assertAlmostEqual(b_cost, 5007.55, places=2)

        s_proc = sell_proceeds_rmb(notional, sell_slip_bps=15.0)
        # 5000 - 5.0 (min comm) - 2.5 (stamp) - 0.05 (transfer) - 7.5 (15bps slip)
        self.assertAlmostEqual(s_proc, 4984.95, places=2)

        # Large ticket uses 0.025% commission (> 5 RMB)
        large = 100_000.0
        s_large = sell_proceeds_rmb(large, sell_slip_bps=100.0)
        # 100000 - 25 (comm) - 50 (stamp) - 1 (xfer) - 1000 (100bps slip)
        self.assertAlmostEqual(s_large, 98924.0, places=2)

    def test_quantize_pit_features_zero_leakage(self):
        snap = {
            "seal_mins": 17.34,
            "board_pct": 10,
            "open_gap": 0.0312,
            "prev_20d_ret": 0.084,
            "prev_bias20": -0.023,
            "prev_vol_ratio5": 1.37,
            "realtime_theme_cnt": 4,
            "realtime_mkt_touched": 31,
            "prev_theme_zt": 3,
            "was_broken_prev": False,
            # Simulated leaky fields that MUST NOT appear in quantized output
            "code": "600519",
            "date": "2026-10-15",
            "name": "贵州茅台",
            "_eod_sealed": True,
            "concepts": ["白酒"],
        }
        pm = {
            "sh_above_ma10": True,
            "cyb_above_ma10": False,
            "has_vol": True,
            "mood": 63.4,
            "promo_rate": 31.7,
            "dt_cnt": 7,
            "zt_premium": 0.0234,
            "cyb_ret5": -0.012,
            "sh_ret5": 0.018,
        }
        q = quantize_pit_features(snap, pm)
        self.assertEqual(q["seal_min_bucket"], 15)
        self.assertEqual(q["open_gap_pct"], 3.0)
        for banned in ("code", "date", "name", "_eod_sealed", "concepts", "PidType", "eod_turnover"):
            self.assertNotIn(banned, q)

    def test_validate_agent_decision_fail_closed(self):
        valid_keys = {"seal_min_bucket", "open_gap_pct", "rt_theme_cnt"}
        good_buy = {
            "candidate_id": "CAND_1234ABCD",
            "action": "BUY",
            "weight": 0.65,
            "exit_override": "HoldGreen2D",
            "evidence_fields": ["seal_min_bucket", "open_gap_pct"],
            "reason": "Clean setup.",
        }
        dec, err = validate_agent_decision(good_buy, "CAND_1234ABCD", valid_keys)
        self.assertIsNone(err)
        self.assertEqual(dec["action"], "BUY")
        self.assertEqual(dec["weight"], 0.65)

        # Mismatched candidate_id -> fail closed SKIP
        dec, err = validate_agent_decision(good_buy, "CAND_OTHER999", valid_keys)
        self.assertEqual(err, "CANDIDATE_ID_MISMATCH")
        self.assertEqual(dec["action"], "SKIP")
        self.assertEqual(dec["weight"], 0.0)

        # NaN weight -> fail closed SKIP
        bad_nan = {**good_buy, "weight": math.nan}
        dec, err = validate_agent_decision(bad_nan, "CAND_1234ABCD", valid_keys)
        self.assertEqual(err, "INVALID_WEIGHT_TYPE")
        self.assertEqual(dec["action"], "SKIP")

        # Out-of-range weight -> fail closed SKIP
        bad_wt = {**good_buy, "weight": 0.90}
        dec, err = validate_agent_decision(bad_wt, "CAND_1234ABCD", valid_keys)
        self.assertEqual(err, "BUY_WEIGHT_OUT_OF_RANGE")
        self.assertEqual(dec["action"], "SKIP")

        # Hallucinated evidence field -> fail closed SKIP
        bad_ef = {**good_buy, "evidence_fields": ["future_return"]}
        dec, err = validate_agent_decision(bad_ef, "CAND_1234ABCD", valid_keys)
        self.assertEqual(err, "INVALID_EVIDENCE_FIELDS")
        self.assertEqual(dec["action"], "SKIP")

        # Extra key -> fail closed SKIP
        bad_extra = {**good_buy, "extra": 1}
        dec, err = validate_agent_decision(bad_extra, "CAND_1234ABCD", valid_keys)
        self.assertEqual(err, "SCHEMA_KEYS_MISMATCH")
        self.assertEqual(dec["action"], "SKIP")


if __name__ == "__main__":
    unittest.main()
