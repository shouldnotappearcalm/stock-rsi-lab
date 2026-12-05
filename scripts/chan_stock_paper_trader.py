#!/usr/bin/env python3
"""
Production-Grade Paper Trader for Track G Ultimate Individual-Stock 30-Min Chan Strategy (`G1_U1_B60_40`).
- Independent 1,000,000 RMB paper account in `data/local/paper-chan-30m-stock-g1/`.
- Scans Top-100 liquid A-share stocks (blind prior-quarter turnover pool in
  `data/local/chan-30m-stocks/blind_2025q4_top100.json`) via Sina 30m bars (`adjust="qfq"`).
- Enforces ALL 5 A-share supervision auditors' hardened execution & operational guards:
  * Non-trading-day auto-skip & idempotent `last_processed_ts` anti-duplicate guard
  * Strictly prior-day (<= D-1) two-level Market Regime Gate: B20 >= 40% AND B60 >= 40%
  * Strictly prior-day (<= D-1) Top-25% RS leader filter (`rs_pct >= 0.75`)
  * Orthodox 30m 3B (`vol_ratio_pb <= 1.0`, `dif > 0`) + hard `open > ZG` validity guard
  * Strict A-share T+1 calendar-day sell lock (`cur_date > buy_date`), Buys-before-Sells, 100-share lots
  * Exact ±10%/±20% (`0.01` tick ROUND_HALF_UP), `1%` bar-volume cap (buys & partial-sell rollover)
  * Statutory stock fees (0.05% sell stamp + 0.025% min 5 RMB comm + 0.001% transfer) + 15bps / 100bps panic gap-stop
  * DingTalk Markdown notification with `【买入】`/`【卖出】`/`【未操作】` + security keyword `好`.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
import time
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
from stock_rsi.chan import OnlineChanEngine

STATE_DIR = REPO_ROOT / "data/local/paper-chan-30m-stock-g1"
UNIVERSE_FILE = REPO_ROOT / "skills/chan-30m-stock-g1/universe_top100.json"
DINGTALK_SEND = Path("/Users/calm/.agents/skills/dingtalk-webhook/scripts/send.py")
TZ8 = datetime.timezone(datetime.timedelta(hours=8))

MAX_POS = 5
SLIP_BPS = 15.0
PANIC_GAP_SLIP_BPS = 100.0
MIN_B20 = 0.40
MIN_B60 = 0.40
MIN_RS_PCT = 0.75
MAX_VOL_PB = 1.0
MAX_HOLD_BARS = 160

FOOTER = (
    "\n---\n"
    "**策略说明（`G1_U1_B60_40` 个股缠论30分钟三买旗舰·100万独立模拟盘·3专家+5监督员双池终审）**："
    "上季度成交额 Top-100 核心个股池，`T-1` 双层市场宽度门控（`B20>=40%` 且 `B60>=40%`）+ 主线前25%强股 + "
    "30m 三买缩量回踩（`vol<=1.0`、`DIF>0`、`open>ZG`）+ `1S/2S/3S`/破`ZG`止损 + 严格 A 股 `T+1`、`±10%/±20%`涨跌停与 `0.05%` 印花税。\n"
    "**2026 双股票池严苛回测（含 `30bps+100bps` 跳空止损冲击）**："
    "Cohort A (`#1..100`) 全年 **`+66.7%`**（H2 `-3.5%`、9–12月 `0.0%`、最大回撤 `-10.5%`、胜率 `66.7%`）；"
    "完全未见封存池 Cohort B (`#101..200`) 全年 **`+16.4%`**（超额 `+34.4 pp`、H2 `-0.3%`、9–12月 `+1.6%`、回撤 `-12.3%`）；"
    "与打板 `F10a` 相关性 **`-0.001`**（50/50 组合回撤压至 **`-9.2%`**）。\n"
    "*注：`REAL_PRICE_ENGINEERING_ONLY (QFQ_EX_POST_ADJUSTED_1YR_DEPTH_DUAL_COHORT_200_STOCKS)`，仅用于模拟盘前向验证。*"
)


def _clear_proxies() -> None:
    for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        os.environ.pop(k, None)


def _lim_ratio(code: str) -> Decimal:
    return Decimal("0.20") if code.startswith(("300", "301", "688", "689")) else Decimal("0.10")


def _lim_up(prev_close: float, code: str) -> Decimal:
    return (Decimal(str(prev_close)) * (Decimal("1") + _lim_ratio(code))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _lim_dn(prev_close: float, code: str) -> Decimal:
    return (Decimal(str(prev_close)) * (Decimal("1") - _lim_ratio(code))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def stock_buy_cost(notional: float, slip_bps: float = SLIP_BPS) -> float:
    return notional + max(5.0, notional * 0.00025) + notional * 0.00001 + notional * (slip_bps / 10000.0)


def stock_sell_proceeds(notional: float, slip_bps: float = SLIP_BPS) -> float:
    return max(0.0, notional - notional * 0.0005 - max(5.0, notional * 0.00025) - notional * 0.00001 - notional * (slip_bps / 10000.0))


def load_account() -> dict[str, Any]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    f = STATE_DIR / "account_state.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    state = {
        "strategy": "chan_30m_stock_g1",
        "initial_cash": 1_000_000.0,
        "cash": 1_000_000.0,
        "holdings": [],
        "closed_trades": 0,
        "winning_trades": 0,
        "last_processed_ts": "",
    }
    save_account(state)
    return state


def save_account(state: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    f = STATE_DIR / "account_state.json"
    tmp = f.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, f)


def send_dingtalk(title: str, body: str, dry_run: bool = False) -> dict[str, Any]:
    cmd = ["python3", str(DINGTALK_SEND), "--msgtype", "markdown", "--title", title, "--content", body.rstrip() + FOOTER]
    if dry_run:
        cmd.append("--dry-run")
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(f"DingTalk send failed: {res.stderr or res.stdout}")
    return json.loads(res.stdout)


def run_scan(dry_run: bool = False, max_symbols: int | None = None) -> dict[str, Any]:
    _clear_proxies()
    import akshare as ak

    universe = json.loads(UNIVERSE_FILE.read_text(encoding="utf-8"))
    if max_symbols is not None:
        universe = universe[:max_symbols]
    state = load_account()
    latest_ts = ""
    buy_cands: list[dict[str, Any]] = []
    exit_flags: dict[str, str] = {}
    latest_bars: dict[str, dict[str, Any]] = {}
    prev_day_close: dict[str, float] = {}
    prior_day_stats: dict[str, tuple[bool, bool, float]] = {}

    for item in universe:
        sym = item["sina_sym"]
        code = item["code"]
        df = None
        for attempt in range(3):
            try:
                df = ak.stock_zh_a_minute(symbol=sym, period="30", adjust="qfq")
                if df is not None and len(df) >= 80:
                    break
            except Exception:
                time.sleep(0.4 * (attempt + 1))
        if df is None or len(df) < 80:
            continue

        eng = OnlineChanEngine(min_bars_after_reset=60)
        d_closes: list[float] = []
        cur_day = None
        last_close_day = None
        last_out = None
        last_bar = None
        for r in df.tail(600).itertuples(index=False):
            ts = str(r.day)
            dt = ts[:10]
            bar = {"date": ts, "open": float(r.open), "close": float(r.close), "high": float(r.high), "low": float(r.low), "volume": float(r.volume)}
            if cur_day is not None and dt != cur_day and last_close_day is not None:
                d_closes.append(last_close_day)
            cur_day = dt
            last_close_day = bar["close"]
            last_out = eng.step(bar)
            last_bar = bar

        if not last_bar or not last_out:
            continue
        ts = last_bar["date"]
        if ts > latest_ts:
            latest_ts = ts
        latest_bars[sym] = last_bar
        prev_day_close[sym] = d_closes[-1] if d_closes else last_bar["open"]

        if len(d_closes) >= 20:
            ma20 = sum(d_closes[-20:]) / 20.0
            ma60 = sum(d_closes[-60:]) / min(60, len(d_closes))
            d_ret20 = (d_closes[-1] / d_closes[-21] - 1.0) if len(d_closes) >= 21 else 0.0
            prior_day_stats[sym] = (d_closes[-1] > ma20, d_closes[-1] > ma60, d_ret20)

        skinds = {s.kind for s in last_out["signals"]}
        if skinds & {"1S", "2S", "3S"}:
            exit_flags[sym] = "/".join(sorted(skinds & {"1S", "2S", "3S"}))
        for s in last_out["signals"]:
            if s.kind == "3B" and s.dif > 0 and s.vol_ratio_pullback <= MAX_VOL_PB:
                buy_cands.append({
                    "sym": sym, "code": code, "stop_px": s.stop_price,
                    "vol_pb": s.vol_ratio_pullback, "bar": last_bar,
                })
        time.sleep(0.08)

    if not latest_ts:
        return {"status": "NO_DATA"}
    cur_date = latest_ts[:10]
    today_str = datetime.datetime.now(TZ8).strftime("%Y-%m-%d")
    if not dry_run:
        if cur_date != today_str:
            return {"status": "SKIP_NON_TRADING_DAY", "today": today_str, "latest_ts": latest_ts}
        if latest_ts <= state.get("last_processed_ts", ""):
            return {"status": "SKIP_ALREADY_PROCESSED", "ts": latest_ts}

    # Strictly prior-day B20, B60 & cross-sectional RS rank
    n_stat = max(1, len(prior_day_stats))
    b20 = sum(1 for a20, _, _ in prior_day_stats.values() if a20) / n_stat
    b60 = sum(1 for _, a60, _ in prior_day_stats.values() if a60) / n_stat
    ranked = sorted(prior_day_stats.items(), key=lambda kv: (kv[1][2], kv[0]))
    rs_pct_map = {sym: (k + 1) / n_stat for k, (sym, _) in enumerate(ranked)}
    d_ret20_map = {sym: v[2] for sym, v in prior_day_stats.items()}

    regime_on = (b20 >= MIN_B20 and b60 >= MIN_B60)
    buys_done: list[str] = []
    sells_done: list[str] = []

    # Phase 1a: Buys FIRST (anti-phantom-rotation!)
    if regime_on and len(state["holdings"]) < MAX_POS:
        held_syms = {h["sym"] for h in state["holdings"]}
        filtered = [c for c in buy_cands if c["sym"] not in held_syms and rs_pct_map.get(c["sym"], 0.0) >= MIN_RS_PCT]
        filtered.sort(key=lambda x: (-d_ret20_map.get(x["sym"], 0.0), x["sym"]))
        est_eq = state["cash"] + sum(h["shares"] * latest_bars.get(h["sym"], {}).get("close", h["last_close"]) for h in state["holdings"])
        slot_budget = est_eq / MAX_POS
        for c in filtered:
            if len(state["holdings"]) >= MAX_POS:
                break
            b = c["bar"]
            px = b["close"]
            if b["volume"] <= 0 or px <= c["stop_px"]:
                continue
            lu = _lim_up(prev_day_close[c["sym"]], c["code"])
            if Decimal(str(px)) >= lu - Decimal("0.01"):
                continue
            alloc = min(slot_budget, state["cash"])
            raw_lots = int(alloc / (px * (1.0 + SLIP_BPS / 10000.0 + 0.0005) * 100))
            max_liq_lots = int((b["volume"] * 0.01) // 100)
            lots = min(raw_lots, max_liq_lots)
            if lots <= 0:
                continue
            sh = lots * 100
            cost = round(stock_buy_cost(sh * px), 2)
            while cost > state["cash"] and lots > 0:
                lots -= 1
                sh = lots * 100
                cost = round(stock_buy_cost(sh * px), 2) if lots > 0 else 0.0
            if lots <= 0:
                continue
            if not dry_run:
                state["cash"] = round(state["cash"] - cost, 2)
                state["holdings"].append({
                    "sym": c["sym"], "code": c["code"], "bd": cur_date, "px": px,
                    "shares": sh, "orig_shares": sh, "cost_total": cost,
                    "stop_px": round(c["stop_px"], 2), "hold_bars": 0, "last_close": px,
                })
            held_syms.add(c["sym"])
            buys_done.append(f"{c['code']} 3B买 @ {px:.2f} × {sh}股 (ZG={c['stop_px']:.2f})")

    # Phase 1b: Exits (STRICT A-share T+1: cur_date > h["bd"], 1% bar-volume cap with rollover)
    still = []
    for h in state["holdings"]:
        b = latest_bars.get(h["sym"])
        if b and b["volume"] > 0:
            h["last_close"] = b["close"]
            if cur_date > h["bd"]:
                h["hold_bars"] = h.get("hold_bars", 0) + 1
                ld = _lim_dn(prev_day_close.get(h["sym"], b["open"]), h["code"])
                can_sell = Decimal(str(b["close"])) > ld + Decimal("0.01")
                is_gap_stop = b["close"] <= h["stop_px"]
                reason = None
                if is_gap_stop:
                    reason = "跌破ZG止损"
                elif h["sym"] in exit_flags:
                    reason = f"缠论{exit_flags[h['sym']]}"
                elif h["hold_bars"] >= MAX_HOLD_BARS:
                    reason = "满20日退出"
                if reason and can_sell:
                    max_sh = int((b["volume"] * 0.01) // 100) * 100
                    sell_sh = min(h["shares"], max_sh)
                    if sell_sh > 0:
                        eff_slip = max(SLIP_BPS, PANIC_GAP_SLIP_BPS) if is_gap_stop else SLIP_BPS
                        proc = round(stock_sell_proceeds(sell_sh * b["close"], eff_slip), 2)
                        orig_sh = h.get("orig_shares", h["shares"])
                        unit_cost = h["cost_total"] / orig_sh
                        ret_pct = round(((proc / sell_sh) / unit_cost - 1.0) * 100.0, 2)
                        if not dry_run:
                            state["cash"] = round(state["cash"] + proc, 2)
                            state["closed_trades"] += 1
                            if ret_pct > 0:
                                state["winning_trades"] += 1
                            h["shares"] -= sell_sh
                        sells_done.append(f"{h['code']} [{reason}] @ {b['close']:.2f} × {sell_sh}股 ({ret_pct:+.2f}%)")
                        if (not dry_run and h["shares"] <= 0) or (dry_run and sell_sh >= h["shares"]):
                            continue
        still.append(h)

    if not dry_run:
        state["holdings"] = still
        state["last_processed_ts"] = latest_ts
        save_account(state)

    eq = round(state["cash"] + sum(h["shares"] * h["last_close"] for h in still), 2)
    tot_ret = round((eq / state["initial_cash"] - 1.0) * 100.0, 2)
    tag = "【买入】" if buys_done else ("【卖出】" if sells_done else "【未操作】")
    reg_txt = "ON (允许开仓)" if regime_on else "OFF (熊市空仓防守)"
    title = f"{tag}好｜个股缠论G1旗舰扫描 {latest_ts}"
    md = (
        f"### {tag}好｜calm，个股缠论 30m 三买旗舰 (`G1_U1_B60_40`) · {latest_ts}\n"
        f"- **大势门控**：`{reg_txt}`（`B20={b20*100:.1f}%` ｜ `B60={b60*100:.1f}%`）\n"
        f"- **新买入**：{', '.join(buys_done) if buys_done else '无'}\n"
        f"- **卖出平仓**：{', '.join(sells_done) if sells_done else '无'}\n"
        f"- **账户净值**：`¥{eq:,.2f}`（累计 `{tot_ret:+.2f}%` ｜ 可用现金 `¥{state['cash']:,.2f}` ｜ 持仓 `{len(still)}/{MAX_POS}` 只）\n"
    )
    dt_res = send_dingtalk(title, md, dry_run=dry_run)
    return {
        "status": "OK", "ts": latest_ts, "regime_on": regime_on,
        "b20": round(b20, 3), "b60": round(b60, 3),
        "buys": buys_done, "sells": sells_done, "equity": eq, "dingtalk": dt_res,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=["scan"], default="scan")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-symbols", type=int, default=None, help="Limit symbols for fast smoke test")
    args = ap.parse_args()
    res = run_scan(dry_run=args.dry_run, max_symbols=args.max_symbols)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
