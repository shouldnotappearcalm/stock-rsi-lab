#!/usr/bin/env python3
"""Production-hardened Multi-Strategy 1,000,000 RMB Paper-Trading Runner for A-Share Daban.

Supports 4 isolated 1,000,000 RMB accounts (--strategy):
  - b13_v3        : B13_BrokenOpenCut (benchmark, 09:33-11:30, max 3)
  - f6a_triengine : F6a_TriEngine_Flagship (3 engines, 09:33-14:00, max 3)
  - f6b_turbo50   : F6b_B13_Turbo_W50_P2 (50%/45% turbo, 09:33-11:30, max 2)
  - f1b_20cm      : F1b_20cm_Promo_OpenCut (pure 20cm ChiNext/STAR, 09:33-14:00, max 3)

Features:
- 4x exponential-backoff retry + proxy-bypass fallback + non-trading-day auto-skip.
- Atomic state persistence & per-phase idempotency.
- Hard >= 09:33:00 no-flash-seal & one-word rejection, Decimal ROUND_HALF_UP limits, 100-share lots, 20bps/side.
- Every DingTalk Markdown notification includes keyword '好', strategy description, and backtest benchmark.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
import time
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import akshare as ak
import requests

TZ8 = datetime.timezone(datetime.timedelta(hours=8))
REPO_ROOT = Path("/Users/calm/dev/git_repo/stock-rsi-lab")
DINGTALK_SEND = Path("/Users/calm/.agents/skills/dingtalk-webhook/scripts/send.py")

KPL_HIS_URL = "https://apphis.longhuvip.com/w1/api/index.php"
KPL_BASE = {"apiv": "w35", "PhoneOSNew": "1", "VerSion": "5.13.0.2"}
H_KPL = {"User-Agent": "Dalvik/2.1.0"}
FEE_ONE_WAY = 0.0020
INITIAL_CAPITAL = 1_000_000.0
MIN_SEAL_SECS = 300.0        # Unified HARD >= 09:35:00 no-flash-seal ban across all strategies
MAX_SEALED_STALE_MINS = 5.0  # Live anti-dead-seal guard: skip stocks already sealed > 5 min before scan

STRATEGIES: dict[str, dict[str, Any]] = {
    "b13_v3": {
        "label": "打板v3(B13双引擎)",
        "state_dir": REPO_ROOT / "data/local/paper-daban-v3",
        "max_positions": 3,
        "min_seal_secs": 300.0,
        "scan_end_mins": 120.0,   # 11:30
        "scan_end_hhmm": (11, 32),
        "harsh_sell": True,
        "footer": (
            "\n---\n"
            "**策略说明（`B13_BrokenOpenCut` 打板v3·低回撤基准·100万模拟盘）**：主板/创业板/科创板全覆盖，统一强制`>=09:35`防秒板+盘中防买死封股(`<=5分钟`)+严苛卖不出规则(-7%恐慌竞价/近跌停顺延+100bps竞价滑点)。"
            "大盘10日线多头+放量时启动双引擎：S1(40%仓)主线弱转强；S2(30%仓)高晋级低位主线首板，退出采用`BrokenOpenCut`。\n"
            "**统一严苛口径回测（`>=09:35`+严苛卖不出+100bps竞价滑点）**："
            "2024 `+42.1%` ｜ 2025 `+5.6%` ｜ 2026 YTD **`+71.5%`**（回撤仅 **`-5.5%`**，10/10 MC全正中位 `+41.8%`）｜ 2026 9–12月 `+9.1%`。"
        ),
    },
    "f6a_triengine": {
        "label": "打板F6a(三引擎均衡)",
        "state_dir": REPO_ROOT / "data/local/paper-daban-f6a",
        "max_positions": 3,
        "min_seal_secs": 300.0,
        "scan_end_mins": 270.0,   # 14:00
        "scan_end_hhmm": (14, 5),
        "harsh_sell": True,
        "footer": (
            "\n---\n"
            "**策略说明（`F6a_TriEngine` 三引擎均衡·100万模拟盘）**：主板/创业板/科创板全覆盖，统一强制`>=09:35`+盘中防买死封股(`<=5分钟`)+严苛卖不出规则，扫描至`14:00`。"
            "大盘10日线多头+放量时：S1(45%)弱转强 + S2(35%)高晋级低位首板 + S3(30%)午盘高溢价主线，退出采用`BrokenOpenCut`。\n"
            "**统一严苛口径回测（`>=09:35`+严苛卖不出+100bps竞价滑点）**："
            "2024 `+37.9%` ｜ 2025 **`+123.6%`** ｜ 2026 YTD **`+53.6%`**（回撤 `-8.5%`，10/10 MC全正中位 `+24.5%`）｜ 2026 9–12月 `+10.4%`。"
        ),
    },
    "f7_allweather_ice": {
        "label": "打板F7(全天候冰点旗舰)",
        "state_dir": REPO_ROOT / "data/local/paper-daban-f7",
        "max_positions": 2,
        "min_seal_secs": 300.0,
        "scan_end_mins": 270.0,
        "scan_end_hhmm": (14, 5),
        "harsh_sell": True,
        "footer": (
            "\n---\n"
            "**策略说明（`F7_AllWeather_Ice` 全天候冰点旗舰·100万模拟盘·审计PASS）**：主板/创业板/科创板全覆盖，统一强制`>=09:35`+防买死封股(`<=5分钟`)+严苛卖不出规则，双槽`50%/45%`。"
            "牛市三引擎(S1/S2/S3) + 熊市S4情绪冰点(`mood<=30`,09:35-10:30)早盘低位首板反攻，退出采用`BrokenOpenCut`。\n"
            "**统一严苛口径回测（`>=09:35`+严苛卖不出+100bps竞价滑点）**："
            "2024 **`+186.7%`** ｜ 2025 **`+106.7%`** ｜ 2026 YTD **`+98.4%`**（回撤 `-12.3%`，10/10 MC全正中位 `+61.4%`）｜ 2026 9–12月 **`+28.0%`**（8/10 MC中位 `+29.8%`）。"
        ),
    },
    "f8a_bias12_holdg2d": {
        "label": "打板F8a(防追高阳线续持)",
        "state_dir": REPO_ROOT / "data/local/paper-daban-f8a",
        "max_positions": 2,
        "min_seal_secs": 300.0,
        "scan_end_mins": 270.0,
        "scan_end_hhmm": (14, 5),
        "exit_mode": "HoldGreen2D",
        "harsh_sell": True,
        "bias20_max": 0.12,
        "footer": (
            "\n---\n"
            "**策略说明（`F8a / R8_06` 防追高阳线续持·100万模拟盘·最稳首选）**：主板/创业板/科创板全覆盖，强制`>=09:35`+`BIAS20<=12%`防追高+防买死封股(`<=5分钟`)+严苛卖不出规则，双槽`65%/55%`。"
            "五引擎：牛市S1/S2/S3 + 熊市S4情绪冰点(`mood<=30`) + S5急跌低情绪(`cyb5d<=-6%或sh5d<=-3.5%且mood<=45`)；退出`BrokenOpenCut`+`HoldGreen2D`(T+1收阳>=+1%续持至T+2)。\n"
            "**统一严苛口径回测（`>=09:35`+严苛卖不出+100bps竞价滑点）**："
            "2024 **`+105.8%`** ｜ 2025 **`+94.4%`** ｜ 2026 YTD **`+230.8%`**（回撤 `-17.6%`，9/10 MC中位 `+75.3%`）｜ 2026 9–12月 **`+55.8%`**（8/10 MC中位 `+25.0%`）。"
        ),
    },
    "f8b_w75_holds2d": {
        "label": "打板F8b(强阳续持75%)",
        "state_dir": REPO_ROOT / "data/local/paper-daban-f8b",
        "max_positions": 2,
        "min_seal_secs": 300.0,
        "scan_end_mins": 270.0,
        "scan_end_hhmm": (14, 5),
        "exit_mode": "HoldStrongGreen2D",
        "harsh_sell": True,
        "footer": (
            "\n---\n"
            "**策略说明（`F8b / R8_07` 强阳续持75%·100万模拟盘）**：主板/创业板/科创板全覆盖，强制`>=09:35`+防买死封股(`<=5分钟`)+严苛卖不出规则，双槽优先加权`75%/60%`。"
            "五引擎(S1/S2/S3+S4冰点+S5急跌低情绪)；退出`BrokenOpenCut`+`HoldStrongGreen2D`(T+1大阳>=+3%续持至T+2)。\n"
            "**统一严苛口径回测（`>=09:35`+严苛卖不出+100bps竞价滑点）**："
            "2024 **`+113.9%`** ｜ 2025 **`+96.6%`** ｜ 2026 YTD **`+262.0%`**（回撤 `-17.0%`，10/10 MC全正中位 `+89.2%`）｜ 2026 9–12月 **`+61.9%`**（8/10 MC中位 `+30.8%`）。"
        ),
    },
    "f8c_w75_holdg2d": {
        "label": "打板F8c(阳线续持75%)",
        "state_dir": REPO_ROOT / "data/local/paper-daban-f8c",
        "max_positions": 2,
        "min_seal_secs": 300.0,
        "scan_end_mins": 270.0,
        "scan_end_hhmm": (14, 5),
        "exit_mode": "HoldGreen2D",
        "harsh_sell": True,
        "footer": (
            "\n---\n"
            "**策略说明（`F8c / R8_08` 阳线续持75%·100万模拟盘·3年收益最高）**：主板/创业板/科创板全覆盖，强制`>=09:35`+防买死封股(`<=5分钟`)+严苛卖不出规则，双槽优先加权`75%/60%`。"
            "五引擎(S1/S2/S3+S4冰点+S5急跌低情绪)；退出`BrokenOpenCut`+`HoldGreen2D`(T+1收阳>=+1%续持至T+2)。\n"
            "**统一严苛口径回测（`>=09:35`+严苛卖不出+100bps竞价滑点）**："
            "2024 **`+162.7%`** ｜ 2025 **`+104.7%`** ｜ 2026 YTD **`+277.1%`**（回撤 `-17.0%`，10/10 MC全正中位 `+72.1%`）｜ 2026 9–12月 **`+61.9%`**（8/10 MC中位 `+29.6%`）。"
        ),
    },
    "f10a_gapcap5_holdg2d": {
        "label": "打板F10a(控高开5%旗舰)",
        "state_dir": REPO_ROOT / "data/local/paper-daban-f10a",
        "max_positions": 2,
        "min_seal_secs": 300.0,
        "scan_end_mins": 270.0,
        "scan_end_hhmm": (14, 5),
        "exit_mode": "HoldGreen2D",
        "harsh_sell": True,
        "max_open_gap": 0.05,
        "footer": (
            "\n---\n"
            "**策略说明（`F10a / R10_06` 控高开5%阳线续持·100万模拟盘·5位独立监督员签核）**：主板/创业板/科创板全覆盖，强制`>=09:35`+首板开盘涨幅`<=5%`防过热陷阱+防买死封股(`<=5分钟`)+严苛卖不出规则，双槽优先加权`75%/60%`。"
            "五引擎(S1弱转强+S2高晋级首板+S3午盘主线+S4冰点+S5急跌低情绪)；退出`BrokenOpenCut`+`HoldGreen2D`(T+1收阳>=+1%续持至T+2)。\n"
            "**Round 10 强化严苛回测（1%流动性上限+法定费率+100bps滑点+10-seed MC）**："
            "2024 **`+78.0%`** ｜ 2025 **`+179.1%`** ｜ 2026 YTD **`+233.1%`**（回撤 `-18.0%`，10/10 MC全正中位 `+61.4%`，09:33下 `+253.3%`）｜ 2026 9–12月 **`+69.7%`**（7/10 MC中位 `+24.7%`，09:33下 `+56.2%`）。\n"
            "*注：`REAL_PRICE_ENGINEERING_ONLY`，与F8c同属核心家族升级版。*"
        ),
    },
    "f10b_opentp8_gap6_holdg2d": {
        "label": "打板F10b(高开8%止盈)",
        "state_dir": REPO_ROOT / "data/local/paper-daban-f10b",
        "max_positions": 2,
        "min_seal_secs": 300.0,
        "scan_end_mins": 270.0,
        "scan_end_hhmm": (14, 5),
        "exit_mode": "HoldGreen2D",
        "harsh_sell": True,
        "max_open_gap": 0.06,
        "open_tp_pct": 0.08,
        "footer": (
            "\n---\n"
            "**策略说明（`F10b / R10_05` 高开8%锁盈+控高开6%·100万模拟盘·5位独立监督员签核）**：主板/创业板/科创板全覆盖，强制`>=09:35`+首板开盘`<=6%`+防买死封股(`<=5分钟`)+严苛卖不出规则，双槽`75%/60%`。"
            "五引擎(S1..S5)；退出在`BrokenOpenCut`+`HoldGreen2D`基础上，新增`OpenTP8`(T+1非涨停高开`>=+8%`即于开盘锁盈释放现金)。\n"
            "**Round 10 强化严苛回测（1%流动性上限+法定费率+100bps滑点+10-seed MC）**："
            "2024 **`+98.1%`** ｜ 2025 **`+93.8%`** ｜ 2026 YTD **`+235.1%`**（回撤 `-18.0%`，10/10 MC全正中位 `+67.5%`）｜ 2026 9–12月 **`+64.1%`**（8/10 MC中位 `+12.2%`）。\n"
            "*注：`REAL_PRICE_ENGINEERING_ONLY`，与F8c同属核心家族。*"
        ),
    },
}


def make_direct_session() -> requests.Session:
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


def limit_ratio_dec(code: str, name: str) -> Decimal | None:
    if "ST" in name.upper() or code.startswith(("4", "8", "920")):
        return None
    if code.startswith(("300", "301", "688", "689")):
        return Decimal("0.20")
    if code.startswith(("0", "6")):
        return Decimal("0.10")
    return None


def calc_limit_up(prev_close: float, ratio: Decimal) -> Decimal:
    return (Decimal(str(prev_close)) * (Decimal("1") + ratio)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def calc_limit_down(prev_close: float, ratio: Decimal) -> Decimal:
    return (Decimal(str(prev_close)) * (Decimal("1") - ratio)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def code_to_tx(code: str) -> str:
    if code.startswith(("6", "9")):
        return f"sh{code}"
    if code.startswith(("4", "8")):
        return f"bj{code}"
    return f"sz{code}"


def fetch_qt_quotes(session: requests.Session, tx_symbols: list[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not tx_symbols:
        return out
    for i in range(0, len(tx_symbols), 40):
        batch = tx_symbols[i:i + 40]
        url = "https://qt.gtimg.cn/q=" + ",".join(batch)
        text = retry_call(lambda u=url: _http_text(session, u), f"qt_quotes_{i}")
        for line in text.splitlines():
            if "=" not in line or '"' not in line:
                continue
            sym = line.split("=")[0].replace("v_", "").strip()
            parts = line.split('"')[1].split("~")
            if len(parts) < 35:
                continue
            try:
                out[sym] = {
                    "name": parts[1], "code": parts[2],
                    "price": float(parts[3] or 0), "prev_close": float(parts[4] or 0),
                    "open": float(parts[5] or 0), "volume": float(parts[6] or 0),
                    "ts_str": parts[30], "high": float(parts[33] or 0), "low": float(parts[34] or 0),
                }
            except ValueError:
                continue
    return out


def _http_text(session: requests.Session, url: str) -> str:
    r = session.get(url, timeout=10)
    r.raise_for_status()
    return r.text


def fetch_kpl_his_pool(session: requests.Session, day: str, pid_type: int) -> list[list]:
    rows, seen, idx = [], set(), 0
    while True:
        params = {**KPL_BASE, "a": "HisDaBanList", "c": "HisHomeDingPan",
                  "Day": day, "PidType": str(pid_type), "Order": "0", "st": "60", "Index": str(idx), "Is_st": "1"}

        def _get(p=params):
            r = session.get(KPL_HIS_URL, params=p, headers=H_KPL, timeout=12)
            r.raise_for_status()
            return r.json().get("list") or []

        batch = retry_call(_get, f"kpl_his_{day}_p{pid_type}_{idx}")
        if not batch:
            break
        added = 0
        for row in batch:
            c = str(row[0])
            if c not in seen:
                seen.add(c)
                rows.append(row)
                added += 1
        if len(batch) < 60 or added == 0 or idx >= 540:
            break
        idx += 60
    return rows


def fetch_kpl_his_mood(session: requests.Session, day: str) -> int:
    params = {**KPL_BASE, "a": "DiskReview", "c": "HisHomeDingPan", "Day": day}

    def _get():
        r = session.get(KPL_HIS_URL, params=params, headers=H_KPL, timeout=10)
        r.raise_for_status()
        s = str((r.json().get("info") or {}).get("strong") or "")
        return int(s) if s.isdigit() else 50

    return retry_call(_get, f"kpl_mood_{day}")


def _clear_proxies() -> None:
    for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        os.environ.pop(k, None)


def fetch_index_daily_sina(symbol: str) -> list[dict[str, Any]]:
    _clear_proxies()

    def _get():
        df = ak.stock_zh_index_daily(symbol=symbol)
        tail = df.tail(35)
        return [{"date": str(r.date), "open": float(r.open), "close": float(r.close), "volume": float(r.volume)}
                for r in tail.itertuples(index=False)]

    return retry_call(_get, f"sina_idx_{symbol}")


def fetch_stock_prev_20d_stats(code: str, before_date: str) -> tuple[float, float]:
    """Return (prev_20d_ret, prev_bias20) strictly before `before_date`."""
    _clear_proxies()
    sym = code_to_tx(code)
    start_s = (datetime.date.fromisoformat(before_date) - datetime.timedelta(days=50)).strftime("%Y%m%d")
    end_s = before_date.replace("-", "")

    def _get():
        df = ak.stock_zh_a_daily(symbol=sym, start_date=start_s, end_date=end_s, adjust="")
        if df is None or len(df) == 0:
            return (0.0, 0.0)
        df = df[df["date"].astype(str) < before_date]
        if len(df) < 21:
            return (0.0, 0.0)
        closes = [float(x) for x in df["close"].iloc[-21:]]
        c_last, c_21 = closes[-1], closes[0]
        ret20 = (c_last / c_21 - 1.0) if c_21 > 0 else 0.0
        ma20 = sum(closes[-20:]) / 20.0
        bias20 = (c_last / ma20 - 1.0) if ma20 > 0 else 0.0
        return (ret20, bias20)

    try:
        return retry_call(_get, f"sina_20d_{code}", retries=3, base_sleep=0.6)
    except Exception:
        return (0.0, 0.0)


def fetch_stock_prev_20d_ret(code: str, before_date: str) -> float:
    return fetch_stock_prev_20d_stats(code, before_date)[0]


def load_account(strategy_id: str) -> dict[str, Any]:
    sdir = STRATEGIES[strategy_id]["state_dir"]
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "daily_logs").mkdir(parents=True, exist_ok=True)
    acc_file = sdir / "account_state.json"
    if acc_file.exists():
        return json.loads(acc_file.read_text(encoding="utf-8"))
    state = {
        "strategy": strategy_id,
        "label": STRATEGIES[strategy_id]["label"],
        "created_at": datetime.datetime.now(TZ8).isoformat(),
        "initial_capital": INITIAL_CAPITAL,
        "cash": INITIAL_CAPITAL,
        "peak_equity": INITIAL_CAPITAL,
        "max_drawdown_pct": 0.0,
        "holdings": [],
        "closed_trades": 0,
        "winning_trades": 0,
        "daily_context": {},
        "completed_phases": {},
    }
    save_account(strategy_id, state)
    return state


def save_account(strategy_id: str, state: dict[str, Any]) -> None:
    acc_file = STRATEGIES[strategy_id]["state_dir"] / "account_state.json"
    tmp = acc_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, acc_file)


def append_trade(strategy_id: str, rec: dict[str, Any]) -> None:
    with (STRATEGIES[strategy_id]["state_dir"] / "trades_ledger.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def send_dingtalk(strategy_id: str, title: str, markdown_body: str, dry_run: bool = False) -> dict[str, Any]:
    full_body = markdown_body.rstrip() + STRATEGIES[strategy_id]["footer"]
    cmd = ["python3", str(DINGTALK_SEND), "--msgtype", "markdown", "--title", title, "--content", full_body]
    if dry_run:
        cmd.append("--dry-run")
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(f"DingTalk send failed: {res.stderr or res.stdout}")
    return json.loads(res.stdout)


def split_concepts_live(raw: str) -> list[str]:
    out = []
    for part in str(raw or "").replace(",", "、").replace("+", "、").split("、"):
        p = part.strip()
        if p and p != "无":
            out.append(p)
    return out


def load_kpl_concept_cache() -> dict[str, set[str]]:
    """Build stock -> multi-concept set from local KPL history (causal baseline for live scan)."""
    p = REPO_ROOT / "data/local/daban-research-2024-2026/kpl_daily.json"
    out: dict[str, set[str]] = defaultdict(set)
    if not p.exists():
        return out
    try:
        kpl = json.loads(p.read_text(encoding="utf-8"))
        # Use most recent 180 trading days to stay fresh and fast
        for d in sorted(kpl.keys())[-180:]:
            day_obj = kpl[d]
            for k in ("zt", "zb"):
                for r in day_obj.get(k, []):
                    if len(r) >= 7 and r[0]:
                        for c in split_concepts_live(r[6]):
                            out[str(r[0]).zfill(6)].add(c)
    except Exception:
        pass
    return out


def compute_rt_theme_cnt(union_rows: list[dict[str, Any]], idx_u: int) -> int:
    """Strictly causal multi-concept resonance count (matches src/stock_rsi/daban.py)."""
    cur = union_rows[idx_u]
    concepts = cur.get("concepts") or set()
    if not concepts:
        return 0
    best = 0
    for c in concepts:
        cnt = sum(1 for p in union_rows[:idx_u] if p["seal_mins"] < cur["seal_mins"] and c in (p.get("concepts") or set()))
        if cnt > best:
            best = cnt
    return best


def hhmmss_to_seal_mins(s: str) -> float:
    s = str(s or "").strip().zfill(6)
    if len(s) != 6 or not s.isdigit():
        return 999.0
    hh, mm, ss = int(s[:2]), int(s[2:4]), int(s[4:6])
    return (hh - 9) * 60 + (mm - 30) + ss / 60.0


def compute_active_engines(strategy_id: str, ctx: dict[str, Any]) -> list[str]:
    t_ok = ctx["trend_ok"]
    vol = ctx["prev_has_vol"]
    mood = ctx["prev_mood"]
    dt = ctx["prev_dt_cnt"]
    promo = ctx["promo_rate"]
    prem = ctx["zt_premium"]
    active = []
    if strategy_id in ("b13_v3", "f6a_triengine", "f6b_turbo50", "f7_allweather_ice", "f8a_bias12_holdg2d", "f8b_w75_holds2d", "f8c_w75_holdg2d", "f10a_gapcap5_holdg2d", "f10b_opentp8_gap6_holdg2d"):
        if t_ok and vol and mood >= 55 and dt <= 10 and prem >= 0.01:
            active.append("S1_弱转强")
        if t_ok and vol and promo >= 28.0 and dt <= 8:
            active.append("S2_高晋级低位首板")
        if strategy_id in ("f6a_triengine", "f7_allweather_ice", "f8a_bias12_holdg2d", "f8b_w75_holds2d", "f8c_w75_holdg2d", "f10a_gapcap5_holdg2d", "f10b_opentp8_gap6_holdg2d") and t_ok and vol and mood >= 60 and dt <= 8 and prem >= 0.02:
            active.append("S3_午盘高溢价主线")
        if strategy_id in ("f7_allweather_ice", "f8a_bias12_holdg2d", "f8b_w75_holds2d", "f8c_w75_holdg2d", "f10a_gapcap5_holdg2d", "f10b_opentp8_gap6_holdg2d") and mood <= 30:
            active.append("S4_熊市情绪冰点首板")
        if strategy_id in ("f8a_bias12_holdg2d", "f8b_w75_holds2d", "f8c_w75_holdg2d", "f10a_gapcap5_holdg2d", "f10b_opentp8_gap6_holdg2d"):
            sh5 = float(ctx.get("sh_ret5", 0.0) or 0.0)
            cyb5 = float(ctx.get("cyb_ret5", 0.0) or 0.0)
            if (cyb5 <= -0.06 or sh5 <= -0.035) and mood <= 45:
                active.append("S5_熊市急跌低情绪反攻")
    elif strategy_id == "f1b_20cm":
        if t_ok and vol and dt <= 10 and (promo >= 25.0 or prem >= 0.015):
            active.append("F1b_20cm高弹性主线")
    return active


def phase_pre_open(strategy_id: str, session: requests.Session, state: dict[str, Any], today: str, dry_run: bool) -> dict[str, Any]:
    spec = STRATEGIES[strategy_id]
    q_idx = fetch_qt_quotes(session, ["sh000001", "sz399006"])
    live_date_raw = q_idx.get("sh000001", {}).get("ts_str", "")[:8]
    if not dry_run and live_date_raw and live_date_raw != today.replace("-", ""):
        return {"status": "NON_TRADING_DAY", "today": today, "live_quote_date": live_date_raw}

    sh_hist = [r for r in fetch_index_daily_sina("sh000001") if r["date"] < today]
    sz_hist = [r for r in fetch_index_daily_sina("sz399001") if r["date"] < today]
    cyb_hist = [r for r in fetch_index_daily_sina("sz399006") if r["date"] < today]
    prev_day, prev_day2 = sh_hist[-1]["date"], sh_hist[-2]["date"]

    sh_above_ma10 = sh_hist[-1]["close"] >= sum(r["close"] for r in sh_hist[-10:]) / min(len(sh_hist), 10)
    cyb_above_ma10 = cyb_hist[-1]["close"] >= sum(r["close"] for r in cyb_hist[-10:]) / min(len(cyb_hist), 10)
    sh_ret5 = (sh_hist[-1]["close"] / sh_hist[-6]["close"] - 1.0) if len(sh_hist) >= 6 else 0.0
    cyb_ret5 = (cyb_hist[-1]["close"] / cyb_hist[-6]["close"] - 1.0) if len(cyb_hist) >= 6 else 0.0
    sz_vol_map = {r["date"]: r["volume"] for r in sz_hist}
    comb_vols = [r["volume"] + sz_vol_map.get(r["date"], 0.0) for r in sh_hist[-10:]]
    vol_ratio = comb_vols[-1] / (sum(comb_vols) / len(comb_vols)) if comb_vols else 1.0
    prev_has_vol = vol_ratio >= 1.0

    prev_zt = fetch_kpl_his_pool(session, prev_day, 1)
    prev_zb = fetch_kpl_his_pool(session, prev_day, 2)
    prev_dt = fetch_kpl_his_pool(session, prev_day, 3)
    prev_mood = fetch_kpl_his_mood(session, prev_day)
    prev2_zt = fetch_kpl_his_pool(session, prev_day2, 1)

    prev_zt_codes = {str(r[0]) for r in prev_zt}
    prev2_zt_codes = {str(r[0]) for r in prev2_zt}
    prev_zb_codes = {str(r[0]) for r in prev_zb}
    promo_rate = round(len(prev_zt_codes & prev2_zt_codes) / len(prev2_zt_codes) * 100.0, 1) if prev2_zt_codes else 0.0

    zt_prem = 0.0
    try:
        _clear_proxies()
        df_prev = ak.stock_zt_pool_previous_em(date=prev_day.replace("-", ""))
        if df_prev is not None and len(df_prev) > 0 and "涨跌幅" in df_prev.columns:
            zt_prem = float(df_prev["涨跌幅"].mean()) / 100.0
    except Exception:
        zt_prem = 0.015 if prev_mood >= 55 else 0.0

    prev_theme_zt: dict[str, int] = defaultdict(int)
    prev_stock_concepts: dict[str, list[str]] = {}
    for r in prev_zt + prev_zb:
        c_code = str(r[0]).zfill(6)
        cs = split_concepts_live(r[11] if len(r) > 11 else "")
        sec = str(r[16] or "").strip() if len(r) > 16 else ""
        if sec and sec != "无" and sec not in cs:
            cs.append(sec)
        if cs:
            prev_stock_concepts[c_code] = cs
    for r in prev_zt:
        for th in split_concepts_live(r[11] if len(r) > 11 else ""):
            prev_theme_zt[th] += 1
        sec = str(r[16] or "").strip() if len(r) > 16 else ""
        if sec and sec != "无":
            prev_theme_zt[sec] += 1

    # BrokenOpenCut & optional OpenTP8 on T+1 holdings
    open_cuts = []
    open_tp_pct = spec.get("open_tp_pct")
    if state["holdings"]:
        q_held = fetch_qt_quotes(session, [code_to_tx(h["code"]) for h in state["holdings"]])
        still = []
        for h in state["holdings"]:
            if h["buy_day"] < today and h.get("hold_days", 0) == 0:
                q = q_held.get(code_to_tx(h["code"]))
                if q and q["open"] > 0 and q["prev_close"] > 0:
                    ratio = Decimal(str(h["board_pct"])) / Decimal("100")
                    lu = calc_limit_up(q["prev_close"], ratio)
                    ld = calc_limit_down(q["prev_close"], ratio)
                    is_broken_cut = (not h.get("eod_sealed", True)) and q["open"] <= q["prev_close"] and Decimal(str(q["open"])) > ld + Decimal("0.01")
                    is_open_tp = (open_tp_pct is not None) and Decimal(str(q["open"])) < lu - Decimal("0.01") and q["open"] >= q["prev_close"] * (1.0 + open_tp_pct)
                    if is_broken_cut or is_open_tp:
                        if is_broken_cut and spec.get("harsh_sell") and q["open"] <= q["prev_close"] * 0.93:
                            still.append(h)
                            continue
                        sell_px = max(float(ld), q["open"] * (0.99 if spec.get("harsh_sell") else 1.0))
                        proceeds = h["shares"] * sell_px * (1.0 - FEE_ONE_WAY)
                        ret_pct = round(((sell_px * (1 - FEE_ONE_WAY)) / (h["buy_px"] * (1 + FEE_ONE_WAY)) - 1) * 100, 2)
                        phase_tag = "pre_open_OpenTP8" if is_open_tp else "pre_open_BrokenOpenCut"
                        if not dry_run:
                            state["cash"] = round(state["cash"] + proceeds, 2)
                            state["closed_trades"] += 1
                            if ret_pct > 0:
                                state["winning_trades"] += 1
                            append_trade(strategy_id, {"phase": phase_tag, "date": today, **h, "sell_px": sell_px, "ret_pct": ret_pct})
                        open_cuts.append(f"{h['name']}({h['code']}) [{phase_tag}] @ {sell_px:.2f} ({ret_pct:+.2f}%)")
                        continue
            still.append(h)
        if not dry_run:
            state["holdings"] = still

    ctx_today = {
        "date": today, "prev_day": prev_day,
        "sh_above_ma10": sh_above_ma10, "cyb_above_ma10": cyb_above_ma10,
        "sh_ret5": round(sh_ret5, 4), "cyb_ret5": round(cyb_ret5, 4),
        "trend_ok": sh_above_ma10 or cyb_above_ma10,
        "prev_vol_ratio": round(vol_ratio, 2), "prev_has_vol": prev_has_vol,
        "prev_mood": prev_mood, "prev_zt_cnt": len(prev_zt), "prev_zb_cnt": len(prev_zb),
        "prev_dt_cnt": len(prev_dt), "promo_rate": promo_rate, "zt_premium": round(zt_prem, 4),
        "prev_zt_codes": sorted(prev_zt_codes), "prev_zb_codes": sorted(prev_zb_codes),
        "prev_theme_zt": dict(prev_theme_zt),
        "prev_stock_concepts": prev_stock_concepts,
    }
    active_engines = compute_active_engines(strategy_id, ctx_today)
    ctx_today["active_engines"] = active_engines
    if not dry_run:
        state["daily_context"] = ctx_today
        state.setdefault("completed_phases", {}).setdefault(today, [])
        if "pre_open" not in state["completed_phases"][today]:
            state["completed_phases"][today].append("pre_open")
        save_account(strategy_id, state)

    eng_str = " ｜ ".join(f"**{e} 开启**" for e in active_engines) if active_engines else "**全部关闭（今日空仓防守）**"
    action_tag = "【卖出】" if open_cuts else "【未操作】"
    md = (
        f"### {action_tag}好｜calm，{spec['label']}·盘前风控 ({today} 09:26)\n"
        f"- **昨日市场 ({prev_day})**：情绪 `{prev_mood}` ｜ 放量比 `{vol_ratio:.2f}` ｜ 涨停 `{len(prev_zt)}` / 炸板 `{len(prev_zb)}` / 跌停 `{len(prev_dt)}`\n"
        f"- **短线生态**：连板晋级率 `{promo_rate:.1f}%` ｜ 昨涨停溢价 `{zt_prem*100:+.2f}%` ｜ 10日线(沪/创) `{'多' if sh_above_ma10 else '空'}/{'多' if cyb_above_ma10 else '空'}`\n"
        f"- **今日总开关**：{eng_str}\n"
        f"- **09:25 弱开止损 (BrokenOpenCut)**：{', '.join(open_cuts) if open_cuts else '无触发'}\n"
        f"- **当前账户**：可用现金 `¥{state['cash']:,.2f}` ｜ 持仓 `{len(state['holdings'])}/{spec['max_positions']}` 只"
    )
    dt_res = send_dingtalk(strategy_id, f"{action_tag}好｜{spec['label']}盘前风控 {today}", md, dry_run=dry_run)
    return {"status": "OK", "strategy": strategy_id, "phase": "pre_open", "active_engines": active_engines, "open_cuts": open_cuts, "dingtalk": dt_res}


def phase_intraday_scan(strategy_id: str, session: requests.Session, state: dict[str, Any], today: str, dry_run: bool) -> dict[str, Any]:
    spec = STRATEGIES[strategy_id]
    now = datetime.datetime.now(TZ8)
    end_h, end_m = spec["scan_end_hhmm"]
    in_morning = (now.hour == 9 and now.minute >= 33) or (now.hour == 10) or (now.hour == 11 and now.minute <= 32)
    in_afternoon = (end_h >= 13) and ((now.hour == 13) or (now.hour == 14 and now.minute <= end_m))
    if not dry_run and not (in_morning or in_afternoon):
        return {"status": "OUTSIDE_SCAN_WINDOW", "strategy": strategy_id, "now": now.strftime("%H:%M:%S")}

    ctx = state.get("daily_context") or {}
    if ctx.get("date") != today:
        phase_pre_open(strategy_id, session, state, today, dry_run=dry_run)
        ctx = state.get("daily_context") or {}

    active = ctx.get("active_engines") or []
    if not active:
        return {"status": "REGIME_OFF_SKIP", "strategy": strategy_id, "today": today}
    if len(state["holdings"]) >= spec["max_positions"]:
        return {"status": "MAX_POSITIONS_FULL", "strategy": strategy_id, "holdings": len(state["holdings"])}

    _clear_proxies()
    d_compact = today.replace("-", "")
    df_zt = retry_call(lambda: ak.stock_zt_pool_em(date=d_compact), "em_live_zt")
    df_zb = retry_call(lambda: ak.stock_zt_pool_zbgc_em(date=d_compact), "em_live_zb")

    # Build multi-concept map: KPL today (if available) + yesterday KPL + rolling KPL cache + Eastmoney industry
    kpl_concepts = load_kpl_concept_cache()
    for c_code, cs in (ctx.get("prev_stock_concepts") or {}).items():
        kpl_concepts[c_code].update(cs)
    try:
        for pid in (1, 2):
            for kr in fetch_kpl_his_pool(session, today, pid):
                if len(kr) > 11 and str(kr[0]).isdigit():
                    c_code = str(kr[0]).zfill(6)
                    for th in split_concepts_live(kr[11]):
                        kpl_concepts[c_code].add(th)
    except Exception:
        pass

    union_rows, seen_codes = [], set()
    for is_sealed_now, df in ((True, df_zt), (False, df_zb)):
        if df is None or len(df) == 0:
            continue
        for r in df.itertuples(index=False):
            code = str(getattr(r, "代码", "")).zfill(6)
            if not code or code in seen_codes:
                continue
            seen_codes.add(code)
            seal_hhmmss = str(getattr(r, "首次封板时间", "")).zfill(6)
            ind = str(getattr(r, "所属行业", "")).strip()
            cset = set(kpl_concepts.get(code, set()))
            if ind and ind != "无":
                cset.add(ind)
            union_rows.append({
                "code": code, "name": str(getattr(r, "名称", "")),
                "seal_hhmmss": seal_hhmmss, "seal_mins": hhmmss_to_seal_mins(seal_hhmmss),
                "industry": ind, "concepts": cset, "is_sealed_now": is_sealed_now,
            })

    union_rows.sort(key=lambda x: (x["seal_mins"], x["code"]))
    quotes = fetch_qt_quotes(session, [code_to_tx(r["code"]) for r in union_rows])
    prev_zt_set = set(ctx.get("prev_zt_codes") or [])
    prev_zb_set = set(ctx.get("prev_zb_codes") or [])
    prev_theme_zt = ctx.get("prev_theme_zt") or {}
    held_codes = {h["code"] for h in state["holdings"]}

    new_buys = []
    for idx_u, r in enumerate(union_rows):
        if len(state["holdings"]) + len(new_buys) >= spec["max_positions"]:
            break
        code, name = r["code"], r["name"]
        if code in held_codes:
            continue
        ratio = limit_ratio_dec(code, name)
        if ratio is None:
            continue
        board_pct = int(ratio * 100)
        if strategy_id == "f1b_20cm" and board_pct != 20:
            continue
        min_seal_mins = spec.get("min_seal_secs", MIN_SEAL_SECS) / 60.0
        if r["seal_mins"] < min_seal_mins or r["seal_mins"] > spec["scan_end_mins"]:
            continue
        # Live Anti-Dead-Seal Guard: skip stocks already locked at limit-up for > 5 min before scan!
        now_seal_mins = (now.hour - 9) * 60 + (now.minute - 30) + now.second / 60.0
        if not dry_run and r["is_sealed_now"] and (now_seal_mins - r["seal_mins"]) > MAX_SEALED_STALE_MINS:
            continue
        q = quotes.get(code_to_tx(code))
        if not q or q["prev_close"] <= 0 or q["open"] <= 0:
            continue
        lim_up = calc_limit_up(q["prev_close"], ratio)
        if Decimal(str(q["open"])) >= lim_up - Decimal("0.01"):
            continue
        open_gap = q["open"] / q["prev_close"] - 1.0
        rt_ind_cnt = compute_rt_theme_cnt(union_rows, idx_u)
        prev_th_max = max((prev_theme_zt.get(c, 0) for c in (r.get("concepts") or set())), default=0)

        matched_engine, wt = None, 0.0
        if strategy_id == "f1b_20cm":
            if "F1b_20cm高弹性主线" in active and rt_ind_cnt >= 2:
                p20 = fetch_stock_prev_20d_ret(code, today)
                if p20 <= 0.30:
                    matched_engine, wt = f"F1b_20cm(40%,20d={p20*100:+.1f}%)", 0.40
        else:
            if strategy_id in ("f8b_w75_holds2d", "f8c_w75_holdg2d", "f10a_gapcap5_holdg2d", "f10b_opentp8_gap6_holdg2d"):
                w_s1, w_s2, w_s3, w_bear = 0.75, 0.75, 0.60, 0.75
            elif strategy_id == "f8a_bias12_holdg2d":
                w_s1, w_s2, w_s3, w_bear = 0.65, 0.65, 0.55, 0.65
            elif strategy_id == "f7_allweather_ice":
                w_s1, w_s2, w_s3, w_bear = 0.50, 0.50, 0.45, 0.50
            else:
                w_s1 = 0.50 if strategy_id == "f6b_turbo50" else (0.45 if strategy_id == "f6a_triengine" else 0.40)
                w_s2 = 0.45 if strategy_id == "f6b_turbo50" else (0.35 if strategy_id == "f6a_triengine" else 0.30)
                w_s3, w_bear = 0.30, 0.50

            bias20_max = spec.get("bias20_max")
            max_open_gap = spec.get("max_open_gap")
            gap_ok = True if max_open_gap is None else (open_gap <= max_open_gap)
            p20_cache = None

            def _get_p20_bias():
                nonlocal p20_cache
                if p20_cache is None:
                    p20_cache = fetch_stock_prev_20d_stats(code, today)
                return p20_cache

            if bias20_max is not None and _get_p20_bias()[1] > bias20_max:
                continue

            if ("S1_弱转强" in active and code in prev_zb_set and open_gap >= 0.0
                    and r["seal_mins"] <= 90.0 and (prev_th_max >= 2 or rt_ind_cnt >= 1)):
                matched_engine, wt = f"S1_弱转强({int(w_s1*100)}%)", w_s1
            elif (gap_ok and "S2_高晋级低位首板" in active and code not in prev_zt_set and rt_ind_cnt >= 3 and r["seal_mins"] <= 120.0):
                p20 = _get_p20_bias()[0]
                if p20 <= 0.15:
                    matched_engine, wt = f"S2_高晋级低位首板({int(w_s2*100)}%,20d={p20*100:+.1f}%)", w_s2
            elif (gap_ok and "S3_午盘高溢价主线" in active and code not in prev_zt_set and rt_ind_cnt >= 3 and 60.0 < r["seal_mins"] <= 270.0):
                p20 = _get_p20_bias()[0]
                if p20 <= 0.20:
                    matched_engine, wt = f"S3_午盘高溢价主线({int(w_s3*100)}%,20d={p20*100:+.1f}%)", w_s3
            elif (gap_ok and ("S4_熊市情绪冰点首板" in active or "S5_熊市急跌低情绪反攻" in active)
                    and code not in prev_zt_set and rt_ind_cnt >= 2 and r["seal_mins"] <= 60.0):
                p20 = _get_p20_bias()[0]
                if p20 <= 0.15:
                    lbl = "S4_熊市情绪冰点首板" if "S4_熊市情绪冰点首板" in active else "S5_熊市急跌低情绪反攻"
                    matched_engine, wt = f"{lbl}({int(w_bear*100)}%,20d={p20*100:+.1f}%)", w_bear

        if not matched_engine:
            continue
        fill_px = float(lim_up)
        est_eq = state["cash"] + sum(h["shares"] * quotes.get(code_to_tx(h["code"]), {}).get("open", h["buy_px"]) for h in state["holdings"])
        lots = int(min(est_eq * wt, state["cash"]) / (fill_px * (1.0 + FEE_ONE_WAY) * 100.0))
        if lots <= 0:
            continue
        shares = lots * 100
        cost = round(shares * fill_px * (1.0 + FEE_ONE_WAY), 2)
        if cost > state["cash"]:
            continue

        rec = {
            "code": code, "name": name, "board_pct": board_pct, "buy_day": today, "buy_px": fill_px,
            "shares": shares, "engine": matched_engine, "seal_hhmmss": r["seal_hhmmss"],
            "industry": r["industry"], "open_gap_pct": round(open_gap * 100, 2), "eod_sealed": True, "hold_days": 0,
        }
        new_buys.append(rec)
        held_codes.add(code)
        if not dry_run:
            state["cash"] = round(state["cash"] - cost, 2)
            state["holdings"].append(rec)
            append_trade(strategy_id, {"phase": "intraday_buy", "date": today, **rec})

    if not dry_run and new_buys:
        save_account(strategy_id, state)

    if new_buys or dry_run:
        action_tag = "【买入】" if new_buys else "【未操作】"
        lines = [f"- **{b['name']}({b['code']})**｜{b['engine']}｜封板 `{b['seal_hhmmss']}`｜开盘 `{b['open_gap_pct']:+.1f}%`｜买价 `¥{b['buy_px']}` × `{b['shares']}股`｜行业 `{b['industry']}`" for b in new_buys]
        md = (
            f"### {action_tag}好｜calm，{spec['label']}·盘中扫板 ({today} {now.strftime('%H:%M')})\n"
            f"- 实时触板池：涨停 `{len(df_zt) if df_zt is not None else 0}` / 炸板 `{len(df_zb) if df_zb is not None else 0}`\n"
            f"- **本轮模拟买入 ({len(new_buys)} 笔)**：\n" + ("\n".join(lines) if lines else "- 本轮无符合规则、>=09:35 与防死封(<=5分钟)红线的新标的") +
            f"\n- **当前账户**：可用现金 `¥{state['cash']:,.2f}` ｜ 持仓 `{len(state['holdings'])}/{spec['max_positions']}` 只"
        )
        dt_res = send_dingtalk(strategy_id, f"{action_tag}好｜{spec['label']}盘中扫板 {today}", md, dry_run=dry_run)
    else:
        dt_res = {"skipped": "no_new_buys"}

    return {"status": "OK", "strategy": strategy_id, "phase": "intraday_scan", "new_buys": new_buys, "dingtalk": dt_res}


def phase_close_settle(strategy_id: str, session: requests.Session, state: dict[str, Any], today: str, dry_run: bool) -> dict[str, Any]:
    spec = STRATEGIES[strategy_id]
    q_idx = fetch_qt_quotes(session, ["sh000001", "sz399006"])
    live_date_raw = q_idx.get("sh000001", {}).get("ts_str", "")[:8]
    if not dry_run and live_date_raw and live_date_raw != today.replace("-", ""):
        return {"status": "NON_TRADING_DAY", "strategy": strategy_id, "today": today, "live_quote_date": live_date_raw}

    sold_today, held_summary = [], []
    if state["holdings"]:
        q_held = fetch_qt_quotes(session, [code_to_tx(h["code"]) for h in state["holdings"]])
        still = []
        for h in state["holdings"]:
            q = q_held.get(code_to_tx(h["code"]))
            if not q or q["price"] <= 0:
                still.append(h); continue
            ratio = Decimal(str(h["board_pct"])) / Decimal("100")
            lim_up, lim_dn = calc_limit_up(q["prev_close"], ratio), calc_limit_down(q["prev_close"], ratio)
            close_dec = Decimal(str(q["price"]))
            if h["buy_day"] == today:
                h["eod_sealed"] = bool(close_dec >= lim_up - Decimal("0.01"))
                still.append(h); continue
            h["hold_days"] = h.get("hold_days", 0) + 1
            is_zt_today = close_dec >= lim_up - Decimal("0.01")
            if spec.get("harsh_sell"):
                is_ld_blocked = (close_dec <= lim_dn + Decimal("0.03")) or (q["price"] <= float(lim_dn) * 1.003)
            else:
                is_ld_blocked = close_dec <= lim_dn + Decimal("0.01")
            if is_zt_today:
                h["eod_sealed"] = True
                still.append(h); continue
            exit_mode = spec.get("exit_mode", "BrokenOpenCut")
            if exit_mode == "HoldGreen2D" and h["hold_days"] == 1 and q["price"] >= q["prev_close"] * 1.01 and q["price"] > q["open"]:
                h["eod_sealed"] = True
                still.append(h); continue
            if exit_mode == "HoldStrongGreen2D" and h["hold_days"] == 1 and q["price"] >= q["prev_close"] * 1.03 and q["price"] > q["open"]:
                h["eod_sealed"] = True
                still.append(h); continue
            if is_ld_blocked:
                still.append(h); continue
            proceeds = h["shares"] * q["price"] * (1.0 - FEE_ONE_WAY)
            ret_pct = round(((q["price"] * (1 - FEE_ONE_WAY)) / (h["buy_px"] * (1 + FEE_ONE_WAY)) - 1) * 100, 2)
            if not dry_run:
                state["cash"] = round(state["cash"] + proceeds, 2)
                state["closed_trades"] += 1
                if ret_pct > 0:
                    state["winning_trades"] += 1
                append_trade(strategy_id, {"phase": "close_BreakClose", "date": today, **h, "sell_px": q["price"], "ret_pct": ret_pct})
            sold_today.append(f"{h['name']}({h['code']}) @ ¥{q['price']} ({ret_pct:+.2f}%)")
        if not dry_run:
            state["holdings"] = still

    q_final = fetch_qt_quotes(session, [code_to_tx(h["code"]) for h in state["holdings"]]) if state["holdings"] else {}
    mkt_val = 0.0
    for h in state["holdings"]:
        px = q_final.get(code_to_tx(h["code"]), {}).get("price") or h["buy_px"]
        mkt_val += h["shares"] * px
        pnl_pct = (px / h["buy_px"] - 1.0) * 100.0
        tag = "封板" if h.get("eod_sealed", True) else "炸板(明早防弱开止损)"
        held_summary.append(f"{h['name']}({h['code']}) {h['shares']}股 现价¥{px} ({pnl_pct:+.1f}%, {tag})")

    equity = round(state["cash"] + mkt_val, 2)
    total_ret = round((equity / state["initial_capital"] - 1.0) * 100.0, 2)
    if not dry_run:
        state["peak_equity"] = max(state["peak_equity"], equity)
        dd = round((equity / state["peak_equity"] - 1.0) * 100.0, 2)
        state["max_drawdown_pct"] = min(state["max_drawdown_pct"], dd)
        state.setdefault("completed_phases", {}).setdefault(today, [])
        if "close_settle" not in state["completed_phases"][today]:
            state["completed_phases"][today].append("close_settle")
        save_account(strategy_id, state)
        (spec["state_dir"] / "daily_logs" / f"{today}.json").write_text(json.dumps({
            "date": today, "equity": equity, "total_ret_pct": total_ret,
            "cash": state["cash"], "sold_today": sold_today, "holdings": state["holdings"],
        }, ensure_ascii=False, indent=2), encoding="utf-8")

    win_rate = round(state["winning_trades"] / state["closed_trades"] * 100.0, 1) if state["closed_trades"] else 0.0
    action_tag = "【卖出】" if sold_today else "【未操作】"
    md = (
        f"### {action_tag}好｜calm，{spec['label']}·收盘战报 ({today} 15:05)\n"
        f"- **账户总资产**：`¥{equity:,.2f}`（累计收益 **`{total_ret:+.2f}%`** ｜ 最大回撤 `{state['max_drawdown_pct']:+.2f}%`）\n"
        f"- **可用现金**：`¥{state['cash']:,.2f}` ｜ 已平仓 `{state['closed_trades']}` 笔（胜率 `{win_rate:.1f}%`）\n"
        f"- **今日断板卖出**：{', '.join(sold_today) if sold_today else '无'}\n"
        f"- **当前持仓 ({len(state['holdings'])}/{spec['max_positions']})**：\n" +
        ("\n".join(f"  - {s}" for s in held_summary) if held_summary else "  - 空仓")
    )
    dt_res = send_dingtalk(strategy_id, f"{action_tag}好｜{spec['label']}收盘战报 {today}", md, dry_run=dry_run)
    return {"status": "OK", "strategy": strategy_id, "phase": "close_settle", "equity": equity, "total_ret_pct": total_ret, "dingtalk": dt_res}


def phase_pre_close_sell(strategy_id: str, session: requests.Session, state: dict, today: str, dry_run: bool = False) -> dict:
    """14:52 尾盘实盘卖出执行与即时钉钉提醒（距15:00收盘留出5~8分钟下单窗口）。"""
    spec = STRATEGIES[strategy_id]
    if not dry_run and "pre_close_sell" in state.get("completed_phases", {}).get(today, []):
        return {"status": "ALREADY_DONE", "strategy": strategy_id, "phase": "pre_close_sell", "date": today}
    q_idx = fetch_qt_quotes(session, ["sh000001", "sz399006"])
    live_date_raw = q_idx.get("sh000001", {}).get("ts_str", "")[:8]
    if not dry_run and live_date_raw and live_date_raw != today.replace("-", ""):
        return {"status": "NON_TRADING_DAY", "strategy": strategy_id, "phase": "pre_close_sell", "date": today, "live_quote_date": live_date_raw}

    eligible = [h for h in state["holdings"] if h["buy_day"] < today]
    if not eligible:
        if not dry_run:
            state.setdefault("completed_phases", {}).setdefault(today, [])
            if "pre_close_sell" not in state["completed_phases"][today]:
                state["completed_phases"][today].append("pre_close_sell")
            save_account(strategy_id, state)
        return {"status": "NO_ELIGIBLE_HOLDINGS", "strategy": strategy_id, "phase": "pre_close_sell", "date": today}

    q_held = fetch_qt_quotes(session, [code_to_tx(h["code"]) for h in state["holdings"]])
    still: list[dict] = []
    sold_now: list[str] = []
    keep_notes: list[str] = []

    for h in state["holdings"]:
        if h["buy_day"] >= today:
            still.append(h)
            continue
        q = q_held.get(code_to_tx(h["code"]))
        if not q or q["price"] <= 0:
            still.append(h)
            continue
        ratio = Decimal(str(h["board_pct"])) / Decimal("100")
        lim_up, lim_dn = calc_limit_up(q["prev_close"], ratio), calc_limit_down(q["prev_close"], ratio)
        cur_dec = Decimal(str(q["price"]))
        next_hold_days = h.get("hold_days", 0) + 1
        is_zt_today = cur_dec >= lim_up - Decimal("0.01")
        if spec.get("harsh_sell"):
            is_ld_blocked = (cur_dec <= lim_dn + Decimal("0.03")) or (q["price"] <= float(lim_dn) * 1.003)
        else:
            is_ld_blocked = cur_dec <= lim_dn + Decimal("0.01")

        if is_zt_today:
            keep_notes.append(f"{h['name']}({h['code']}) 封板中 ¥{q['price']} → 继续持有")
            still.append(h)
            continue
        exit_mode = spec.get("exit_mode", "BrokenOpenCut")
        if exit_mode == "HoldGreen2D" and next_hold_days == 1 and q["price"] >= q["prev_close"] * 1.01 and q["price"] > q["open"]:
            keep_notes.append(f"{h['name']}({h['code']}) 走强收红 ¥{q['price']} → 留仓多拿1天")
            still.append(h)
            continue
        if exit_mode == "HoldStrongGreen2D" and next_hold_days == 1 and q["price"] >= q["prev_close"] * 1.03 and q["price"] > q["open"]:
            keep_notes.append(f"{h['name']}({h['code']}) 强势收红 ¥{q['price']} → 留仓多拿1天")
            still.append(h)
            continue
        if is_ld_blocked:
            keep_notes.append(f"{h['name']}({h['code']}) 跌停附近卖不出 ¥{q['price']} → 顺延")
            still.append(h)
            continue

        proceeds = h["shares"] * q["price"] * (1.0 - FEE_ONE_WAY)
        ret_pct = round(((q["price"] * (1 - FEE_ONE_WAY)) / (h["buy_px"] * (1 + FEE_ONE_WAY)) - 1) * 100, 2)
        if not dry_run:
            state["cash"] = round(state["cash"] + proceeds, 2)
            state["closed_trades"] += 1
            if ret_pct > 0:
                state["winning_trades"] += 1
            append_trade(strategy_id, {"phase": "pre_close_BreakSell", "date": today, **h, "hold_days": next_hold_days, "sell_px": q["price"], "ret_pct": ret_pct})
        sold_now.append(f"**{h['name']}({h['code']})** 卖出 `{h['shares']}` 股 @ `¥{q['price']}`（盈亏 **`{ret_pct:+.2f}%`**）")

    if not dry_run:
        state["holdings"] = still
        state.setdefault("completed_phases", {}).setdefault(today, [])
        if "pre_close_sell" not in state["completed_phases"][today]:
            state["completed_phases"][today].append("pre_close_sell")
        save_account(strategy_id, state)

    if not sold_now:
        return {"status": "NO_SELL_NEEDED", "strategy": strategy_id, "phase": "pre_close_sell", "date": today, "kept": keep_notes}

    md = (
        f"### 【卖出】好｜calm，{spec['label']}·尾盘即时卖出提醒 ({today} 14:52)\n"
        f"- **立即卖出（距收盘集合竞价还有约 5 分钟）**：\n"
        + "\n".join(f"  - {s}" for s in sold_now)
        + ("\n- **继续保留持仓**：\n" + "\n".join(f"  - {k}" for k in keep_notes) if keep_notes else "")
        + f"\n- **卖出后可用现金**：`¥{state['cash']:,.2f}` ｜ 剩余持仓 `{len(still)}/{spec['max_positions']}` 只"
    )
    dt_res = send_dingtalk(strategy_id, f"【卖出】好｜{spec['label']}尾盘卖出 {today} 14:52", md, dry_run=dry_run)
    return {"status": "OK", "strategy": strategy_id, "phase": "pre_close_sell", "sold": sold_now, "kept": keep_notes, "dingtalk": dt_res}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--strategy", default="b13_v3", choices=list(STRATEGIES.keys()))
    parser.add_argument("--phase", required=True, choices=["pre_open", "intraday_scan", "pre_close_sell", "close_settle"])
    parser.add_argument("--date", default=datetime.datetime.now(TZ8).strftime("%Y-%m-%d"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    session = make_direct_session()
    state = load_account(args.strategy)
    try:
        if args.phase == "pre_open":
            res = phase_pre_open(args.strategy, session, state, args.date, dry_run=args.dry_run)
        elif args.phase == "intraday_scan":
            res = phase_intraday_scan(args.strategy, session, state, args.date, dry_run=args.dry_run)
        elif args.phase == "pre_close_sell":
            res = phase_pre_close_sell(args.strategy, session, state, args.date, dry_run=args.dry_run)
        else:
            res = phase_close_settle(args.strategy, session, state, args.date, dry_run=args.dry_run)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    except Exception as exc:
        err_msg = f"### 你好 calm，{STRATEGIES[args.strategy]['label']}运行异常 ({args.date} {args.phase})\n- 错误：`{exc}`"
        try:
            send_dingtalk(args.strategy, f"你好：{STRATEGIES[args.strategy]['label']}异常 {args.date}", err_msg, dry_run=args.dry_run)
        except Exception:
            pass
        print(json.dumps({"status": "ERROR", "strategy": args.strategy, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
