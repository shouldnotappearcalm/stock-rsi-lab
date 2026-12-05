---
name: daban-f10b-opentp8-gap6-holdg2d
description: A-share Round 10 daban strategy (F10b / R10_05): 5-engine dual-regime + open_gap <= 6% + T+1 OpenTakeProfit >= +8% non-LU profit lock + W75/60 + HoldGreen2D. Audited PASS_WITH_WARNINGS by 5 independent supervision subagents under hardened execution rules.
---

# 打板 F10b (`F10b_OpenTP8_Gap6_HoldG2D` / `R10_05`)

## 1. 策略定位与审计签核
- **证据等级**：`REAL_PRICE_ENGINEERING_ONLY (SURVIVORSHIP_AND_RETROACTIVE_TAXONOMY_CAVEAT)`
- **5 位独立监督员签核**：Methodology / Data Integrity / A-Share Execution / Variable Design / Rule+Agent 全部 `PASS_WITH_WARNINGS`。
- **核心机制**：在五引擎 + 首板 `open_gap <= 6%` + `HoldGreen2D` 基础上，新增 **`OpenTP8`**：若 `T+1` 非涨停高开 `>= +8.0%`，即在开盘锁盈（施加严苛 `100 bps` 滑点）并于 `09:35` 前释放资金参与当日新主线。
- **风险披露**：与 `F8c` 同属核心打板家族（`2026` 交易 Jaccard `0.924/0.929`）；`09:30` 连续竞价高开兑现实盘滑点可能偶发超过 `100 bps`；必须严格遵守 `>= 09:35:00` 防秒板下限。

## 2. Round 10 强化回测表现（1% 流动性上限 + 法定费率 + 100bps 滑点 + 10-Seed MC）
| 区间 | 收益 (`>=09:35`) | 最大回撤 | `>=09:33` 敏感度 | 10-Seed MC `STRESS60` |
|---|---:|---:|---:|---|
| **2024 盲测** | **`+98.1%`** | `-26.1%` (24-25) | `+59.1%` | `+16.5%` |
| **2025 盲测** | **`+93.8%`** | (同上) | `+133.0%` | `+32.5%` |
| **2026 YTD (OOS)** | **`+235.1%`** | **`-18.0%`** | `+117.7%` | **`+67.5%` (`10/10` 全正)** |
| **2026 9–12月 (OOS)** | **`+64.1%`** | `-15.4%` | `-15.0%` | **`+12.2%` (`8/10` 正)** |

## 3. 模拟盘命令
```bash
/usr/bin/python3 scripts/daban_paper_trader.py --strategy f10b_opentp8_gap6_holdg2d --phase pre_open
/usr/bin/python3 scripts/daban_paper_trader.py --strategy f10b_opentp8_gap6_holdg2d --phase scan
/usr/bin/python3 scripts/daban_paper_trader.py --strategy f10b_opentp8_gap6_holdg2d --phase close
```
