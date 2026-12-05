---
name: chan-30m-stock-g1
description: Ultimate individual-stock Orthodox 30-minute Chan Theory strategy (G1_U1_B60_40 / chan-30m-stock-g1) co-designed by 3 Chan Technical Experts and audited by 5 independent A-share supervision auditors across 200 stocks (Cohort A #1..100 + 100% unseen Cohort B #101..200). Features two-level market breadth gate (B20>=40% & B60>=40%), T-1 Top-25% RS leaders, 30m 3B with shrinking pullback (vol<=1.0, dif>0), open>ZG validity guard, 1S/2S/3S/ZG exits, strict A-share T+1, and 100bps panic gap-stop stress.
---

# 个股缠论 30 分钟三买旗舰策略 (`G1_U1_B60_40` / `chan-30m-stock-g1`)

## 1. 策略定位与双股票池 5 监督员终审
- **定位**：**高弹性个股正宗缠论波段旗舰**，运行在按**上季度日均成交额盲选的 Top-100 高流动性 A 股核心资产池**上（零未来函数选池，每只日均成交 `>= 20 亿`）。
- **核心架构（3 位缠论技术专家收敛 + 5 位独立大 A 监督员终审签核）**：
  1. **双层市场宽度大势门控（`<= D-1` 严格滞后）**：标的池中前一日收盘 `> MA20` 占比 **`B20 >= 40%`** **且** `> MA60` 占比 **`B60 >= 40%`** 才允许开新仓；熊市阴跌与 3 日反抽假突破中自动 100% 空仓避险。
  2. **比价关系·主线强股过滤（`<= D-1`）**：仅对前 20 日涨幅处于标的池 **Top-25%（`rs_pct >= 0.75`）** 的领涨主线强股出手。
  3. **正宗 30 分钟缠论三买（`3B`）+ 缩量回踩动力学**：[src/stock_rsi/chan.py](file:///Users/calm/dev/git_repo/stock-rsi-lab/src/stock_rsi/chan.py) (`OnlineChanEngine(min_bars_after_reset=60)`) 确认 `3B` 且回踩缩量 `vol_ratio_pb <= 1.0`、离开段 `DIF > 0`；开盘执行价强制满足 **`open > ZG`**（防跳空跌破中枢接盘）。
  4. **严格 A 股 `T+1` 与缠论卖点闭环**：次日及以后触发 `1S / 2S / 3S`、跌破中枢上沿 `ZG`（跳空破位按 `100bps` 恐慌滑点冲击计）、或满 `160` 根 30m K 线（约 20 交易日）退出；最多 `5` 槽位等权（每槽 `20%`），先买后卖，`±10%/±20%` 涨跌停保护，`1%` 单 K 成交量上限，`0.05%` 卖出印花税。
- **证据等级**：`REAL_PRICE_ENGINEERING_ONLY (QFQ_EX_POST_ADJUSTED_1YR_DEPTH_DUAL_COHORT_200_STOCKS)`（需通过前瞻模拟盘做跨年份时间外验证）。

## 2. 200 只双股票池跨标的审计结果（含 `30bps + 100bps` 恐慌跳空止损冲击）
| 股票池与策略 | 2026 H1 | **2026 H2** | 2026 9–12月 | **2026 全年 YTD** | 最大回撤 | 胜率 (`笔数`) | **`30bps+100bps` 严苛全年** | 与 `F10a` 相关性 | 50/50 组合 `F10a` |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Cohort A (`#1..#100`) 等权基准** | `+41.4%` | `-35.7%` | `-25.4%` | `-21.7%` | `-50.6%` | — | `-21.7%` | — | — |
| **Cohort A · `G1_U1_B60_40` 旗舰** ⭐ | **`+80.9%`** | **`-3.5%`** (`MDD -4.1%`) | **`0.0%`** | **`+66.7%`** (`+88.4 pp`) | **`-10.5%`** | **`66.7%`** (`81`) | **`+57.9%`** | **`-0.001`** | **`+144.0%` (`MDD -9.2%`)** |
| **封存未见 Cohort B (`#101..#200`) 基准** | `+31.8%` | `-27.1%` | `-20.1%` | `-18.0%` | `-46.6%` | — | `-18.0%` | — | — |
| **封存未见 Cohort B · `G1_U1_B60_40`** ⭐ | **`+17.8%`** | **`-0.3%`** (`MDD -3.8%`) | **`+1.6%`** | **`+16.4%`** (`+34.4 pp`) | **`-12.3%`** | **`54.1%`** (`74`) | **`+12.1%`** | **`-0.026`** | **`+102.3%` (`MDD -9.2%`)** |
| *(对比)* 封存未见 Cohort B · 旧版 `C5` (已淘汰) | `+24.1%` | `-19.5%` | `-11.5%` | `-0.5%` | `-23.5%` | `43.8%` (`121`) | `-7.0%` | `+0.009` | `+88.1%` (`MDD -12.0%`) |

## 3. 模拟盘运行命令（100 万独立账户，内置非交易日与幂等防重）
```bash
/usr/bin/python3 scripts/chan_stock_paper_trader.py --phase scan
/usr/bin/python3 scripts/chan_stock_paper_trader.py --phase scan --dry-run
```
