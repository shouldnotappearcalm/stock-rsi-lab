#!/usr/bin/env python3
"""
Exact 10-Condition 09:25 Call-Auction Forward Paper Trader (1,000,000 RMB).

Features:
- 4x exponential-backoff retry + direct session bypassing local proxy.
- Non-trading-day guard via Tencent sh000001 live quote timestamp.
- Stage 1 (~3s): Batch scan all ~3,100 SH/SZ mainboard stocks via qt.gtimg.cn.
- Stage 2 (~2s): Fetch exact 5-day 1-min bars via web.ifzq.gtimg.cn + 60-day ZT check via Sina/local cache.
- Strictly rejects one-word limit-ups (open >= limit_up - 0.01) from buys while listing them transparently.
- Enforces harsh close-sell near-limit-down block (<= ld + 0.03 or <= ld * 1.003).
- DingTalk alerts prefixed with 【买入】/【卖出】/【未操作】 + keyword 「好」.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import time
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import akshare as ak
import requests

TZ8 = datetime.timezone(datetime.timedelta(hours=8))
REPO_ROOT = Path("/Users/calm/dev/git_repo/stock-rsi-lab")
STATE_DIR = REPO_ROOT / "data/local/paper-auction-0925"
SHARES_CACHE = REPO_ROOT / "data/local/daban-research-2024-2026/mainboard_shares_cache.json"
OHLCV_CACHE = REPO_ROOT / "data/local/daban-research-2024-2026/stock_ohlcv.json"
DINGTALK_SEND = Path("/Users/calm/.agents/skills/dingtalk-webhook/scripts/send.py")

INITIAL_CAPITAL = 1_000_000.0
MAX_POSITIONS = 2
BUY_SLIP = 0.0020
BUY_COMM = 0.0003
SELL_COMM = 0.0003
STAMP_DUTY = 0.0005

FOOTER = (
    "\n---\n"
    "**策略说明（`auction-surge-0925` 09:25竞价爆量10条件·100万前向观察模拟盘）**："
    "沪深主板非ST、总市值30-150亿、非昨日涨停、竞价涨幅>3.5%、竞价金额>1000万、竞昨比>5%、"
    "竞价量/昨最大1分钟量>0.5、3个月内有涨停、昨换手<30%；双槽50%仓位，非涨停开盘即时买，**涨停开盘09:25锁资挂排单（15:05按盘中破板成交、全天死封撤单退回）**，T+1断板收盘卖（近跌停锁死顺延）。\n"
    "**前向观察说明**：12月首周10只命中票中含3只全天死封一字（买不进）、4只盘中破板T字板、3只非涨停开盘；2026全年84只可成交T字板均值-2.67%（逆向选择），本模拟盘专门用于实盘前向验证完整10条件的真实表现。"
)


def _clear_proxies() -> None:
    for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        os.environ.pop(k, None)


def make_session() -> requests.Session:
    _clear_proxies()
    s = requests.Session()
    s.trust_env = False
    return s


def retry_call(fn, name: str, retries: int = 4, base_sleep: float = 1.0):
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            return fn()
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(base_sleep * (2 ** (attempt - 1)))
    raise RuntimeError(f"[{name}] failed after {retries} attempts: {last_err}")


def to_tx(code: str) -> str:
    return ("sh" if code.startswith("6") else "sz") + code


def calc_lu(pc: float) -> Decimal:
    return (Decimal(str(round(pc, 4))) * Decimal("1.10")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def calc_ld(pc: float) -> Decimal:
    return (Decimal(str(round(pc, 4))) * Decimal("0.90")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def load_account() -> dict[str, Any]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "daily_logs").mkdir(parents=True, exist_ok=True)
    acc = STATE_DIR / "account_state.json"
    if acc.exists():
        return json.loads(acc.read_text(encoding="utf-8"))
    return {
        "strategy": "auction_surge_0925",
        "created_at": datetime.datetime.now(TZ8).isoformat(),
        "initial_capital": INITIAL_CAPITAL,
        "cash": INITIAL_CAPITAL,
        "peak_equity": INITIAL_CAPITAL,
        "max_drawdown_pct": 0.0,
        "closed_trades": 0,
        "winning_trades": 0,
        "holdings": [],
        "pending_limit_orders": [],
    }


def save_account(state: dict[str, Any]) -> None:
    acc = STATE_DIR / "account_state.json"
    tmp = STATE_DIR / "account_state.json.tmp"
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, acc)


def append_trade(rec: dict[str, Any]) -> None:
    with (STATE_DIR / "trades_ledger.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def send_dingtalk(title: str, md_body: str, dry_run: bool = False) -> dict[str, Any]:
    full = md_body.rstrip() + FOOTER
    cmd = ["python3", str(DINGTALK_SEND), "--msgtype", "markdown", "--title", title, "--content", full]
    if dry_run:
        cmd.append("--dry-run")
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(f"DingTalk send failed: {res.stderr or res.stdout}")
    return json.loads(res.stdout)


def fetch_qt_batch(session: requests.Session, syms: list[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(syms), 80):
        batch = syms[i : i + 80]
        url = "https://qt.gtimg.cn/q=" + ",".join(batch)
        txt = retry_call(lambda u=url: session.get(u, timeout=10).text, f"qt_{i}")
        for line in txt.strip().splitlines():
            if '"' not in line or "=" not in line:
                continue
            sym = line.split("=")[0].replace("v_", "").strip()
            p = line.split('"')[1].split("~")
            if len(p) < 46:
                continue
            try:
                out[sym] = {
                    "name": p[1], "code": p[2],
                    "price": float(p[3] or 0), "prev_close": float(p[4] or 0),
                    "open": float(p[5] or 0), "vol_lots": float(p[6] or 0),
                    "high": float(p[33] or 0), "low": float(p[34] or 0),
                    "ts_str": p[30], "turn": float(p[38] or 0),
                    "fcap": float(p[44] or 0), "tcap": float(p[45] or 0),
                }
            except Exception:
                continue
    return out


def count_3m_zt(code: str, before_date: str) -> int:
    _clear_proxies()
    start_s = (datetime.date.fromisoformat(before_date) - datetime.timedelta(days=105)).strftime("%Y%m%d")
    end_s = before_date.replace("-", "")
    try:
        df = retry_call(
            lambda: ak.stock_zh_a_daily(symbol=to_tx(code), start_date=start_s, end_date=end_s, adjust=""),
            f"sina_3m_{code}", retries=3, base_sleep=0.5,
        )
        if df is None or len(df) < 2:
            return 0
        df = df[df["date"].astype(str) < before_date].tail(61)
        closes = [float(x) for x in df["close"].tolist()]
        return sum(1 for k in range(1, len(closes)) if Decimal(str(closes[k])) >= calc_lu(closes[k - 1]) - Decimal("0.01"))
    except Exception:
        return 0


def phase_auction_scan(session: requests.Session, state: dict[str, Any], today: str, dry_run: bool) -> dict[str, Any]:
    q_idx = fetch_qt_batch(session, ["sh000001"])
    live_d = q_idx.get("sh000001", {}).get("ts_str", "")[:8]
    if not dry_run and live_d and live_d != today.replace("-", ""):
        return {"status": "NON_TRADING_DAY", "today": today, "live_quote_date": live_d}

    if SHARES_CACHE.exists():
        mb_codes = sorted(json.loads(SHARES_CACHE.read_text()).keys())
    else:
        ohlcv = json.loads(OHLCV_CACHE.read_text())
        mb_codes = sorted(c for c in ohlcv if c.startswith(("000", "001", "002", "003", "600", "601", "603", "605")))

    quotes = fetch_qt_batch(session, [to_tx(c) for c in mb_codes])
    stage1 = []
    for sym, q in quotes.items():
        if "ST" in q["name"].upper() or "退" in q["name"]:
            continue
        if q["prev_close"] <= 0 or q["open"] <= 0:
            continue
        gap = q["open"] / q["prev_close"] - 1.0
        if 30.0 <= q["tcap"] <= 150.0 and gap > 0.035:
            stage1.append({**q, "gap_pct": round(gap * 100, 2)})

    buyable_hits, one_word_hits = [], []
    d_compact = today.replace("-", "")
    for row in stage1:
        code = row["code"]
        tx = to_tx(code)
        try:
            j = retry_call(lambda u=f"https://web.ifzq.gtimg.cn/appstock/app/day/query?code={tx}": session.get(u, timeout=10).json(), f"ifzq_{code}", retries=3, base_sleep=0.5)
            days_data = j["data"][tx]["data"]
            d_idx = next((i for i, x in enumerate(days_data) if x["date"] == d_compact), None)
            if d_idx is None:
                # Live 09:25:10 before 09:30 minute bar appears: use qt vol_lots as auction vol & days_data[0] as yesterday!
                auc_vol = row["vol_lots"]
                auc_amt = auc_vol * 100.0 * row["open"]
                d1_bars = days_data[0]["data"] if days_data else []
                d2_bars = days_data[1]["data"] if len(days_data) >= 2 else []
                d0_total_vol = auc_vol
            else:
                if d_idx + 1 >= len(days_data):
                    continue
                d0_bars = days_data[d_idx]["data"]
                d1_bars = days_data[d_idx + 1]["data"]
                d2_bars = days_data[d_idx + 2]["data"] if d_idx + 2 < len(days_data) else []
                if not d0_bars or not d1_bars:
                    continue
                p0 = d0_bars[0].split()
                auc_vol, auc_amt = float(p0[2]), float(p0[3])
                d0_total_vol = float(d0_bars[-1].split()[2])

            if not d1_bars or auc_vol <= 0:
                continue
            d1_vols = [float(x.split()[2]) for x in d1_bars]
            d1_tot = d1_vols[-1]
            d1_min = [d1_vols[0]] + [d1_vols[k] - d1_vols[k - 1] for k in range(1, len(d1_vols))]
            d1_max1m = max(d1_min) if d1_min else 0.0
            d1_close = float(d1_bars[-1].split()[1])
            d2_close = float(d2_bars[-1].split()[1]) if d2_bars else 0.0
            was_prev_zt = (d2_close > 0 and Decimal(str(d1_close)) >= calc_lu(d2_close) - Decimal("0.01"))
            prev_turn = row["turn"] * (d1_tot / d0_total_vol) if (d0_total_vol > 0 and row["turn"] > 0) else 0.0
            jzb = (auc_vol / d1_tot * 100.0) if d1_tot > 0 else 0.0
            avm = (auc_vol / d1_max1m) if d1_max1m > 0 else 0.0

            if was_prev_zt or jzb <= 5.0 or avm <= 0.5 or auc_amt <= 1e7 or prev_turn >= 30.0:
                continue
            zt_3m = count_3m_zt(code, today)
            if zt_3m < 1:
                continue
            lu = calc_lu(row["prev_close"])
            is_ow = Decimal(str(row["open"])) >= lu - Decimal("0.01")
            item = {
                "code": code, "name": row["name"], "open": row["open"], "prev_close": row["prev_close"],
                "gap_pct": row["gap_pct"], "auc_wan": round(auc_amt / 1e4, 1),
                "jzb": round(jzb, 1), "avm": round(avm, 2), "prev_turn": round(prev_turn, 1),
                "zt_3m": zt_3m, "tcap": row["tcap"], "is_one_word": is_ow,
            }
            if is_ow:
                one_word_hits.append(item)
            else:
                buyable_hits.append(item)
        except Exception:
            continue

    buyable_hits.sort(key=lambda x: (-x["auc_wan"], x["code"]))
    one_word_hits.sort(key=lambda x: (-x["auc_wan"], x["code"]))

    # Paper-trade up to MAX_POSITIONS:
    # 1) Buyable non-limit-up hits fill immediately at open * (1 + BUY_SLIP)
    # 2) Open-at-limit-up hits queue a pending_limit_order at limit_up (cash locked; filled at 15:05 ONLY if intraday low < limit_up - 0.005!)
    state.setdefault("pending_limit_orders", [])
    new_buys, queued_orders = [], []
    held_codes = {h["code"] for h in state["holdings"]} | {o["code"] for o in state["pending_limit_orders"]}
    used_slots = len(state["holdings"]) + len(state["pending_limit_orders"])
    eq = (
        state["cash"]
        + sum(o["reserved_cash"] for o in state["pending_limit_orders"])
        + sum(h["shares"] * quotes.get(to_tx(h["code"]), {}).get("open", h["buy_px"]) for h in state["holdings"])
    )
    avail_cash = state["cash"]
    for it in buyable_hits:
        if used_slots >= MAX_POSITIONS:
            break
        if it["code"] in held_codes:
            continue
        fill_px = round(it["open"] * (1.0 + BUY_SLIP), 2)
        lots = int(min(eq * 0.50, avail_cash) / (fill_px * (1.0 + BUY_COMM) * 100.0))
        if lots <= 0:
            continue
        shares = lots * 100
        cost = round(shares * fill_px * (1.0 + BUY_COMM), 2)
        if cost > avail_cash:
            continue
        rec = {
            "code": it["code"], "name": it["name"], "buy_day": today, "buy_px": fill_px,
            "open_px": it["open"], "shares": shares, "gap_pct": it["gap_pct"],
            "auc_wan": it["auc_wan"], "jzb": it["jzb"], "avm": it["avm"],
        }
        new_buys.append(rec)
        held_codes.add(it["code"])
        used_slots += 1
        avail_cash = round(avail_cash - cost, 2)
        if not dry_run:
            state["cash"] = avail_cash
            state["holdings"].append(rec)
            append_trade({"phase": "auction_buy", "date": today, **rec})

    for it in one_word_hits:
        if used_slots >= MAX_POSITIONS:
            break
        if it["code"] in held_codes:
            continue
        lu_px = float(calc_lu(it["prev_close"]))
        lots = int(min(eq * 0.50, avail_cash) / (lu_px * (1.0 + BUY_COMM) * 100.0))
        if lots <= 0:
            continue
        shares = lots * 100
        reserved = round(shares * lu_px * (1.0 + BUY_COMM), 2)
        if reserved > avail_cash:
            continue
        qrec = {
            "code": it["code"], "name": it["name"], "order_day": today, "limit_px": lu_px,
            "prev_close": it["prev_close"], "shares": shares, "reserved_cash": reserved,
            "gap_pct": it["gap_pct"], "auc_wan": it["auc_wan"], "jzb": it["jzb"], "avm": it["avm"],
        }
        queued_orders.append(qrec)
        held_codes.add(it["code"])
        used_slots += 1
        avail_cash = round(avail_cash - reserved, 2)
        if not dry_run:
            state["cash"] = avail_cash
            state["pending_limit_orders"].append(qrec)

    if not dry_run and (new_buys or queued_orders):
        save_account(state)

    action_tag = "【买入】" if new_buys else ("【挂单】" if queued_orders else "【未操作】")
    buy_lines = [f"- **{b['name']}({b['code']})**｜开盘 `{b['gap_pct']:+.2f}%`｜竞价 `{b['auc_wan']:.0f}万`｜竞昨比 `{b['jzb']:.1f}%`｜竞/1分 `{b['avm']:.2f}`｜买价 `¥{b['buy_px']}` × `{b['shares']}股`" for b in new_buys]
    q_lines = [f"- **{o['name']}({o['code']})**｜开盘涨停 `{o['gap_pct']:+.2f}%` [09:25挂涨停价¥{o['limit_px']}排单，盘中破板即成交/死封撤单]｜竞价 `{o['auc_wan']:.0f}万`｜竞昨比 `{o['jzb']:.1f}%`" for o in queued_orders]
    md = (
        f"### {action_tag}好｜calm，竞价异动10条件·09:25选股 ({today})\n"
        f"- 沪深主板初筛 `{len(stage1)}` 只 → 精确命中非涨停 `{len(buyable_hits)}` 只 / 涨停开盘 `{len(one_word_hits)}` 只\n"
        f"- **今日即时买入 ({len(new_buys)} 笔)**：\n" + ("\n".join(buy_lines) if buy_lines else "- 无") +
        (f"\n- **今日涨停排单 ({len(queued_orders)} 笔，15:05按是否破板核验)**：\n" + "\n".join(q_lines) if q_lines else "") +
        f"\n- **当前账户**：可用现金 `¥{avail_cash:,.2f}` ｜ 持仓 `{len(state['holdings']) + (len(new_buys) if dry_run else 0)}` + 排单 `{len(state['pending_limit_orders']) + (len(queued_orders) if dry_run else 0)}` / `{MAX_POSITIONS}` 槽"
    )
    dt_res = send_dingtalk(f"{action_tag}好｜竞价异动10条件选股 {today}", md, dry_run=dry_run)
    return {"status": "OK", "phase": "auction_scan", "buyable": buyable_hits, "one_word": one_word_hits, "new_buys": new_buys, "queued_orders": queued_orders, "dingtalk": dt_res}


def phase_close_settle(session: requests.Session, state: dict[str, Any], today: str, dry_run: bool) -> dict[str, Any]:
    q_idx = fetch_qt_batch(session, ["sh000001"])
    live_d = q_idx.get("sh000001", {}).get("ts_str", "")[:8]
    if not dry_run and live_d and live_d != today.replace("-", ""):
        return {"status": "NON_TRADING_DAY", "today": today, "live_quote_date": live_d}

    # Step 1: Settle today's pending_limit_orders (T-board broke open -> filled at limit_px; dead one-word -> expired unfilled!)
    state.setdefault("pending_limit_orders", [])
    tboard_fills, one_word_expired = [], []
    if state["pending_limit_orders"]:
        q_pend = fetch_qt_batch(session, [to_tx(o["code"]) for o in state["pending_limit_orders"]])
        rem_pending = []
        for o in state["pending_limit_orders"]:
            if o["order_day"] > today:
                rem_pending.append(o); continue
            q = q_pend.get(to_tx(o["code"]))
            if not q or q["low"] <= 0:
                rem_pending.append(o); continue
            broke_open = q["low"] < o["limit_px"] - 0.005
            if broke_open:
                hrec = {
                    "code": o["code"], "name": o["name"], "buy_day": o["order_day"],
                    "buy_px": o["limit_px"], "open_px": o["limit_px"], "shares": o["shares"],
                    "gap_pct": o["gap_pct"], "auc_wan": o["auc_wan"], "jzb": o["jzb"], "avm": o["avm"],
                    "entry_type": "tboard_queue_fill",
                }
                if not dry_run:
                    state["holdings"].append(hrec)
                    append_trade({"phase": "tboard_queue_fill", "date": today, "day_low": q["low"], **hrec})
                tboard_fills.append(f"{o['name']}({o['code']}) 盘中破板(低¥{q['low']})→按涨停¥{o['limit_px']}成交×{o['shares']}股")
            else:
                if not dry_run:
                    state["cash"] = round(state["cash"] + o["reserved_cash"], 2)
                    append_trade({"phase": "one_word_unfilled", "date": today, **o})
                one_word_expired.append(f"{o['name']}({o['code']}) 全天死封一字→撤单退回¥{o['reserved_cash']:,.0f}")
        if not dry_run:
            state["pending_limit_orders"] = rem_pending

    sold_today, held_lines = [], []
    if state["holdings"]:
        q_held = fetch_qt_batch(session, [to_tx(h["code"]) for h in state["holdings"]])
        still = []
        for h in state["holdings"]:
            q = q_held.get(to_tx(h["code"]))
            if not q or q["price"] <= 0:
                still.append(h); continue
            if h["buy_day"] == today:
                still.append(h); continue
            lu, ld = calc_lu(q["prev_close"]), calc_ld(q["prev_close"])
            cdec = Decimal(str(q["price"]))
            if cdec >= lu - Decimal("0.01"):
                still.append(h); continue  # still sealed ZT -> hold
            if cdec <= ld + Decimal("0.03") or q["price"] <= float(ld) * 1.003:
                still.append(h); continue  # harsh near-limit-down block
            proceeds = h["shares"] * q["price"] * (1.0 - SELL_COMM - STAMP_DUTY)
            ret_pct = round(((q["price"] * (1.0 - SELL_COMM - STAMP_DUTY)) / (h["buy_px"] * (1.0 + BUY_COMM)) - 1.0) * 100.0, 2)
            if not dry_run:
                state["cash"] = round(state["cash"] + proceeds, 2)
                state["closed_trades"] += 1
                if ret_pct > 0:
                    state["winning_trades"] += 1
                append_trade({"phase": "close_sell", "date": today, **h, "sell_px": q["price"], "ret_pct": ret_pct})
            sold_today.append(f"{h['name']}({h['code']}) @ ¥{q['price']} ({ret_pct:+.2f}%)")
        if not dry_run:
            state["holdings"] = still

    q_final = fetch_qt_batch(session, [to_tx(h["code"]) for h in state["holdings"]]) if state["holdings"] else {}
    mkt_val = 0.0
    for h in state["holdings"]:
        px = q_final.get(to_tx(h["code"]), {}).get("price") or h["buy_px"]
        mkt_val += h["shares"] * px
        pnl = (px / h["buy_px"] - 1.0) * 100.0
        held_lines.append(f"{h['name']}({h['code']}) {h['shares']}股 现价¥{px} ({pnl:+.2f}%)")

    pending_cash = sum(o["reserved_cash"] for o in state.get("pending_limit_orders", []))
    equity = round(state["cash"] + pending_cash + mkt_val, 2)
    tot_ret = round((equity / state["initial_capital"] - 1.0) * 100.0, 2)
    if not dry_run:
        state["peak_equity"] = max(state["peak_equity"], equity)
        state["max_drawdown_pct"] = min(state["max_drawdown_pct"], round((equity / state["peak_equity"] - 1.0) * 100.0, 2))
        save_account(state)

    action_tag = "【卖出】" if sold_today else ("【买入】" if tboard_fills else "【未操作】")
    wr = round(state["winning_trades"] / state["closed_trades"] * 100.0, 1) if state["closed_trades"] else 0.0
    md = (
        f"### {action_tag}好｜calm，竞价异动10条件·收盘结算 ({today} 15:05)\n"
        f"- **账户总资产**：`¥{equity:,.2f}`（累计收益 **`{tot_ret:+.2f}%`** ｜ 最大回撤 `{state['max_drawdown_pct']:+.2f}%`）\n"
        f"- **已平仓**：`{state['closed_trades']}` 笔（胜率 `{wr:.1f}%`）｜ **今日卖出**：{', '.join(sold_today) if sold_today else '无'}\n"
        + (f"- **涨停排单破板成交**：{'；'.join(tboard_fills)}\n" if tboard_fills else "")
        + (f"- **全天死封撤单退回**：{'；'.join(one_word_expired)}\n" if one_word_expired else "")
        + f"- **当前持仓 ({len(state['holdings'])}/{MAX_POSITIONS})**：\n" + ("\n".join(f"  - {x}" for x in held_lines) if held_lines else "  - 空仓")
    )
    dt_res = send_dingtalk(f"{action_tag}好｜竞价异动10条件收盘结算 {today}", md, dry_run=dry_run)
    return {"status": "OK", "phase": "close_settle", "equity": equity, "dingtalk": dt_res}


def phase_pre_close_sell(session: requests.Session, state: dict[str, Any], today: str, dry_run: bool) -> dict[str, Any]:
    """14:52 尾盘即时卖出执行与钉钉提醒（距15:00收盘留出5~8分钟下单时间）。"""
    q_idx = fetch_qt_batch(session, ["sh000001"])
    live_d = q_idx.get("sh000001", {}).get("ts_str", "")[:8]
    if not dry_run and live_d and live_d != today.replace("-", ""):
        return {"status": "NON_TRADING_DAY", "phase": "pre_close_sell", "today": today, "live_quote_date": live_d}

    eligible = [h for h in state["holdings"] if h["buy_day"] < today]
    if not eligible:
        return {"status": "NO_ELIGIBLE_HOLDINGS", "phase": "pre_close_sell", "today": today}

    q_held = fetch_qt_batch(session, [to_tx(h["code"]) for h in state["holdings"]])
    still, sold_now, keep_notes = [], [], []
    for h in state["holdings"]:
        if h["buy_day"] >= today:
            still.append(h); continue
        q = q_held.get(to_tx(h["code"]))
        if not q or q["price"] <= 0:
            still.append(h); continue
        lu, ld = calc_lu(q["prev_close"]), calc_ld(q["prev_close"])
        cdec = Decimal(str(q["price"]))
        if cdec >= lu - Decimal("0.01"):
            keep_notes.append(f"{h['name']}({h['code']}) 封板中 ¥{q['price']} → 继续持有")
            still.append(h); continue
        if cdec <= ld + Decimal("0.03") or q["price"] <= float(ld) * 1.003:
            keep_notes.append(f"{h['name']}({h['code']}) 跌停附近卖不出 ¥{q['price']} → 顺延")
            still.append(h); continue
        proceeds = h["shares"] * q["price"] * (1.0 - SELL_COMM - STAMP_DUTY)
        ret_pct = round(((q["price"] * (1.0 - SELL_COMM - STAMP_DUTY)) / (h["buy_px"] * (1.0 + BUY_COMM)) - 1.0) * 100.0, 2)
        if not dry_run:
            state["cash"] = round(state["cash"] + proceeds, 2)
            state["closed_trades"] += 1
            if ret_pct > 0:
                state["winning_trades"] += 1
            append_trade({"phase": "pre_close_sell", "date": today, **h, "sell_px": q["price"], "ret_pct": ret_pct})
        sold_now.append(f"**{h['name']}({h['code']})** 卖出 `{h['shares']}` 股 @ `¥{q['price']}`（盈亏 **`{ret_pct:+.2f}%`**）")

    if not dry_run and sold_now:
        state["holdings"] = still
        save_account(state)

    if not sold_now:
        return {"status": "NO_SELL_NEEDED", "phase": "pre_close_sell", "today": today, "kept": keep_notes}

    md = (
        f"### 【卖出】好｜calm，竞价异动10条件·尾盘即时卖出提醒 ({today} 14:52)\n"
        f"- **立即卖出（距收盘集合竞价还有约 5 分钟）**：\n" + "\n".join(f"  - {s}" for s in sold_now)
        + ("\n- **继续保留持仓**：\n" + "\n".join(f"  - {k}" for k in keep_notes) if keep_notes else "")
        + f"\n- **卖出后可用现金**：`¥{state['cash']:,.2f}` ｜ 剩余持仓 `{len(still)}/{MAX_POSITIONS}` 只"
    )
    dt_res = send_dingtalk(f"【卖出】好｜竞价异动10条件尾盘卖出 {today} 14:52", md, dry_run=dry_run)
    return {"status": "OK", "phase": "pre_close_sell", "sold": sold_now, "kept": keep_notes, "dingtalk": dt_res}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", required=True, choices=["auction_scan", "pre_close_sell", "close_settle"])
    ap.add_argument("--date", default=datetime.datetime.now(TZ8).strftime("%Y-%m-%d"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    session = make_session()
    state = load_account()
    if args.phase == "auction_scan":
        res = phase_auction_scan(session, state, args.date, args.dry_run)
    elif args.phase == "pre_close_sell":
        res = phase_pre_close_sell(session, state, args.date, args.dry_run)
    else:
        res = phase_close_settle(session, state, args.date, args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
