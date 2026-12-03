"""Behavior & anti-cheating future-perturbation tests for stock_rsi.daban."""
import datetime
import unittest
from decimal import Decimal

from stock_rsi.daban import (
    DabanSkill,
    TZ8,
    build_day_union_events,
    build_decision_snapshot,
    calc_limit_down,
    calc_limit_up,
    evaluate_skill_on_snapshot,
    prepare_market_context,
    run_daban_backtest,
)


def _ts(day: str, hhmmss: str) -> int:
    return int(datetime.datetime.strptime(f"{day} {hhmmss}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ8).timestamp())


def _synthetic_ctx():
    days = [
        "2025-01-02", "2025-01-03", "2025-01-06", "2025-01-07",
        "2025-01-08", "2025-01-09", "2025-01-10", "2025-01-13",
    ]
    indices = {
        "sh000001": [[d, 3000, 3010, 3020, 2990, 1000000] for d in days],
        "sz399001": [[d, 10000, 10050, 10100, 9950, 1000000] for d in days],
        "sz399006": [[d, 2000, 2010, 2020, 1990, 500000] for d in days],
    }
    # 3 stocks with 5 prior bars before 2025-01-09:
    # 000001: seals at 09:35 on 2025-01-09 and stays sealed (PidType=1)
    # 000002: seals at 09:40 on 2025-01-09 then BREAKS (PidType=2) -> closes down at 9.80
    # 000003: seals at 10:30 on 2025-01-09 (future relative to 09:35 and 09:40!)
    stock_ohlcv = {
        "000001": [
            ["2025-01-02", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-03", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-06", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-07", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-08", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-09", 10.2, 11.0, 11.0, 10.1, 2000],
            ["2025-01-10", 11.5, 11.6, 11.8, 11.2, 2000],
            ["2025-01-13", 11.6, 11.7, 11.8, 11.5, 2000],
        ],
        "000002": [
            ["2025-01-02", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-03", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-06", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-07", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-08", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-09", 10.3, 9.8, 11.0, 9.7, 3000],
            ["2025-01-10", 9.5, 9.4, 9.6, 9.3, 2000],
            ["2025-01-13", 9.4, 9.5, 9.6, 9.3, 2000],
        ],
        "000003": [
            ["2025-01-02", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-03", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-06", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-07", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-08", 10.0, 10.0, 10.1, 9.9, 1000],
            ["2025-01-09", 10.1, 11.0, 11.0, 10.0, 2000],
            ["2025-01-10", 11.2, 11.3, 11.4, 11.0, 2000],
            ["2025-01-13", 11.3, 11.4, 11.5, 11.2, 2000],
        ],
    }
    kpl_daily = {d: {"zt": [], "zb": [], "dt_cnt": 0, "mood": 60} for d in days}
    kpl_daily["2025-01-09"] = {
        "zt": [
            ["000001", "测试一", _ts("2025-01-09", "09:35:00"), 0, "首板", 1, "算力", 1e9],
            ["000003", "测试三", _ts("2025-01-09", "10:30:00"), 0, "首板", 1, "算力", 1e9],
        ],
        "zb": [
            ["000002", "测试二", _ts("2025-01-09", "09:40:00"), _ts("2025-01-09", "09:50:00"), "", 2, "算力", 1e9],
        ],
        "dt_cnt": 0,
        "mood": 65,
    }
    return prepare_market_context(indices, kpl_daily, stock_ohlcv)


class TestDabanPIT(unittest.TestCase):
    def test_decimal_round_half_up_limit_prices(self):
        # 10.05 * 1.10 = 11.055 -> SSE/SZSE ROUND_HALF_UP = 11.06 (Python round() would give 11.06 or 11.05 on floats!)
        self.assertEqual(calc_limit_up(10.05, Decimal("0.10")), Decimal("11.06"))
        # 10.15 * 1.10 = 11.165 -> ROUND_HALF_UP = 11.17 (banker's rounding would give 11.16!)
        self.assertEqual(calc_limit_up(10.15, Decimal("0.10")), Decimal("11.17"))
        self.assertEqual(calc_limit_down(10.15, Decimal("0.10")), Decimal("9.14"))

    def test_future_perturbation_zero_leakage(self):
        """Perturbing events AFTER as_of and flipping EOD sealed/broken outcomes must NOT change snapshot."""
        ctx1 = _synthetic_ctx()
        ev1, _ = build_day_union_events(ctx1, "2025-01-09")
        # Evaluate 000002 at 09:40:00 -> should ONLY see 000001 (09:35), NOT 000003 (10:30)
        cand1 = [e for e in ev1 if e["code"] == "000002"][0]
        snap1 = build_decision_snapshot(ctx1, "2025-01-09", "2025-01-08", ev1, cand1, cand1["first_seal_ts"])
        self.assertEqual(snap1["realtime_mkt_touched"], 1)
        self.assertEqual(snap1["realtime_theme_cnt"], 1)

        # Perturb: move 000002 from zb to zt, add 50 fake afternoon ZTs after 10:00, and change Day-T mood to 10!
        ctx2 = _synthetic_ctx()
        ctx2["kpl_daily"]["2025-01-09"]["mood"] = 10
        ctx2["kpl_daily"]["2025-01-09"]["zt"].append(ctx2["kpl_daily"]["2025-01-09"]["zb"].pop())
        for k in range(50):
            ctx2["kpl_daily"]["2025-01-09"]["zt"].append(
                [f"600{k:03d}", f"假票{k}", _ts("2025-01-09", "14:00:00"), 0, "首板", 1, "算力", 1e9]
            )
        ev2, _ = build_day_union_events(ctx2, "2025-01-09")
        cand2 = [e for e in ev2 if e["code"] == "000002"][0]
        snap2 = build_decision_snapshot(ctx2, "2025-01-09", "2025-01-08", ev2, cand2, cand2["first_seal_ts"])
        self.assertEqual(snap1, snap2)

    def test_broken_board_is_bought_and_suffers_t1_loss(self):
        """PidType=2 broken board MUST be filled at limit_up_T (11.0) and sold at T+1 open (9.5)."""
        ctx = _synthetic_ctx()
        skill = DabanSkill(
            skill_id="test_all", description="buy all 09:30-10:00",
            window_start_mins=0.1, window_end_mins=30.0,
            target_weight=0.5, max_positions=2, max_daily_buys=2,
        )
        res = run_daban_backtest(ctx, skill, "2025-01-09", "2025-01-13", initial_capital=1_000_000.0, record_trades=True)
        self.assertEqual(res["total_fills"], 2)
        self.assertEqual(res["broken_fill_pct"], 50.0)
        by_code = {t["code"]: t for t in res["trades"]}
        self.assertEqual(by_code["000002"]["buy_px"], 11.0)
        self.assertEqual(by_code["000002"]["sell_px"], 9.5)
        self.assertLess(by_code["000002"]["ret_pct"], -13.0)
        self.assertGreater(by_code["000001"]["ret_pct"], 4.0)

    def test_periodic_gate_never_buys_already_sealed_stocks(self):
        """Periodic gate at 10:00 (30m) must NOT buy 09:35/09:40 stocks; only buys 10:30 stock."""
        ctx = _synthetic_ctx()
        skill = DabanSkill(
            skill_id="test_periodic", description="gate at 10:00, fill (10:00, 11:00]",
            wake_mode="periodic", gate_mins=30.0, window_end_mins=90.0,
            min_realtime_theme_cnt=2, target_weight=0.5, max_positions=2,
        )
        res = run_daban_backtest(ctx, skill, "2025-01-09", "2025-01-13", initial_capital=1_000_000.0, record_trades=True)
        self.assertEqual(res["total_fills"], 1)
        self.assertEqual(res["trades"][0]["code"], "000003")

    def test_break_close_cash_locked_until_1500(self):
        """BreakClose proceeds on T+1 15:00 cannot fund T+1 intraday buys."""
        ctx = _synthetic_ctx()
        # Add a 2025-01-10 limit-up candidate on 000003 at 09:35 while all cash is locked in 000001+000002
        ctx["kpl_daily"]["2025-01-10"]["zt"] = [
            ["000003", "测试三", _ts("2025-01-10", "09:35:00"), 0, "首板", 1, "算力", 1e9]
        ]
        # Make 000003 hit 12.10 on 2025-01-10
        ctx["stock_bars"]["000003"]["2025-01-10"]["high"] = 12.10
        ctx["stock_bars"]["000003"]["2025-01-10"]["close"] = 12.10
        skill = DabanSkill(
            skill_id="test_bc_lock", description="full capital locked in 2 positions",
            window_start_mins=0.1, window_end_mins=30.0,
            exit_mode="BreakClose", target_weight=0.5, max_positions=2, max_daily_buys=2,
        )
        res = run_daban_backtest(ctx, skill, "2025-01-09", "2025-01-13", initial_capital=1_000_000.0, record_trades=True)
        # Should NOT have bought 000003 on 2025-01-10 morning because 000001/000002 only sell at 15:00!
        self.assertEqual([t["code"] for t in res["trades"]], ["000001", "000002"])

    def test_one_word_limit_up_and_zero_timestamp_excluded(self):
        """09:25 one-word limit-ups are rejected; seal_ts==0 rows are excluded and cannot leak into prior_evts."""
        ctx = _synthetic_ctx()
        # Make 000001 open at exact limit-up (11.0) -> unfillable one-word
        ctx["stock_bars"]["000001"]["2025-01-09"]["open"] = 11.0
        # Inject a malformed seal_ts=0 stock in same theme
        ctx["kpl_daily"]["2025-01-09"]["zt"].append(["600999", "零时", 0, 0, "首板", 1, "算力", 1e9])
        ev, ca_ex = build_day_union_events(ctx, "2025-01-09")
        self.assertGreaterEqual(ca_ex, 1)
        self.assertNotIn("600999", [e["code"] for e in ev])
        skill = DabanSkill(skill_id="no_one_word", description="test", window_start_mins=0.1, window_end_mins=30.0)
        res = run_daban_backtest(ctx, skill, "2025-01-09", "2025-01-13", record_trades=True)
        # Only 000002 (non-one-word broken board) should fill; 000001 rejected as one-word
        self.assertEqual([t["code"] for t in res["trades"]], ["000002"])

    def test_limit_down_sell_blocks_and_rolls_to_next_day(self):
        """Limit-down open on T+1 must block NextOpen exit and roll to T+2."""
        ctx = _synthetic_ctx()
        # On 2025-01-10, 000002 prev_close=9.80 -> limit_down = 8.82; set open=8.82 -> blocked!
        ctx["stock_bars"]["000002"]["2025-01-10"]["open"] = 8.82
        ctx["stock_bars"]["000002"]["2025-01-10"]["close"] = 8.90
        ctx["stock_bars"]["000002"]["2025-01-13"]["prev_close"] = 8.90
        ctx["stock_bars"]["000002"]["2025-01-13"]["open"] = 9.00
        skill = DabanSkill(skill_id="ld_roll", description="test", window_start_mins=0.1, window_end_mins=30.0)
        res = run_daban_backtest(ctx, skill, "2025-01-09", "2025-01-13", record_trades=True)
        self.assertEqual(res["blocked_limit_dn_sells"], 1)
        t2 = [t for t in res["trades"] if t["code"] == "000002"][0]
        self.assertEqual(t2["sell_day"], "2025-01-13")
        self.assertEqual(t2["sell_px"], 9.00)

    def test_ca_entry_guard_and_adverse_selection_stress(self):
        """Entry CA guard excludes high != limit_up; sealed_fill_prob=0.0 skips all PidType=1 while filling 100% PidType=2."""
        ctx = _synthetic_ctx()
        # Corrupt 000003 high_T to 10.50 (mismatches limit_up 11.00 -> CA/IPO guard excludes)
        ctx["stock_bars"]["000003"]["2025-01-09"]["high"] = 10.50
        ev, ca_ex = build_day_union_events(ctx, "2025-01-09")
        self.assertNotIn("000003", [e["code"] for e in ev])
        self.assertGreaterEqual(ca_ex, 1)

        # Adverse selection stress: sealed_fill_prob=0.0 -> 000001 skipped, 000002 (broken) filled 100%
        skill = DabanSkill(
            skill_id="stress_0", description="test",
            window_start_mins=0.1, window_end_mins=30.0,
            sealed_fill_prob=0.0,
        )
        res = run_daban_backtest(ctx, skill, "2025-01-09", "2025-01-13", record_trades=True)
        self.assertEqual(res["stress_skipped_sealed"], 1)
        self.assertEqual([t["code"] for t in res["trades"]], ["000002"])
        self.assertEqual(res["broken_fill_pct"], 100.0)

    def test_window_start_without_prior_day_fails_closed(self):
        ctx = _synthetic_ctx()
        skill = DabanSkill(skill_id="fail_closed", description="test")
        with self.assertRaises(ValueError):
            run_daban_backtest(ctx, skill, "2025-01-02", "2025-01-13")


if __name__ == "__main__":
    unittest.main()
