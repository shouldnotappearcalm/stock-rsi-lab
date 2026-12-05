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
    "沪深主板非ST、总市值30-150亿、非昨日涨停、竞价涨幅>3.5%且**剔除一字板**、竞价金额>1000万、竞昨比>5%、"
    "竞价量/昨最大1分钟量>0.5、3个月内有涨停、昨换手<30%；双槽50%仓位，T+1收盘封板续持、断板收盘卖（近跌停锁死顺延）。\n"
    "**前向观察说明**：因免费源无历史多年1分钟K线，此前7条件日线代理回测呈负期望（且12月首周10只命中票中7只为一字板买不进），"
    "本模拟盘专门用于实盘前向验证完整10条件去除一字板后的真实表现。"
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

    # Paper-trade up to MAX_POSITIONS on buyable hits
    new_buys = []
    held_codes = {h["code"] for h in state["holdings"]}
    if buyable_hits and len(state["holdings"]) < MAX_POSITIONS:
        eq = state["cash"] + sum(h["shares"] * quotes.get(to_tx(h["code"]), {}).get("open", h["buy_px"]) for h in state["holdings"])
        for it in buyable_hits:
            if len(state["holdings"]) + len(new_buys) >= MAX_POSITIONS:
                break
            if it["code"] in held_codes:
                continue
            fill_px = round(it["open"] * (1.0 + BUY_SLIP), 2)
            lots = int(min(eq * 0.50, state["cash"]) / (fill_px * (1.0 + BUY_COMM) * 100.0))
            if lots <= 0:
                continue
            shares = lots * 100
            cost = round(shares * fill_px * (1.0 + BUY_COMM), 2)
            if cost > state["cash"]:
                continue
            rec = {
                "code": it["code"], "name": it["name"], "buy_day": today, "buy_px": fill_px,
                "open_px": it["open"], "shares": shares, "gap_pct": it["gap_pct"],
                "auc_wan": it["auc_wan"], "jzb": it["jzb"], "avm": it["avm"],
            }
            new_buys.append(rec)
            held_codes.add(it["code"])
            if not dry_run:
                state["cash"] = round(state["cash"] - cost, 2)
                state["holdings"].append(rec)
                append_trade({"phase": "auction_buy", "date": today, **rec})
        if not dry_run and new_buys:
            save_account(state)

    action_tag = "【买入】" if new_buys else "【未操作】"
    buy_lines = [f"- **{b['name']}({b['code']})**｜开盘 `{b['gap_pct']:+.2f}%`｜竞价 `{b['auc_wan']:.0f}万`｜竞昨比 `{b['jzb']:.1f}%`｜竞/1分 `{b['avm']:.2f}`｜买价 `¥{b['buy_px']}` × `{b['shares']}股`" for b in new_buys]
    ow_lines = [f"- {o['name']}({o['code']})｜开盘 `{o['gap_pct']:+.2f}%` [一字买不进]｜竞价 `{o['auc_wan']:.0f}万`｜竞昨比 `{o['jzb']:.1f}%`" for o in one_word_hits]
    md = (
        f"### {action_tag}好｜calm，竞价异动10条件·09:25选股 ({today})\n"
        f"- 沪深主板初筛 `{len(stage1)}` 只 → 精确命中可买 `{len(buyable_hits)}` 只 / 一字买不进 `{len(one_word_hits)}` 只\n"
        f"- **今日模拟买入 ({len(new_buys)} 笔)**：\n" + ("\n".join(buy_lines) if buy_lines else "- 无可买标的") +
        ("\n- **一字板拦截对照 (买不进未记账)**：\n" + "\n".join(ow_lines) if ow_lines else "") +
        f"\n- **当前账户**：可用现金 `¥{state['cash']:,.2f}` ｜ 持仓 `{len(state['holdings'])}/{MAX_POSITIONS}` 只"
    )
    dt_res = send_dingtalk(f"{action_tag}好｜竞价异动10条件选股 {today}", md, dry_run=dry_run)
    return {"status": "OK", "phase": "auction_scan", "buyable": buyable_hits, "one_word": one_word_hits, "new_buys": new_buys, "dingtalk": dt_res}


def phase_close_settle(session: requests.Session, state: dict[str, Any], today: str, dry_run: bool) -> dict[str, Any]:
    q_idx = fetch_qt_batch(session, ["sh000001"])
    live_d = q_idx.get("sh000001", {}).get("ts_str", "")[:8]
    if not dry_run and live_d and live_d != today.replace("-", ""):
        return {"status": "NON_TRADING_DAY", "today": today, "live_quote_date": live_d}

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

    equity = round(state["cash"] + mkt_val, 2)
    tot_ret = round((equity / state["initial_capital"] - 1.0) * 100.0, 2)
    if not dry_run:
        state["peak_equity"] = max(state["peak_equity"], equity)
        state["max_drawdown_pct"] = min(state["max_drawdown_pct"], round((equity / state["peak_equity"] - 1.0) * 100.0, 2))
        save_account(state)

    action_tag = "【卖出】" if sold_today else "【未操作】"
    wr = round(state["winning_trades"] / state["closed_trades"] * 100.0, 1) if state["closed_trades"] else 0.0
    md = (
        f"### {action_tag}好｜calm，竞价异动10条件·收盘结算 ({today} 15:05)\n"
        f"- **账户总资产**：`¥{equity:,.2f}`（累计收益 **`{tot_ret:+.2f}%`** ｜ 最大回撤 `{state['max_drawdown_pct']:+.2f}%`）\n"
        f"- **已平仓**：`{state['closed_trades']}` 笔（胜率 `{wr:.1f}%`）｜ **今日卖出**：{', '.join(sold_today) if sold_today else '无'}\n"
        f"- **当前持仓 ({len(state['holdings'])}/{MAX_POSITIONS})**：\n" + ("\n".join(f"  - {x}" for x in held_lines) if held_lines else "  - 空仓")
    )
    dt_res = send_dingtalk(f"{action_tag}好｜竞价异动10条件收盘结算 {today}", md, dry_run=dry_run)
    return {"status": "OK", "phase": "close_settle", "equity": equity, "dingtalk": dt_res}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", required=True, choices=["auction_scan", "close_settle"])
    ap.add_argument("--date", default=datetime.datetime.now(TZ8).strftime("%Y-%m-%d"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    session = make_session()
    state = load_account()
    res = phase_auction_scan(session, state, args.date, args.dry_run) if args.phase == "auction_scan" else phase_close_settle(session, state, args.date, args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
