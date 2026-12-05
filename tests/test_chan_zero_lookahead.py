"""
Zero-Lookahead ("不开天眼") Future-Perturbation Unit Tests for OnlineChanEngine.
Verifies that for EVERY bar `t`, mutating all future bars `> t` under 5 adversarial
futures (P1 full, P2 crash, P3 rally, P4 inclusion storm, P5 suspended/gaps) produces
100% bit-identical fractals, locked strokes, active stroke, Zhongshus, MACD, and signals at `t`.
"""
from __future__ import annotations

import hashlib
import json
import math
import unittest

from stock_rsi.chan import OnlineChanEngine, OnlineWeeklyAggregator


def _make_rich_fixture() -> list[dict]:
    """Build a synthetic 120-bar fixture covering inclusions, fractals, strokes, Zhongshu, 1B/2B/3B, and suspensions."""
    bars = []
    # Piecewise price trajectory with waves, consolidation hub, breakout, pullback, and inclusions
    closes = []
    px = 20.0
    # Wave 1 down (0..18)
    for i in range(18):
        px *= 0.985 if i % 3 != 0 else 1.005
        closes.append(px)
    # Wave 2 up (18..32)
    for i in range(14):
        px *= 1.022 if i % 4 != 0 else 0.992
        closes.append(px)
    # Wave 3 down into hub (32..46)
    for i in range(14):
        px *= 0.982 if i % 4 != 0 else 1.006
        closes.append(px)
    # Wave 4 up inside hub (46..60)
    for i in range(14):
        px *= 1.018 if i % 4 != 0 else 0.994
        closes.append(px)
    # Wave 5 breakout above hub (60..76)
    for i in range(16):
        px *= 1.028 if i % 5 != 0 else 0.995
        closes.append(px)
    # Wave 6 pullback staying above ZG (76..88) -> 3B
    for i in range(12):
        px *= 0.990 if i % 3 != 0 else 1.004
        closes.append(px)
    # Wave 7 rally (88..110)
    for i in range(22):
        px *= 1.020 if i % 4 != 0 else 0.993
        closes.append(px)

    for i, c in enumerate(closes):
        o = round(c * (0.995 if i % 2 == 0 else 1.005), 2)
        h = round(max(o, c) * (1.025 if i % 5 == 0 else 1.012), 2)
        l = round(min(o, c) * (0.975 if i % 5 == 0 else 0.988), 2)
        vol = 0.0 if i in (25, 68) else 1_000_000.0 * (1.0 + 0.2 * math.sin(i))
        # Inject explicit mutual inclusion pairs at i=10, 40, 72
        if i in (10, 40, 72) and bars:
            h = round(bars[-1]["high"] * 0.995, 2)
            l = round(bars[-1]["low"] * 1.005, 2)
            o = round((h + l) / 2.0, 2)
            c = round((h + l) / 2.0, 2)
        bars.append({
            "date": f"2024-{(i // 20) + 1:02d}-{(i % 20) + 1:02d}",
            "open": o, "close": round(c, 2), "high": max(h, o, round(c, 2)),
            "low": min(l, o, round(c, 2)), "volume": vol,
        })
    return bars


def _snapshot_at(bars: list[dict], target_t: int) -> tuple[str, dict]:
    eng = OnlineChanEngine(min_bars_after_reset=20)
    snap_t = None
    for i, b in enumerate(bars):
        out = eng.step(b)
        if i == target_t:
            snap_t = {
                "merged": [(m.m_idx, round(m.high, 4), round(m.low, 4), m.direction, m.start_raw_idx, m.end_raw_idx, m.extreme_raw_idx) for m in eng.merged],
                "fractals": [(f.kind, f.pivot_m_idx, f.pivot_raw_idx, f.confirm_raw_idx, round(f.pivot_price, 4)) for f in eng.confirmed_fractals],
                "locked_strokes": [(s.direction, s.start.pivot_raw_idx, s.end.pivot_raw_idx, s.confirm_raw_idx, s.lock_raw_idx) for s in eng.locked_strokes],
                "active_stroke": None if eng.active_stroke is None else (eng.active_stroke.direction, eng.active_stroke.start.pivot_raw_idx, eng.active_stroke.end.pivot_raw_idx, eng.active_stroke.confirm_raw_idx),
                "zhongshus": [(round(z.zd, 4), round(z.zg, 4), z.start_stroke_idx, z.end_stroke_idx, z.confirm_raw_idx, z.closed) for z in eng.zhongshus],
                "macd": (round(out["dif"], 6), round(out["dea"], 6), round(out["hist"], 6)),
                "signals": [(s.kind, s.confirm_raw_idx, s.earliest_exec_raw_idx, s.pivot_raw_idx, round(s.stop_price, 4), s.strong_fractal, round(s.vol_ratio_pullback, 4), s.hist_rising) for s in out["signals"]],
            }
            break
    assert snap_t is not None
    digest = hashlib.sha256(json.dumps(snap_t, sort_keys=True).encode()).hexdigest()
    return digest, snap_t


class TestChanZeroLookahead(unittest.TestCase):
    def test_five_adversarial_future_perturbations_bit_identical(self):
        bars = _make_rich_fixture()
        n = len(bars)

        # Verify fixture actually generates fractals, locked strokes, and Zhongshus
        _, final_snap = _snapshot_at(bars, n - 1)
        self.assertGreater(len(final_snap["fractals"]), 6)
        self.assertGreater(len(final_snap["locked_strokes"]), 3)
        self.assertGreater(len(final_snap["zhongshus"]), 0)

        # Test EVERY bar t across 5 adversarial futures
        total_signals_seen = 0
        for t in range(0, n - 1):
            base_hash, base_snap = _snapshot_at(bars[: t + 1], t)
            total_signals_seen += len(base_snap["signals"])

            # Structural causality assertions at bar t
            for _, _, piv_idx, conf_idx, _ in base_snap["fractals"]:
                self.assertLessEqual(conf_idx, t)
                self.assertGreaterEqual(conf_idx, piv_idx + 1)
            for _, _, _, conf_idx, lock_idx in base_snap["locked_strokes"]:
                self.assertLessEqual(lock_idx, t)
                self.assertLessEqual(conf_idx, lock_idx)
            for _, _, _, _, zs_conf, _ in base_snap["zhongshus"]:
                self.assertLessEqual(zs_conf, t)
            for _, conf_idx, exec_idx, _, _, _, _, _ in base_snap["signals"]:
                self.assertEqual(conf_idx, t)
                self.assertEqual(exec_idx, t + 1)

            # P1: Full unperturbed future
            h1, _ = _snapshot_at(bars, t)
            self.assertEqual(base_hash, h1, f"P1 lookahead leak at t={t}")

            # P2: Limit-down crash (-10% daily)
            cpx = bars[t]["close"]
            p2 = list(bars[: t + 1])
            for k in range(1, 16):
                cpx = round(cpx * 0.90, 2)
                p2.append({"date": f"2025-01-{k:02d}", "open": cpx, "close": cpx, "high": cpx, "low": cpx, "volume": 5e5})
            h2, _ = _snapshot_at(p2, t)
            self.assertEqual(base_hash, h2, f"P2 crash leak at t={t}")

            # P3: Limit-up rally (+10% daily)
            cpx = bars[t]["close"]
            p3 = list(bars[: t + 1])
            for k in range(1, 16):
                cpx = round(cpx * 1.10, 2)
                p3.append({"date": f"2025-02-{k:02d}", "open": cpx, "close": cpx, "high": cpx, "low": cpx, "volume": 5e5})
            h3, _ = _snapshot_at(p3, t)
            self.assertEqual(base_hash, h3, f"P3 rally leak at t={t}")

            # P4: Inclusion storm
            p4 = list(bars[: t + 1])
            hi, lo = bars[t]["high"], bars[t]["low"]
            for k in range(1, 12):
                p4.append({"date": f"2025-03-{k:02d}", "open": (hi + lo) / 2, "close": (hi + lo) / 2, "high": hi * 0.999, "low": lo * 1.001, "volume": 5e5})
            h4, _ = _snapshot_at(p4, t)
            self.assertEqual(base_hash, h4, f"P4 inclusion storm leak at t={t}")

            # P5: Suspended + gap future
            p5 = list(bars[: t + 1])
            for k in range(1, 10):
                p5.append({"date": f"2025-04-{k:02d}", "open": bars[t]["close"], "close": bars[t]["close"], "high": bars[t]["close"], "low": bars[t]["close"], "volume": 0.0})
            h5, _ = _snapshot_at(p5, t)
            self.assertEqual(base_hash, h5, f"P5 suspended future leak at t={t}")

        self.assertGreater(total_signals_seen, 0, "Fixture must fire at least one Chan signal")

    def test_online_weekly_aggregator_zero_lookahead(self):
        agg = OnlineWeeklyAggregator()
        # Week 1: 2024-01-02 (Tue) .. 2024-01-05 (Fri) -> nothing emitted until Week 2 starts!
        w_days = [
            {"date": "2024-01-02", "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "volume": 1000.0},
            {"date": "2024-01-03", "open": 10.2, "high": 11.0, "low": 10.1, "close": 10.8, "volume": 1200.0},
            {"date": "2024-01-05", "open": 10.8, "high": 10.9, "low": 10.4, "close": 10.6, "volume": 900.0},
        ]
        for b in w_days:
            self.assertIsNone(agg.step(b))
        # Week 2 Monday arrives -> Week 1 finalized bar emitted!
        w1 = agg.step({"date": "2024-01-08", "open": 10.7, "high": 12.0, "low": 10.7, "close": 11.8, "volume": 2000.0})
        self.assertIsNotNone(w1)
        self.assertEqual(w1["date"], "2024-01-05")
        self.assertEqual(w1["open"], 10.0)
        self.assertEqual(w1["high"], 11.0)
        self.assertEqual(w1["low"], 9.8)
        self.assertEqual(w1["close"], 10.6)
        self.assertEqual(w1["volume"], 3100.0)

    def test_ca_jump_hard_resets_chan_state(self):
        bars = _make_rich_fixture()
        eng = OnlineChanEngine(min_bars_after_reset=20)
        for b in bars[:50]:
            eng.step(b)
        self.assertGreater(eng.valid_bars_since_reset, 30)
        self.assertGreater(len(eng.merged), 10)
        # Inject corporate-action jump -> must hard-reset state
        ca_bar = {**bars[50], "is_ca_jump": True}
        out = eng.step(ca_bar)
        self.assertEqual(out["valid_bars_since_reset"], 1)
        self.assertEqual(len(eng.merged), 1)
        self.assertEqual(len(eng.locked_strokes), 0)
        self.assertEqual(len(eng.zhongshus), 0)
        self.assertEqual(out["signals"], [])


if __name__ == "__main__":
    unittest.main()
