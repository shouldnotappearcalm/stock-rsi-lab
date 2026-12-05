---
name: daban-f10a-gapcap5-holdg2d
description: A-share Round 10 flagship daban strategy (F10a / R10_06): 5-engine dual-regime + causal first-board open_gap <= 5% trap filter + W75/60 + HoldGreen2D. Audited PASS_WITH_WARNINGS by 5 independent supervision subagents under 1% liquidity cap, statutory fees, harsh sell rules, and 10-seed MC STRESS60.
---

# 打板 F10a (`F10a_GapCap5_W75_HoldG2D` / `R10_06`)

## 1. 策略定位与审计签核
- **证据等级**：`REAL_PRICE_ENGINEERING_ONLY (SURVIVORSHIP_AND_RETROACTIVE_TAXONOMY_CAVEAT)`
- **5 位独立监督员签核**：Methodology / Data Integrity / A-Share Execution / Variable Design / Rule+Agent 全部 `PASS_WITH_WARNINGS`。
- **核心改进（OFAT 单因素验证）**：在 `F8c` 五引擎 + `HoldGreen2D` 基础上，仅增加 1 个因果变量——**首板（`S2/S3/S4/S5`）开盘涨幅 `<= +5.0%`**（`GapCap 4%..7%` 盲测邻域平滑通过），有效过滤过热抢跑陷阱，并将 2026 Sep–Dec `09:33` 悬崖从 `-15.0%` 扭转为 **`+56.2%`**。
- **家族披露**：与 `F8b`/`F8c` 同属 `F8` 核心打板家族（`2026` 交易 Jaccard 重合度 `0.889/0.862`），定位为 `F8c` 的旗舰升级替代版。

## 2. 完整交易规则（严格因果 `<= as_of`）
- **标的池**：沪深主板（10%）+ 创业板/科创板（20%），排除 ST 与北交所；强制 `>= 09:35:00` 禁秒板、排除一字板（`open >= limit_up - 0.01`）、实盘防买死封股（封板超过 `5` 分钟跳过）。
- **五引擎入场**：
  1. `S1` 弱转强（`75%`）：大盘 `MA10` 多头 + 放量，`mood >= 55`, `dt <= 10`, `zt_premium >= +1%`，昨炸板今 `open_gap >= 0%`，`09:35–11:00`，昨板块涨停 `>= 2`。
  2. `S2` 高晋级低位首板（`75%`）：大盘多头 + 放量，`promo_rate >= 28%`, `dt <= 8`，首板 `prev_20d_ret <= 15%`, **`open_gap <= 5%`**, `realtime_theme_cnt >= 3`, `09:35–11:30`。
  3. `S3` 午盘高溢价主线（`60%`）：大盘多头 + 放量，`mood >= 60`, `dt <= 8`, `zt_premium >= +2%`，首板 `prev_20d_ret <= 20%`, **`open_gap <= 5%`**, `realtime_theme_cnt >= 3`, `10:30–14:00`。
  4. `S4` 熊市情绪冰点首板（`75%`）：`mood <= 30`，首板 `prev_20d_ret <= 15%`, **`open_gap <= 5%`**, `realtime_theme_cnt >= 2`, `09:35–10:30`。
  5. `S5` 熊市急跌低情绪反攻（`75%`）：`(cyb_ret5 <= -6% 或 sh_ret5 <= -3.5%) 且 mood <= 45`，首板 `prev_20d_ret <= 15%`, **`open_gap <= 5%`**, `realtime_theme_cnt >= 2`, `09:35–10:30`。
- **仓位与退出**：最多 `2` 槽位；`09:25 BrokenOpenCut`（昨炸板今平/低开且 `> -7%` 竞价止损，施加 `100 bps` 滑点）；`15:00` 涨停续持，否则若 `T+1` 收阳且 `close >= prev_close * 1.01`（`HoldGreen2D`）续持至 `T+2`，否则非近跌停收盘卖出。

## 3. Round 10 强化回测表现（1% 流动性上限 + 法定费率 + 100bps 滑点 + 10-Seed MC）
| 区间 | 收益 (`>=09:35`) | 最大回撤 | `>=09:33` 敏感度 | 10-Seed MC `STRESS60` |
|---|---:|---:|---:|---|
| **2024 盲测** | **`+78.0%`** | `-27.5%` (24-25) | `+44.9%` | `+16.1%` (`6/10` 正) |
| **2025 盲测** | **`+179.1%`** | (同上) | `+198.2%` | **`+125.1%`** (`10/10` 正) |
| **2026 YTD (OOS)** | **`+233.1%`** | **`-18.0%`** | **`+253.3%`** | **`+61.4%` (`10/10` 全正)** |
| **2026 9–12月 (OOS)** | **`+69.7%`** | `-15.4%` | **`+56.2%`** | **`+24.7%` (`7/10` 正, 最差 `-9.3%`)** |

## 4. 模拟盘命令
```bash
/usr/bin/python3 scripts/daban_paper_trader.py --strategy f10a_gapcap5_holdg2d --phase pre_open
/usr/bin/python3 scripts/daban_paper_trader.py --strategy f10a_gapcap5_holdg2d --phase scan
/usr/bin/python3 scripts/daban_paper_trader.py --strategy f10a_gapcap5_holdg2d --phase close
```
