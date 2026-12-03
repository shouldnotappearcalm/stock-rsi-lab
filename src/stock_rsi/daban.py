"""Strictly point-in-time intraday A-share daban (limit-up) research engine.

Enforces zero lookahead:
- Intraday candidate pool is ALWAYS PidType=1 (sealed) UNION PidType=2 (broken).
- BANS first_break_at and all Day-T end-of-day fields from decision snapshots.
- Deterministic (first_seal_at, code) ordering.
- Exact Decimal ROUND_HALF_UP price limits, 100-share lots, T+1, cash-unlock timestamps.
"""
from __future__ import annotations

import datetime
import hashlib
import math
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

TZ8 = datetime.timezone(datetime.timedelta(hours=8))
FEE_ONE_WAY = 0.0020  # 20 bps per side


def limit_ratio_decimal(code: str, name: str) -> Decimal | None:
    if "ST" in name.upper():
        return None  # Excluded per universe filter
    if code.startswith(("4", "8", "920")):
        return None  # Exclude BSE
    if code.startswith(("300", "301", "688", "689")):
        return Decimal("0.20")
    if code.startswith(("0", "6")):
        return Decimal("0.10")
    return None


def calc_limit_up(prev_close: float, ratio: Decimal) -> Decimal:
    px = Decimal(str(prev_close))
    return (px * (Decimal("1") + ratio)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def calc_limit_down(prev_close: float, ratio: Decimal) -> Decimal:
    px = Decimal(str(prev_close))
    return (px * (Decimal("1") - ratio)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def ts_to_seal_mins(ts: int) -> float:
    """Minutes since 09:30:00+08:00 (negative = auction 09:25)."""
    if not ts or ts <= 0:
        return 999.0
    dt = datetime.datetime.fromtimestamp(ts, TZ8)
    return (dt.hour - 9) * 60 + (dt.minute - 30) + dt.second / 60.0


def ts_to_hhmmss(ts: int) -> str:
    if not ts or ts <= 0:
        return "00:00:00"
    return datetime.datetime.fromtimestamp(ts, TZ8).strftime("%H:%M:%S")


def split_concepts(concepts_str: str) -> list[str]:
    if not concepts_str:
        return []
    return [c.strip() for c in concepts_str.split("、") if c.strip() and c.strip() != "无"]


def deterministic_fill_keep(day: str, code: str, keep_prob: float) -> bool:
    if keep_prob >= 1.0:
        return True
    if keep_prob <= 0.0:
        return False
    h = hashlib.sha256(f"{day}:{code}".encode("utf-8")).digest()
    val = int.from_bytes(h[:8], "big") / float(1 << 64)
    return val < keep_prob


@dataclass(frozen=True)
class DabanSkill:
    skill_id: str
    description: str
    # Wake mode: "event" (evaluate at first_seal_at in [window_start_mins, window_end_mins])
    # or "periodic" (lock regime/themes at gate_mins, fill seals in (gate_mins, window_end_mins])
    # NOTE: All *_mins fields are WALL-CLOCK minutes since 09:30:00+08:00:
    #   0=09:30, 30=10:00, 60=10:30, 90=11:00, 120=11:30 (lunch start),
    #   210=13:00 (afternoon open), 240=13:30, 270=14:00, 300=14:30, 330=15:00.
    wake_mode: str = "event"
    gate_mins: float = 0.0
    window_start_mins: float = 0.1      # 09:30:06+ (excludes 09:25 one-word)
    window_end_mins: float = 120.0      # 11:30 default; 330.0 = 15:00
    # Board tier filter (strictly from T-1 prior_boards)
    min_prior_boards: int = 0
    max_prior_boards: int = 10
    require_was_broken_prev: bool = False
    require_fanbao_2_3d: bool = False
    # Board universe: "all", "mainboard_10", "chinext_20"
    board_filter: str = "all"
    # Opening auction gap filter (09:25 open vs T-1 close)
    min_open_gap: float = -0.10
    max_open_gap: float = 0.095
    # Prior-day market & sentiment regime (strictly T-1)
    min_prev_mood: int = 0
    max_prev_mood: int = 100
    min_prev_seal_rate: float = 0.0
    max_prev_dt_cnt: int = 999
    require_prev_vol: bool = False
    min_prev_sh_ret: float = -1.0
    # Intraday strictly-causal (< as_of) theme & breadth filters
    min_realtime_theme_cnt: int = 0
    require_realtime_echelon: bool = False
    min_prev_theme_zt: int = 0
    min_realtime_mkt_touched: int = 0
    max_realtime_mkt_touched: int = 9999
    # Stock historical return filter (strictly <= T-1)
    max_prev_20d_ret: float = 99.0
    min_prev_20d_ret: float = -1.0
    # Exit & position sizing
    exit_mode: str = "NextOpen"         # "NextOpen" or "BreakClose"
    target_weight: float = 0.25         # per-trade weight of current equity
    max_positions: int = 4
    max_daily_buys: int = 4
    # Mandatory adverse-selection stress test controls
    sealed_fill_prob: float = 1.0       # < 1.0 simulates queue miss on PidType=1 while PidType=2 stays 100%
    min_seal_secs_after_open: float = 5.0


def prepare_market_context(indices: dict, kpl_daily: dict, stock_ohlcv: dict) -> dict[str, Any]:
    """Pre-index strictly causal historical series for fast multi-window simulation."""
    sh_map = {r[0]: [float(x) for x in r[1:6]] for r in indices["sh000001"]}
    sz_map = {r[0]: [float(x) for x in r[1:6]] for r in indices["sz399001"]}
    cyb_map = {r[0]: [float(x) for x in r[1:6]] for r in indices["sz399006"]}
    all_days = sorted(sh_map.keys())
    day_to_idx = {d: i for i, d in enumerate(all_days)}

    # Broad market daily stats (strictly causal at each day d)
    mkt_daily = {}
    vols = []
    for i, d in enumerate(all_days):
        v = sh_map[d][4] + sz_map.get(d, [0.0] * 5)[4]
        vols.append(v)
        ma10 = sum(vols[max(0, i - 9):i + 1]) / min(i + 1, 10)
        prev_sh = sh_map[all_days[i - 1]][1] if i > 0 else sh_map[d][0]
        prev_cyb = cyb_map[all_days[i - 1]][1] if i > 0 and all_days[i - 1] in cyb_map else cyb_map[d][0]
        b = kpl_daily.get(d) or {}
        zt_cnt = len(b.get("zt") or [])
        zb_cnt = len(b.get("zb") or [])
        denom = zt_cnt + zb_cnt
        mkt_daily[d] = {
            "sh_open": sh_map[d][0],
            "sh_close": sh_map[d][1],
            "sh_open_gap": sh_map[d][0] / prev_sh - 1.0 if prev_sh > 0 else 0.0,
            "sh_ret": sh_map[d][1] / prev_sh - 1.0 if prev_sh > 0 else 0.0,
            "cyb_open_gap": cyb_map[d][0] / prev_cyb - 1.0 if d in cyb_map and prev_cyb > 0 else 0.0,
            "cyb_ret": cyb_map[d][1] / prev_cyb - 1.0 if d in cyb_map and prev_cyb > 0 else 0.0,
            "has_vol": v >= ma10,
            "vol_ratio": v / ma10 if ma10 > 0 else 1.0,
            "mood": b.get("mood") if b.get("mood") is not None else 50,
            "zt_cnt": zt_cnt,
            "zb_cnt": zb_cnt,
            "dt_cnt": int(b.get("dt_cnt") or 0),
            "seal_rate": (zt_cnt / denom * 100.0) if denom > 0 else 50.0,
        }

    # Stock OHLCV lookup with prior trading day count & 20d return (strictly <= d)
    stock_bars: dict[str, dict[str, dict[str, float]]] = {}
    for code, rows in stock_ohlcv.items():
        if not rows:
            continue
        sorted_rows = sorted(rows, key=lambda x: x[0])
        bars = {}
        closes = []
        for idx_r, r in enumerate(sorted_rows):
            d = r[0]
            op, cl, hi, lo = float(r[1]), float(r[2]), float(r[3]), float(r[4])
            vol = float(r[5]) if len(r) > 5 else 1.0
            if op <= 0 or cl <= 0:
                continue
            prev_c = closes[-1] if closes else None
            prev_20_ret = (closes[-1] / closes[-21] - 1.0) if len(closes) >= 21 and closes[-21] > 0 else 0.0
            bars[d] = {
                "open": op,
                "close": cl,
                "high": hi,
                "low": lo,
                "volume": vol,
                "prev_close": prev_c,
                "prior_bar_cnt": len(closes),
                "prev_20d_ret": prev_20_ret,
            }
            closes.append(cl)
        stock_bars[code] = bars

    # Compute strictly-causal consecutive prior_boards, prior broken set, prior 2-3d ZT set, and prior-day theme counts
    prev_boards_by_day: dict[str, dict[str, int]] = {}
    prev_broken_by_day: dict[str, set[str]] = {}
    prev_zt_2_3d_by_day: dict[str, set[str]] = {}
    prev_theme_zt_by_day: dict[str, dict[str, int]] = {}

    running_boards: dict[str, int] = {}
    zt_sets_history: list[set[str]] = []
    prev_zb_set: set[str] = set()
    prev_theme_counts: dict[str, int] = {}

    for d in all_days:
        # At start of day d (before market open), record strictly T-1 state
        prev_boards_by_day[d] = dict(running_boards)
        prev_broken_by_day[d] = set(prev_zb_set)
        fanbao_set: set[str] = set()
        if len(zt_sets_history) >= 2:
            fanbao_set |= zt_sets_history[-2]
        if len(zt_sets_history) >= 3:
            fanbao_set |= zt_sets_history[-3]
        # Exclude stocks that were ZT yesterday (those are consecutive boards, not fanbao)
        if zt_sets_history:
            fanbao_set -= zt_sets_history[-1]
        prev_zt_2_3d_by_day[d] = fanbao_set
        prev_theme_zt_by_day[d] = dict(prev_theme_counts)

        # Advance state using day d's close (only available from day d+1 onward!)
        b = kpl_daily.get(d) or {}
        zt_rows = b.get("zt") or []
        zb_rows = b.get("zb") or []
        cur_zt_codes = {r[0] for r in zt_rows}
        next_boards = {}
        for code in cur_zt_codes:
            next_boards[code] = running_boards.get(code, 0) + 1
        running_boards = next_boards
        zt_sets_history.append(cur_zt_codes)
        prev_zb_set = {r[0] for r in zb_rows}
        tc: dict[str, int] = defaultdict(int)
        for r in zt_rows:
            for th in split_concepts(r[6]):
                tc[th] += 1
        prev_theme_counts = dict(tc)

    return {
        "all_days": all_days,
        "day_to_idx": day_to_idx,
        "mkt_daily": mkt_daily,
        "stock_bars": stock_bars,
        "kpl_daily": kpl_daily,
        "prev_boards_by_day": prev_boards_by_day,
        "prev_broken_by_day": prev_broken_by_day,
        "prev_zt_2_3d_by_day": prev_zt_2_3d_by_day,
        "prev_theme_zt_by_day": prev_theme_zt_by_day,
    }


def build_day_union_events(ctx: dict[str, Any], day: str) -> tuple[list[dict[str, Any]], int]:
    """Build deterministically sorted (first_seal_at, code) intraday union PidType=1 ∪ PidType=2.

    Returns (events, ca_or_limit_excluded_count).
    Each event separates strictly-causal decision fields from execution/outcome fields.
    """
    b = ctx["kpl_daily"].get(day) or {}
    zt_rows = b.get("zt") or []
    zb_rows = b.get("zb") or []
    stock_bars = ctx["stock_bars"]
    prev_boards_map = ctx["prev_boards_by_day"].get(day, {})
    prev_broken_set = ctx["prev_broken_by_day"].get(day, set())
    prev_fanbao_set = ctx["prev_zt_2_3d_by_day"].get(day, set())

    raw_union = []
    seen = set()
    # Mark source outcome strictly for execution accounting / stress test — NEVER passed into decision snapshot!
    for is_sealed_eod, rows in ((True, zt_rows), (False, zb_rows)):
        for r in rows:
            code = str(r[0])
            if code in seen:
                continue
            seen.add(code)
            raw_union.append((is_sealed_eod, r))

    events = []
    ca_excluded = 0
    for is_sealed_eod, r in raw_union:
        code = str(r[0])
        name = str(r[1])
        seal_ts = int(r[2] or 0)
        seal_mins = ts_to_seal_mins(seal_ts)
        # Reject missing/zero or out-of-session timestamps (prevents seal_ts=0 sorting before 09:30!)
        if seal_ts <= 0 or not (-15.0 <= seal_mins <= 335.0):
            ca_excluded += 1
            continue
        concepts = split_concepts(str(r[6] or ""))
        ratio = limit_ratio_decimal(code, name)
        if ratio is None:
            continue
        bar = stock_bars.get(code, {}).get(day)
        if not bar or bar["prev_close"] is None or bar["prior_bar_cnt"] < 5:
            ca_excluded += 1
            continue
        lim_up = calc_limit_up(bar["prev_close"], ratio)
        # Corporate action / IPO / ST-limit consistency guard on entry day T
        if abs(Decimal(str(bar["high"])) - lim_up) > Decimal("0.02"):
            ca_excluded += 1
            continue
        open_dec = Decimal(str(bar["open"]))
        open_gap = bar["open"] / bar["prev_close"] - 1.0
        is_one_word = (open_dec >= lim_up - Decimal("0.01")) or (seal_mins < (5.0 / 60.0))

        events.append({
            "day": day,
            "code": code,
            "name": name,
            "first_seal_ts": seal_ts,
            "seal_mins": seal_mins,
            "seal_hhmmss": ts_to_hhmmss(seal_ts),
            "concepts": concepts,
            "board_pct": int(ratio * 100),
            "limit_up": float(lim_up),
            "open_T": bar["open"],
            "open_gap": open_gap,
            "is_one_word": is_one_word,
            "prior_boards": prev_boards_map.get(code, 0),
            "was_broken_prev": code in prev_broken_set,
            "was_fanbao_2_3d": code in prev_fanbao_set,
            "prev_20d_ret": bar["prev_20d_ret"],
            # Hidden outcome flag (ONLY used by adverse-selection stress test & audit diagnostics)
            "_eod_sealed": is_sealed_eod,
        })

    # Deterministic PIT sort: (first_seal_ts, code) ascending — NEVER API order!
    events.sort(key=lambda e: (e["first_seal_ts"], e["code"]))
    return events, ca_excluded


def build_decision_snapshot(
    ctx: dict[str, Any],
    day: str,
    prev_day: str,
    events: list[dict[str, Any]],
    candidate: dict[str, Any],
    as_of_ts: int,
    periodic_gate_ts: int | None = None,
) -> dict[str, Any]:
    """Construct a 100% strictly-causal decision snapshot at `as_of_ts`.

    GUARANTEE: Reads ZERO fields from `candidate['_eod_sealed']` and ZERO events with `first_seal_ts >= as_of_ts`.
    """
    prev_mkt = ctx["mkt_daily"][prev_day]
    cur_mkt = ctx["mkt_daily"][day]
    prev_theme_zt = ctx["prev_theme_zt_by_day"].get(day, {})

    cutoff_ts = periodic_gate_ts if periodic_gate_ts is not None else as_of_ts
    # For periodic gate mode, theme/breadth counts use <= gate_ts; for event mode, strictly < as_of_ts
    if periodic_gate_ts is not None:
        prior_evts = [e for e in events if e["first_seal_ts"] <= cutoff_ts and e["code"] != candidate["code"]]
    else:
        prior_evts = [e for e in events if e["first_seal_ts"] < cutoff_ts]

    theme_counts: dict[str, int] = defaultdict(int)
    theme_has_1b: dict[str, bool] = defaultdict(bool)
    theme_has_2p: dict[str, bool] = defaultdict(bool)
    for e in prior_evts:
        for th in e["concepts"]:
            theme_counts[th] += 1
            if e["prior_boards"] == 0:
                theme_has_1b[th] = True
            else:
                theme_has_2p[th] = True

    cand_themes = candidate["concepts"]
    best_rt_theme_cnt = max((theme_counts.get(th, 0) for th in cand_themes), default=0)
    best_prev_theme_zt = max((prev_theme_zt.get(th, 0) for th in cand_themes), default=0)
    has_rt_echelon = False
    for th in cand_themes:
        has1 = theme_has_1b.get(th, False) or (candidate["prior_boards"] == 0)
        has2 = theme_has_2p.get(th, False) or (candidate["prior_boards"] >= 1)
        if has1 and has2 and theme_counts.get(th, 0) >= 1:
            has_rt_echelon = True
            break

    return {
        "as_of": f"{day}T{ts_to_hhmmss(as_of_ts)}+08:00",
        "code": candidate["code"],
        "name": candidate["name"],
        "seal_mins": round(candidate["seal_mins"], 3),
        "seal_hhmmss": candidate["seal_hhmmss"],
        "board_pct": candidate["board_pct"],
        "limit_up": candidate["limit_up"],
        "open_gap": round(candidate["open_gap"], 4),
        "is_one_word": candidate["is_one_word"],
        "prior_boards": candidate["prior_boards"],
        "was_broken_prev": candidate["was_broken_prev"],
        "was_fanbao_2_3d": candidate["was_fanbao_2_3d"],
        "prev_20d_ret": round(candidate["prev_20d_ret"], 4),
        "concepts": cand_themes,
        # Strictly T-1 market & sentiment context
        "prev_mood": prev_mkt["mood"],
        "prev_seal_rate": round(prev_mkt["seal_rate"], 1),
        "prev_zt_cnt": prev_mkt["zt_cnt"],
        "prev_dt_cnt": prev_mkt["dt_cnt"],
        "prev_has_vol": prev_mkt["has_vol"],
        "prev_sh_ret": round(prev_mkt["sh_ret"], 4),
        "sh_open_gap": round(cur_mkt["sh_open_gap"], 4),
        "cyb_open_gap": round(cur_mkt["cyb_open_gap"], 4),
        # Strictly <= cutoff_ts intraday state
        "realtime_mkt_touched": len(prior_evts),
        "realtime_theme_cnt": best_rt_theme_cnt,
        "realtime_echelon": has_rt_echelon,
        "prev_theme_zt": best_prev_theme_zt,
    }


def evaluate_skill_on_snapshot(skill: DabanSkill, snap: dict[str, Any]) -> tuple[bool, str]:
    """Deterministic interpreter for DabanSkill on a strictly-causal snapshot."""
    if snap["is_one_word"]:
        return False, "one_word_unfillable"
    if snap["seal_mins"] < (skill.min_seal_secs_after_open / 60.0):
        return False, "too_early_after_open"

    if skill.wake_mode == "periodic":
        if not (skill.gate_mins < snap["seal_mins"] <= skill.window_end_mins):
            return False, "outside_periodic_window"
    else:
        if not (skill.window_start_mins <= snap["seal_mins"] <= skill.window_end_mins):
            return False, "outside_event_window"

    if skill.board_filter == "mainboard_10" and snap["board_pct"] != 10:
        return False, "board_filter"
    if skill.board_filter == "chinext_20" and snap["board_pct"] != 20:
        return False, "board_filter"

    if not (skill.min_prior_boards <= snap["prior_boards"] <= skill.max_prior_boards):
        return False, "prior_boards_filter"
    if skill.require_was_broken_prev and not snap["was_broken_prev"]:
        return False, "not_prev_broken"
    if skill.require_fanbao_2_3d and not snap["was_fanbao_2_3d"]:
        return False, "not_fanbao"

    if not (skill.min_open_gap <= snap["open_gap"] <= skill.max_open_gap):
        return False, "open_gap_filter"
    if not (skill.min_prev_mood <= snap["prev_mood"] <= skill.max_prev_mood):
        return False, "prev_mood_filter"
    if snap["prev_seal_rate"] < skill.min_prev_seal_rate:
        return False, "prev_seal_rate_filter"
    if snap["prev_dt_cnt"] > skill.max_prev_dt_cnt:
        return False, "prev_dt_cnt_filter"
    if skill.require_prev_vol and not snap["prev_has_vol"]:
        return False, "prev_vol_filter"
    if snap["prev_sh_ret"] < skill.min_prev_sh_ret:
        return False, "prev_sh_ret_filter"

    if snap["realtime_theme_cnt"] < skill.min_realtime_theme_cnt:
        return False, "rt_theme_cnt_filter"
    if skill.require_realtime_echelon and not snap["realtime_echelon"]:
        return False, "rt_echelon_filter"
    if snap["prev_theme_zt"] < skill.min_prev_theme_zt:
        return False, "prev_theme_zt_filter"
    if not (skill.min_realtime_mkt_touched <= snap["realtime_mkt_touched"] <= skill.max_realtime_mkt_touched):
        return False, "rt_mkt_touched_filter"
    if not (skill.min_prev_20d_ret <= snap["prev_20d_ret"] <= skill.max_prev_20d_ret):
        return False, "prev_20d_ret_filter"

    return True, "PASS"


def run_daban_backtest(
    ctx: dict[str, Any],
    skill: DabanSkill,
    start_day: str,
    end_day: str,
    initial_capital: float = 1_000_000.0,
    record_trades: bool = False,
) -> dict[str, Any]:
    """Run strictly point-in-time intraday daban simulation on [start_day, end_day]."""
    all_days = ctx["all_days"]
    stock_bars = ctx["stock_bars"]
    window_days = [d for d in all_days if start_day <= d <= end_day]
    if len(window_days) < 2:
        raise ValueError(f"Window too short: {start_day}..{end_day}")

    cash = initial_capital
    holdings: list[dict[str, Any]] = []
    daily_equities: list[tuple[str, float]] = []
    trades: list[dict[str, Any]] = []
    ca_excluded_total = 0
    ca_exit_anomalies = 0
    blocked_limit_dn_sells = 0
    broken_fills = 0
    total_fills = 0
    stress_skipped_sealed = 0

    for d in window_days:
        idx_global = ctx["day_to_idx"][d]
        if idx_global == 0:
            raise ValueError(f"Window start {d} lacks a prior trading day for causal T-1 context")
        prev_day = all_days[idx_global - 1]

        # 1. At 09:25 open: execute NextOpen exits (cash unlocks at 09:25, available for today's intraday buys!)
        if skill.exit_mode == "NextOpen":
            still = []
            for h in holdings:
                if h["buy_day"] < d:
                    bar = stock_bars.get(h["code"], {}).get(d)
                    if not bar or bar["volume"] <= 0:
                        still.append(h)  # suspended, roll
                        continue
                    ratio = Decimal(str(h["board_pct"])) / Decimal("100")
                    lim_dn = calc_limit_down(bar["prev_close"], ratio)
                    open_dec = Decimal(str(bar["open"]))
                    if open_dec < lim_dn - Decimal("0.02"):
                        ca_exit_anomalies += 1
                        h["ca_anomaly"] = True
                    elif open_dec <= lim_dn + Decimal("0.01"):
                        blocked_limit_dn_sells += 1
                        still.append(h)
                        continue
                    proceeds = h["shares"] * bar["open"] * (1.0 - FEE_ONE_WAY)
                    cash += proceeds
                    ret = (bar["open"] * (1.0 - FEE_ONE_WAY)) / (h["buy_px"] * (1.0 + FEE_ONE_WAY)) - 1.0
                    trades.append({
                        "code": h["code"], "name": h["name"], "buy_day": h["buy_day"], "sell_day": d,
                        "buy_px": h["buy_px"], "sell_px": bar["open"], "shares": h["shares"],
                        "ret_pct": round(ret * 100, 2), "eod_sealed": h["eod_sealed"],
                        "seal_hhmmss": h["seal_hhmmss"], "prior_boards": h["prior_boards"],
                        "ca_anomaly": bool(h.get("ca_anomaly", False)),
                    })
                else:
                    still.append(h)
            holdings = still

        # 2. Intraday (09:30..15:00): process PidType=1 ∪ PidType=2 strictly in (first_seal_ts, code) order
        events, ca_ex = build_day_union_events(ctx, d)
        ca_excluded_total += ca_ex
        daily_buys = 0
        held_codes = {h["code"] for h in holdings}
        gate_ts = None
        if skill.wake_mode == "periodic":
            dt_base = datetime.datetime.strptime(d + " 09:30:00", "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ8)
            gate_ts = int(dt_base.timestamp() + skill.gate_mins * 60)

        for ev in events:
            if len(holdings) >= skill.max_positions or daily_buys >= skill.max_daily_buys:
                break
            if ev["code"] in held_codes:
                continue
            snap = build_decision_snapshot(ctx, d, prev_day, events, ev, ev["first_seal_ts"], periodic_gate_ts=gate_ts)
            ok, _ = evaluate_skill_on_snapshot(skill, snap)
            if not ok:
                continue

            # Mandatory adverse-selection stress test: broken boards fill 100%, sealed boards fill with sealed_fill_prob
            if ev["_eod_sealed"] and skill.sealed_fill_prob < 1.0:
                if not deterministic_fill_keep(d, ev["code"], skill.sealed_fill_prob):
                    stress_skipped_sealed += 1
                    continue

            fill_px = ev["limit_up"]
            est_equity = cash + sum(
                h["shares"] * stock_bars.get(h["code"], {}).get(d, {}).get("open", h["buy_px"])
                for h in holdings
            )
            alloc = min(est_equity * skill.target_weight, cash)
            lots = int(alloc / (fill_px * (1.0 + FEE_ONE_WAY) * 100.0))
            if lots <= 0:
                continue
            shares = lots * 100
            cost = shares * fill_px * (1.0 + FEE_ONE_WAY)
            if cost > cash:
                continue
            cash -= cost
            holdings.append({
                "code": ev["code"], "name": ev["name"], "board_pct": ev["board_pct"],
                "buy_day": d, "buy_px": fill_px, "shares": shares,
                "eod_sealed": ev["_eod_sealed"], "seal_hhmmss": ev["seal_hhmmss"],
                "prior_boards": ev["prior_boards"],
            })
            held_codes.add(ev["code"])
            daily_buys += 1
            total_fills += 1
            if not ev["_eod_sealed"]:
                broken_fills += 1

        # 3. At 15:00 close: execute BreakClose exits AFTER intraday entries (cash available from T+2 only!)
        if skill.exit_mode == "BreakClose":
            still = []
            for h in holdings:
                if h["buy_day"] < d:
                    bar = stock_bars.get(h["code"], {}).get(d)
                    if not bar or bar["volume"] <= 0:
                        still.append(h)
                        continue
                    ratio = Decimal(str(h["board_pct"])) / Decimal("100")
                    lim_up = calc_limit_up(bar["prev_close"], ratio)
                    lim_dn = calc_limit_down(bar["prev_close"], ratio)
                    close_dec = Decimal(str(bar["close"]))
                    open_dec = Decimal(str(bar["open"]))
                    if open_dec < lim_dn - Decimal("0.02"):
                        ca_exit_anomalies += 1
                        h["ca_anomaly"] = True
                    # Keep holding if closed at limit-up!
                    if close_dec >= lim_up - Decimal("0.01"):
                        still.append(h)
                        continue
                    # Cannot sell if closed at limit-down (unless CA ex-div anomaly)!
                    if close_dec <= lim_dn + Decimal("0.01") and not h.get("ca_anomaly", False):
                        blocked_limit_dn_sells += 1
                        still.append(h)
                        continue
                    proceeds = h["shares"] * bar["close"] * (1.0 - FEE_ONE_WAY)
                    cash += proceeds
                    ret = (bar["close"] * (1.0 - FEE_ONE_WAY)) / (h["buy_px"] * (1.0 + FEE_ONE_WAY)) - 1.0
                    trades.append({
                        "code": h["code"], "name": h["name"], "buy_day": h["buy_day"], "sell_day": d,
                        "buy_px": h["buy_px"], "sell_px": bar["close"], "shares": h["shares"],
                        "ret_pct": round(ret * 100, 2), "eod_sealed": h["eod_sealed"],
                        "seal_hhmmss": h["seal_hhmmss"], "prior_boards": h["prior_boards"],
                        "ca_anomaly": bool(h.get("ca_anomaly", False)),
                    })
                else:
                    still.append(h)
            holdings = still

        # 4. End-of-day mark-to-market
        mkt_val = 0.0
        for h in holdings:
            bar = stock_bars.get(h["code"], {}).get(d)
            px = bar["close"] if bar else h["buy_px"]
            mkt_val += h["shares"] * px
        daily_equities.append((d, cash + mkt_val))

    # Compute metrics including Day-0 return and top-5-day-excluded return
    eq_vals = [e for _, e in daily_equities]
    peak = initial_capital
    prev_eq = initial_capital
    mdd = 0.0
    daily_rets = []
    for e in eq_vals:
        if e > peak:
            peak = e
        dd = (e - peak) / peak
        if dd < mdd:
            mdd = dd
        if prev_eq > 0:
            daily_rets.append(e / prev_eq - 1.0)
        prev_eq = e

    total_ret = (eq_vals[-1] / initial_capital - 1.0) * 100.0
    # Return excluding top-5 best trading days (concentration check)
    sorted_rets = sorted(daily_rets, reverse=True)
    excl_rets = sorted_rets[5:] if len(sorted_rets) > 5 else []
    comp_excl = 1.0
    for r in excl_rets:
        comp_excl *= (1.0 + r)
    ret_excl_top5 = (comp_excl - 1.0) * 100.0

    # Annualized Sharpe (simple daily)
    if len(daily_rets) > 2:
        mean_r = sum(daily_rets) / len(daily_rets)
        var_r = sum((r - mean_r) ** 2 for r in daily_rets) / (len(daily_rets) - 1)
        std_r = math.sqrt(var_r)
        sharpe = (mean_r / std_r * math.sqrt(242)) if std_r > 1e-12 else 0.0
    else:
        sharpe = 0.0

    wins = sum(1 for t in trades if t["ret_pct"] > 0)
    avg_trade = sum(t["ret_pct"] for t in trades) / len(trades) if trades else 0.0

    res = {
        "skill_id": skill.skill_id,
        "window": [window_days[0], window_days[-1]],
        "trading_days": len(window_days),
        "final_equity": round(eq_vals[-1], 2),
        "ret_pct": round(total_ret, 2),
        "ret_excl_top5_pct": round(ret_excl_top5, 2),
        "mdd_pct": round(mdd * 100.0, 2),
        "sharpe": round(sharpe, 2),
        "closed_trades": len(trades),
        "total_fills": total_fills,
        "win_pct": round(wins / len(trades) * 100.0, 1) if trades else 0.0,
        "avg_trade_pct": round(avg_trade, 2),
        "broken_fill_pct": round(broken_fills / total_fills * 100.0, 1) if total_fills else 0.0,
        "ca_excluded": ca_excluded_total,
        "ca_exit_anomalies": ca_exit_anomalies,
        "blocked_limit_dn_sells": blocked_limit_dn_sells,
        "stress_skipped_sealed": stress_skipped_sealed,
    }
    if record_trades:
        res["trades"] = trades
    return res
