# Intraday Point-in-Time Daban (Limit-Up) Strategy Research Design (Rev 2)

**Date:** 2026-12-02  
**Evidence Level:** `REAL_PRICE_ENGINEERING_ONLY` (Kaipanla historical intraday event timestamps + Sina raw daily OHLCV; corporate actions guarded via price-limit consistency checks; order-book queue depth tested via mandatory adverse-selection stress tests).  
**Initial Capital:** `1,000,000 RMB` per independent window account.

## 1. Anti-Cheating & Intraday Point-in-Time Contract

### Strictly FORBIDDEN (Zero-Tolerance Leakage)
1. **No Outcome Bias (`PidType=1` only is FORBIDDEN)**: The intraday candidate pool MUST be the union of `PidType=1` (stayed sealed at close) AND `PidType=2` (hit limit-up intraday then broke before close, 炸板池).
2. **No `first_break_at` Asymmetry**: Because `PidType=1` re-sealed stocks (`回封`) do not expose `first_break_at` symmetrically with `PidType=2`, **`first_break_at` is BANNED from all intraday decision-time features, filters, and broken-rate calculations**. Only symmetric `first_seal_at` is used intraday.
3. **No End-of-Day Fields from Day `T`**: Never read day `T`'s `row[16]` (primary sector, `'无'` for `PidType=2`), `PidType=2`'s `row[10]` (break count), `row[12]` (EOD main net inflow), `row[13]` (EOD turnover), `row[14]` (EOD turnover rate), `row[8]` (EOD seal amount), `row[25]` (last seal time), `row[4]` (close pct_chg), or day `T`'s `DiskReview` sentiment / `ZhiShuRanking` sector strength / total market volume.
4. **No API Order Leakage**: Never iterate candidates in Kaipanla API response order (which is often sorted by EOD seal amount). All candidate processing MUST sort deterministically by `(first_seal_at, code)` ascending.

### Strictly ALLOWED at Intraday Evaluation Time `as_of`
1. **All data `<= T-1 15:00+08:00`** (with `2023-12-01..2023-12-29` warmup history):
   - Prior-day (`T-1`) market volume vs MA10 volume, index returns (`sh000001`, `sz399001`, `sz399006`).
   - Prior-day (`T-1`) Kaipanla `DiskReview` sentiment score (`0–100`), prior-day ZT count, broken count, seal rate, and limit-down count.
   - Stock's own `prior_boards` computed strictly from consecutive prior `PidType=1` days up to `T-1` (`0` = 首板, `1` = 1进2, `2` = 2进3, `>=3` = 高位接力), plus `was_broken_prev` from `T-1`'s `PidType=2` (for 弱转强/反包), plus prior 5d/20d price returns from raw OHLCV `<= T-1`.
   - Prior-day (`T-1` and `T-5..T-1`) theme/sector heat computed symmetrically from `row[11]` (concepts split by `、`).
2. **Day `T` Opening Auction (`>= 09:25+08:00`)**:
   - Exact raw `open_T` → `open_gap = open_T / close_{T-1} - 1`.
   - Index opening gaps (`sh000001`, `sz399006`).
3. **Day `T` Real-Time Intraday State (Strictly `< as_of`)**:
   - Symmetric theme/sector tags from `row[11]` across `PidType=1 ∪ PidType=2` (empirical symmetry & PIT check required in Audit #2).
   - Real-time sector limit-up count: count of OTHER union stocks in the same theme with **`first_seal_at < as_of`**.
   - Real-time sector echelon: whether theme already has visible `prior_boards=0` (1板) AND `prior_boards>=1` (2板+) with **`first_seal_at < as_of`**.
   - Real-time market breadth: total union stocks with **`first_seal_at < as_of`**.

## 2. Execution Timing, Pricing & Accounting Rules

- **Two Clean, Non-Contradictory Wake Modes**:
  1. **Event-Driven Daban (`as_of = candidate.first_seal_at`)**: Candidate is evaluated strictly at its own `first_seal_at` (seeing only prior union events with `first_seal_at < candidate.first_seal_at`) if `first_seal_at` falls within the strategy's allowed time window (e.g., `09:30–10:00`, `10:00–10:30`, `10:30–11:30`, `13:00–14:30`).
  2. **Periodic Regime Gate + Conditional Window (`t_k`)**: At periodic wake `t_k` (e.g., `09:30`, `10:00`, `10:30`, `11:00`, `13:30`), lock eligible themes/regime using ONLY events `<= t_k`, then ONLY fill stocks sealing strictly **after** `t_k` inside `(t_k, t_{k+1}]` at their exact `first_seal_at`. Never buy a stock that already sealed before `t_k`.
- **Exact Decimal Price Limits (`ROUND_HALF_UP`)**:
  - Exclude ST stocks and BSE (`4/8/920`). Exclude IPOs with `< 5` prior trading days in OHLCV.
  - `limit_ratio = Decimal('0.20')` for `300/301/688/689`, else `Decimal('0.10')`.
  - `limit_up_T = (prev_close * (1 + limit_ratio)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)`.
  - `limit_down_T = (prev_close * (1 - limit_ratio)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)`.
- **Corporate Action & Data Consistency Guards**:
  - On entry day `T`: assert `abs(high_T - limit_up_T) <= 0.02`; any violation (ex-dividend/split, ST mismatch, no-limit IPO) excludes the candidate and increments `ca_or_limit_excluded`.
  - On holding exit day `T+k`: if `volume == 0` (suspended) or `open <= limit_down + 0.01`, roll exit to next trading day. If `open < limit_down - 0.02` (unmodeled overnight ex-dividend/split), flag trade as `ca_anomaly` and report both raw and CA-excluded metrics.
- **One-Word Limit-Up Rejection**: Reject if `open_T >= limit_up_T - 0.01` OR `first_seal_at < 09:30:05` (unfillable opening one-word / T-board).
- **Daban Fill Price & Lot Sizing**:
  - Fill price = exact `limit_up_T` + `20bps` buy fee/slippage.
  - Allocation = `min(initial_or_current_equity * target_weight, available_cash)` rounded down to 100-share lots: `shares = floor(alloc / (fill_px * (1 + fee) * 100)) * 100`. Enforce `max_positions` and `available_cash >= 0`.
- **Exit Models & Strict Cash-Availability Timestamps**:
  - `NextOpen`: Sell at `T+1 09:25` open (`-20bps` fee). Cash unlocks at `T+1 09:25` and MAY fund `T+1 09:30+` intraday buys.
  - `BreakClose`: On `T+1` (and subsequent days), if `close >= limit_up - 0.01` continue holding; else sell at `15:00` close (`-20bps` fee, unless `close <= limit_down + 0.01`, then roll). Cash unlocks at **`15:00` close** and CANNOT fund same-day intraday buys (available only from `T+2`).
  - End-of-window open positions are marked to market at the final session's close.
- **Mandatory Adverse-Selection Queue Stress Test**: Every strategy promoted past Validation MUST also be evaluated under `PidType=2` 100% filled vs `PidType=1` 60% filled (deterministic hash-based subsample) AND skipping ultra-fast `< 30s` seals (`first_seal_at < 09:30:30`).

## 3. Multi-Year Window Splits & Discipline (Frozen Before Backtesting)

Full range: `2024-01-02` to `2026-12-02` (~705 trading days; warmup from `2023-12-01`):
- **Development (Strategy Discovery)**: `W1_2024H1` (`2024-01-02..06-28`), `W2_2024H2` (`2024-07-01..12-31`), `W3_2025H1` (`2025-01-02..06-30`).
- **Validation (Selection Only)**: `W4_2025H2` (`2025-07-01..12-31`).
- **Sealed Out-of-Sample (One-Shot Evaluation After Freeze)**:
  - `W5_2026H1` (`2026-01-05..06-30`) — 100% untouched.
  - `W6a_2026Q3_early` (`2026-07-01..08-31`) — 100% untouched.
  - `W6b_2026SepDec` (`2026-09-01..12-02`) — previously explored diagnostic period, reported separately.
- **Large Windows**: `Y2024`, `Y2025`, `Y2026` (YTD), `ALL_3Y`.
- **Concentration & Trial Accounting**: Log total strategies tested on `W1..W4`, report per-window return both overall and **excluding top-5 trading days**.

## 4. Dual-Subagent Governance

1. **`methodology-auditor`**: Audits (1) design spec, (2) fetched data & `row[11]` PIT symmetry, (3) engine & future-perturbation tests, (4) Dev/Val selection before unsealing `W5/W6a`, and (5) final `daban-executor` run.
2. **`daban-executor`**: Evaluated on a mechanically pre-selected untouched slice — the **first 20 contiguous trading days of `W5_2026H1` (`2026-01-05` onward)** — with **anonymized `symbol`, `name`, and `date` (`DAY_001..DAY_020`, `STK_xxxx`)** in strictly sanitized `as_of` snapshots to prevent LLM parametric memory leakage. Fail-closed on invalid JSON.
