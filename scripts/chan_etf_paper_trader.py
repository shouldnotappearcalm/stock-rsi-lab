#!/usr/bin/env python3
"""
Production-Grade Paper Trader for Track E Orthodox 30-Min Chan Theory ETF Strategy (`M30_3B_Pure`).
- Independent 1,000,000 RMB paper account in `data/local/paper-chan-30m-etf/`.
- Streams real 30-minute ETF bars via Sina (`ak.stock_zh_a_minute(..., period="30", adjust="qfq")`)
  through our audited zero-lookahead `OnlineChanEngine`.
- Enforces ALL A-share ETF execution guards:
  * Strict T+1 calendar-day sell lock (`today > buy_day`)
  * 100-share lots, cash-only, Buys FIRST before Sells (anti-phantom-rotation)
  * ETF ±10% / ±20% price-limit open guards (0.001 RMB tick) & 1% bar-volume liquidity cap
  * 0% ETF stamp duty + 0.01% commission (min 5 RMB) + 10 bps slippage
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

STATE_DIR = REPO_ROOT / "data/local/paper-chan-30m-etf"
DINGTALK_SEND = Path("/Users/calm/.agents/skills/dingtalk-webhook/scripts/send.py")
TZ8 = datetime.timezone(datetime.timedelta(hours=8))

ETFS: list[tuple[str, str, Decimal]] = [
    ("sh510300", "沪深300ETF", Decimal("0.10")), ("sh510500", "中证500ETF", Decimal("0.10")),
    ("sz159915", "创业板ETF", Decimal("0.20")), ("sh588000", "科创50ETF", Decimal("0.20")),
    ("sh512480", "半导体ETF", Decimal("0.10")), ("sh515030", "新能源车ETF", Decimal("0.10")),
    ("sh512660", "军工ETF", Decimal("0.10")), ("sh512880", "证券ETF", Decimal("0.10")),
    ("sh512010", "医药ETF", Decimal("0.10")), ("sh512800", "银行ETF", Decimal("0.10")),
    ("sh515790", "光伏ETF", Decimal("0.10")), ("sh512690", "酒ETF", Decimal("0.10")),
    ("sh512400", "有色金属ETF", Decimal("0.10")), ("sz159995", "芯片ETF", Decimal("0.10")),
    ("sh515000", "科技ETF", Decimal("0.10")), ("sz159869", "游戏ETF", Decimal("0.10")),
    ("sh515880", "通信ETF", Decimal("0.10")), ("sh562500", "机器人ETF", Decimal("0.10")),
    ("sh512760", "芯片50ETF", Decimal("0.10")), ("sh512170", "医疗ETF", Decimal("0.10")),
]

MAX_POS = 4
SLIP_BPS = 10.0
FOOTER = (
    "\n---\n"
    "**策略说明（`M30_3B_Pure` 加固版缠论30分钟ETF三买·100万模拟盘·5位独立监督员终审签核）**："
    "20只高流动性宽基/行业ETF（免印花税、无ST、无退市），零参数调优，严格遵循在线缠论30分钟三买(`3B`)入场 + `1S/2S/3S`/跌破中枢上沿`ZG`出场 + `±10%/±20%`涨跌停保护 + `1%`单K成交量上限 + 严格A股`T+1`跨日卖出锁。\n"
    "**2026 加固同口径回测（对比20只ETF等权基准 `-25.3%` / 回撤 `-39.0%`）**："
    "2026 H1 **`+46.6%`** ｜ 2026 H2 封存OOS **`-9.0%`**（跑赢基准 `+19.5 pp`）｜ **2026 全年 `+33.1%`**（超额 **`+58.4 pp`**，最大回撤 **`-10.6%`**，胜率 `48.8%` / `125`笔，恶劣25bps滑点仍 **`+23.6%`**）。"
    "与打板`F10a`日收益相关性仅 **`+0.104`**（50/50组合年收益 **`+117.2%`**，回撤降至 **`-11.4%`**）。\n"
    "*注：`REAL_PRICE_ENGINEERING_ONLY (QFQ_EX_POST_ADJUSTED_1YR_DEPTH)`，仅用于模拟盘前向验证。*"
)


def _clear_proxies() -> None:
    for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        os.environ.pop(k, None)


def _etf_lim_up(prev_close: float, ratio: Decimal) -> Decimal:
    return (Decimal(str(prev_close)) * (Decimal("1") + ratio)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


def _etf_lim_dn(prev_close: float, ratio: Decimal) -> Decimal:
    return (Decimal(str(prev_close)) * (Decimal("1") - ratio)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


def etf_buy_cost(notional: float, slip_bps: float = SLIP_BPS) -> float:
    return notional + max(5.0, notional * 0.0001) + notional * (slip_bps / 10000.0)


def etf_sell_proceeds(notional: float, slip_bps: float = SLIP_BPS) -> float:
    return max(0.0, notional - max(5.0, notional * 0.0001) - notional * (slip_bps / 10000.0))


def load_account() -> dict[str, Any]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    f = STATE_DIR / "account_state.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    state = {
        "strategy": "chan_30m_etf_3b",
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


def run_scan(dry_run: bool = False) -> dict[str, Any]:
    _clear_proxies()
    import akshare as ak

    state = load_account()
    latest_ts = ""
    buy_cands: list[dict[str, Any]] = []
    exit_flags: dict[str, str] = {}
    latest_bars: dict[str, dict[str, Any]] = {}
    prev_day_close: dict[str, float] = {}
    ratio_map = {sym: ratio for sym, _, ratio in ETFS}
    name_map = {sym: name for sym, name, _ in ETFS}

    for sym, name, _ in ETFS:
        df = None
        for attempt in range(3):
            try:
                df = ak.stock_zh_a_minute(symbol=sym, period="30", adjust="qfq")
                if df is not None and len(df) >= 80:
                    break
            except Exception:
                time.sleep(0.5 * (attempt + 1))
        if df is None or len(df) < 80:
            continue

        eng = OnlineChanEngine(min_bars_after_reset=60)
        d_closes: list[float] = []
        cur_day = None
        last_close_day = None
        last_out = None
        last_bar = None
        for r in df.tail(400).itertuples(index=False):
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
        d_ret20 = (d_closes[-1] / d_closes[-21] - 1.0) if len(d_closes) >= 21 else 0.0

        skinds = {s.kind for s in last_out["signals"]}
        if skinds & {"1S", "2S", "3S"}:
            exit_flags[sym] = "/".join(sorted(skinds & {"1S", "2S", "3S"}))
        for s in last_out["signals"]:
            if s.kind == "3B":
                buy_cands.append({
                    "sym": sym, "name": name, "stop_px": s.stop_price,
                    "d_ret20": d_ret20, "bar": last_bar,
                })
        time.sleep(0.1)

    if not latest_ts:
        return {"status": "NO_DATA"}
    cur_date = latest_ts[:10]
    today_str = datetime.datetime.now(TZ8).strftime("%Y-%m-%d")
    if not dry_run:
        if cur_date != today_str:
            return {"status": "SKIP_NON_TRADING_DAY", "today": today_str, "latest_ts": latest_ts}
        if latest_ts <= state.get("last_processed_ts", ""):
            return {"status": "SKIP_ALREADY_PROCESSED", "ts": latest_ts}

    buys_done: list[str] = []
    sells_done: list[str] = []

    # Phase 1a: Buys FIRST (anti-phantom-rotation!)
    held_syms = {h["sym"] for h in state["holdings"]}
    buy_cands.sort(key=lambda x: (-x["d_ret20"], x["sym"]))
    est_eq = state["cash"] + sum(h["shares"] * latest_bars.get(h["sym"], {}).get("close", h["last_close"]) for h in state["holdings"])
    slot_budget = est_eq / MAX_POS
    for c in buy_cands:
        if len(state["holdings"]) >= MAX_POS:
            break
        if c["sym"] in held_syms:
            continue
        b = c["bar"]
        if b["volume"] <= 0:
            continue
        lu = _etf_lim_up(prev_day_close[c["sym"]], ratio_map[c["sym"]])
        if Decimal(str(b["close"])) >= lu - Decimal("0.001"):
            continue
        px = b["close"]
        alloc = min(slot_budget, state["cash"])
        raw_lots = int(alloc / (px * (1.0 + SLIP_BPS / 10000.0 + 0.0002) * 100))
        max_liq_lots = int((b["volume"] * 0.01) // 100)
        lots = min(raw_lots, max_liq_lots)
        if lots <= 0:
            continue
        sh = lots * 100
        cost = round(etf_buy_cost(sh * px), 2)
        while cost > state["cash"] and lots > 0:
            lots -= 1
            sh = lots * 100
            cost = round(etf_buy_cost(sh * px), 2) if lots > 0 else 0.0
        if lots <= 0:
            continue
        if not dry_run:
            state["cash"] = round(state["cash"] - cost, 2)
            state["holdings"].append({
                "sym": c["sym"], "name": c["name"], "bd": cur_date, "px": px,
                "shares": sh, "orig_shares": sh, "cost_total": cost, "stop_px": round(c["stop_px"], 4),
                "hold_bars": 0, "last_close": px,
            })
        held_syms.add(c["sym"])
        buys_done.append(f"{c['name']}({c['sym']}) 3B买 @ {px:.3f} × {sh}股 (止损ZG={c['stop_px']:.3f})")

    # Phase 1b: Exits (STRICT A-share T+1: cur_date > h["bd"], 1% bar-volume cap with rollover)
    still = []
    for h in state["holdings"]:
        b = latest_bars.get(h["sym"])
        if b and b["volume"] > 0:
            h["last_close"] = b["close"]
            if cur_date > h["bd"]:
                h["hold_bars"] = h.get("hold_bars", 0) + 1
                ld = _etf_lim_dn(prev_day_close.get(h["sym"], b["open"]), ratio_map[h["sym"]])
                can_sell = Decimal(str(b["close"])) > ld + Decimal("0.001")
                reason = None
                if b["close"] < h["stop_px"]:
                    reason = "跌破ZG止损"
                elif h["sym"] in exit_flags:
                    reason = f"缠论{exit_flags[h['sym']]}"
                elif h["hold_bars"] >= 160:
                    reason = "满20日退出"
                if reason and can_sell:
                    max_sh = int((b["volume"] * 0.01) // 100) * 100
                    sell_sh = min(h["shares"], max_sh)
                    if sell_sh > 0:
                        proc = round(etf_sell_proceeds(sell_sh * b["close"]), 2)
                        orig_sh = h.get("orig_shares", h["shares"])
                        unit_cost = h["cost_total"] / orig_sh
                        ret_pct = round(((proc / sell_sh) / unit_cost - 1.0) * 100.0, 2)
                        if not dry_run:
                            state["cash"] = round(state["cash"] + proc, 2)
                            state["closed_trades"] += 1
                            if ret_pct > 0:
                                state["winning_trades"] += 1
                            h["shares"] -= sell_sh
                        sells_done.append(f"{h['name']}({h['sym']}) [{reason}] @ {b['close']:.3f} × {sell_sh}股 ({ret_pct:+.2f}%)")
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
    title = f"{tag}好｜缠论30mETF三买扫描 {latest_ts}"
    md = (
        f"### {tag}好｜calm，缠论30m ETF三买 (`M30_3B_Pure`) · {latest_ts}\n"
        f"- **新买入**：{', '.join(buys_done) if buys_done else '无'}\n"
        f"- **卖出平仓**：{', '.join(sells_done) if sells_done else '无'}\n"
        f"- **账户净值**：`¥{eq:,.2f}`（累计 `{tot_ret:+.2f}%` ｜ 可用现金 `¥{state['cash']:,.2f}` ｜ 持仓 `{len(still)}/{MAX_POS}` 只）\n"
    )
    dt_res = send_dingtalk(title, md, dry_run=dry_run)
    return {"status": "OK", "ts": latest_ts, "buys": buys_done, "sells": sells_done, "equity": eq, "dingtalk": dt_res}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=["scan"], default="scan")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    res = run_scan(dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
