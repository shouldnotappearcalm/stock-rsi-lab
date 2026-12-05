"""
Strictly Causal Online Orthodox Chan Theory (正宗缠论 v2) Engine for A-Share Research.

Zero-Lookahead ("不开天眼") Guarantees:
1. Online K-Bar Inclusion Merging (包含处理): strictly left-to-right `0..t`, using only
   `prev.direction`. Once `merged[k]` is created, `merged[k-1]` is permanently frozen.
2. Causal Fractals (顶/底分型): confirmed ONLY at raw bar `t` when `merged[k]` is first
   appended (`confirm_raw_idx = t >= pivot_raw_idx + 1`, `earliest_exec_raw_idx = t + 1`).
3. Immutable `locked_strokes` + frontier `active_stroke` (笔): opposite-direction stroke
   requires `f.pivot_m_idx - prev_end.pivot_m_idx >= 4` and strict extreme clearance.
4. Causal Zhongshu (中枢 [ZD, ZG]): built strictly from 3 consecutive `locked_strokes`
   with `ZD < ZG`, stamped with `confirm_raw_idx = S_{i+2}.lock_raw_idx`.
5. Complete Orthodox Buy & Sell Loop (完整买卖点闭环):
   - `1B_TREND`: True Double-Zhongshu downtrend divergence (`a + A + b + B + c`, ZS_B.zg < ZS_A.zd).
   - `1B`: Single-Zhongshu consolidation breakdown divergence (盘整背驰一买).
   - `2B`: Higher-low bottom fractal after locked up-stroke.
   - `3B`: Breakout above Zhongshu `ZG` + pullback bottom strictly above `ZG`.
   - `1S`: Top divergence above Zhongshu `ZG`.
   - `2S`: Lower-high top fractal after locked down-stroke (二卖).
   - `3S`: Breakdown below Zhongshu `ZD` + bounce top strictly below `ZD` (三卖).
6. Causal Online Weekly Aggregator (`OnlineWeeklyAggregator`): emits completed weekly bars
   strictly when a new ISO week begins (zero future peeking into incomplete weeks!).
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Any


@dataclass
class MergedBar:
    m_idx: int
    high: float
    low: float
    direction: int  # +1 up, -1 down
    start_raw_idx: int
    end_raw_idx: int
    extreme_raw_idx: int


@dataclass(frozen=True)
class Fractal:
    kind: str  # "TOP" or "BOTTOM"
    pivot_m_idx: int
    pivot_raw_idx: int
    confirm_raw_idx: int
    high: float
    low: float
    pivot_price: float  # high for TOP, low for BOTTOM


@dataclass
class Stroke:
    direction: int  # +1 up (BOTTOM->TOP), -1 down (TOP->BOTTOM)
    start: Fractal
    end: Fractal
    confirm_raw_idx: int
    lock_raw_idx: int | None
    high: float
    low: float


@dataclass
class Zhongshu:
    zd: float
    zg: float
    start_stroke_idx: int
    end_stroke_idx: int
    confirm_raw_idx: int
    closed: bool = False


@dataclass(frozen=True)
class ChanSignal:
    kind: str  # "1B_TREND", "1B", "2B", "3B", "1S", "2S", "3S"
    confirm_raw_idx: int
    earliest_exec_raw_idx: int
    pivot_raw_idx: int
    pivot_price: float
    stop_price: float  # canonical structural invalidation level (fractal low/high or ZG/ZD)
    strong_fractal: bool  # raw bar close[t] > high[t-2] (BUY) or close[t] < low[t-2] (SELL)
    vol_ratio_pullback: float  # pullback stroke avg vol / prior stroke avg vol (causal <= t)
    dif: float
    hist: float
    hist_rising: bool


class OnlineWeeklyAggregator:
    """
    Strictly causal daily -> weekly bar aggregator.
    Emits a finalized weekly bar ONLY when the ISO calendar week advances (so the prior
    week is 100% closed and immutable — zero peeking into the rest of the current week!).
    """

    def __init__(self) -> None:
        self._cur_week: tuple[int, int] | None = None
        self._buf: dict[str, Any] | None = None

    def step(self, bar: dict[str, Any]) -> dict[str, Any] | None:
        if bar.get("is_bad", False) or bar.get("volume", 0) <= 0:
            return None
        dt_str = str(bar.get("date", ""))
        if len(dt_str) < 10:
            return None
        d = datetime.date.fromisoformat(dt_str[:10])
        iso = d.isocalendar()
        wk = (iso[0], iso[1])

        emitted: dict[str, Any] | None = None
        if self._cur_week is not None and wk != self._cur_week and self._buf is not None:
            emitted = dict(self._buf)
            self._buf = None

        if self._buf is None:
            self._cur_week = wk
            self._buf = {
                "date": dt_str,
                "open": float(bar["open"]),
                "close": float(bar["close"]),
                "high": float(bar["high"]),
                "low": float(bar["low"]),
                "volume": float(bar["volume"]),
                "is_ca_jump": bool(bar.get("is_ca_jump", False)),
            }
        else:
            self._buf["date"] = dt_str
            self._buf["close"] = float(bar["close"])
            self._buf["high"] = max(self._buf["high"], float(bar["high"]))
            self._buf["low"] = min(self._buf["low"], float(bar["low"]))
            self._buf["volume"] += float(bar["volume"])
            self._buf["is_ca_jump"] = self._buf["is_ca_jump"] or bool(bar.get("is_ca_jump", False))

        return emitted


class OnlineChanEngine:
    """Bar-by-bar strictly causal Orthodox Chan Theory state machine."""

    def __init__(self, min_bars_after_reset: int = 60) -> None:
        self.min_bars_after_reset = min_bars_after_reset
        self._reset_state()

    def _reset_state(self) -> None:
        self.raw_bars: list[dict[str, Any]] = []
        self.merged: list[MergedBar] = []
        self.confirmed_fractals: list[Fractal] = []
        self.anchor: Fractal | None = None
        self.locked_strokes: list[Stroke] = []
        self.active_stroke: Stroke | None = None
        self.zhongshus: list[Zhongshu] = []

        # Online MACD (12, 26, 9) indexed by raw_idx (None for skipped/bad bars)
        self.ema12: float | None = None
        self.ema26: float | None = None
        self.dea: float | None = None
        self.dif_series: list[float | None] = []
        self.dea_series: list[float | None] = []
        self.hist_series: list[float | None] = []

        self.valid_bars_since_reset: int = 0

    def _stroke_macd_stats(self, stroke: Stroke) -> tuple[float, float, float, float]:
        """Return (neg_area, pos_area, min_dif, max_dif) strictly within [r0, r1]."""
        r0 = max(0, stroke.start.pivot_raw_idx)
        r1 = min(len(self.hist_series) - 1, stroke.end.pivot_raw_idx)
        neg_area = 0.0
        pos_area = 0.0
        difs = []
        for r in range(r0, r1 + 1):
            h = self.hist_series[r]
            d = self.dif_series[r]
            if h is not None:
                if h < 0:
                    neg_area += -h
                elif h > 0:
                    pos_area += h
            if d is not None:
                difs.append(d)
        min_dif = min(difs) if difs else 0.0
        max_dif = max(difs) if difs else 0.0
        return neg_area, pos_area, min_dif, max_dif

    def _stroke_avg_vol(self, stroke: Stroke) -> float:
        r0 = max(0, stroke.start.pivot_raw_idx)
        r1 = min(len(self.raw_bars) - 1, stroke.end.pivot_raw_idx)
        vols = [
            float(self.raw_bars[r]["volume"])
            for r in range(r0, r1 + 1)
            if self.raw_bars[r].get("volume", 0) > 0 and not self.raw_bars[r].get("is_bad", False)
        ]
        return sum(vols) / len(vols) if vols else 0.0

    def _update_zhongshus(self, t: int) -> None:
        """Strictly consumes ONLY locked_strokes (all have lock_raw_idx <= t)."""
        n = len(self.locked_strokes)
        if n == 0:
            return
        last_idx = n - 1
        last_s = self.locked_strokes[last_idx]

        if self.zhongshus and not self.zhongshus[-1].closed:
            zs = self.zhongshus[-1]
            if last_idx > zs.end_stroke_idx:
                if last_s.low <= zs.zg and last_s.high >= zs.zd:
                    zs.end_stroke_idx = last_idx
                else:
                    zs.closed = True

        if n >= 3:
            start_i = n - 3
            can_start = (not self.zhongshus) or (
                self.zhongshus[-1].closed and start_i > self.zhongshus[-1].end_stroke_idx
            )
            if can_start:
                s0, s1, s2 = self.locked_strokes[start_i], self.locked_strokes[start_i + 1], self.locked_strokes[start_i + 2]
                zg = min(s0.high, s1.high, s2.high)
                zd = max(s0.low, s1.low, s2.low)
                if zd < zg:
                    self.zhongshus.append(
                        Zhongshu(
                            zd=zd,
                            zg=zg,
                            start_stroke_idx=start_i,
                            end_stroke_idx=start_i + 2,
                            confirm_raw_idx=t,
                            closed=False,
                        )
                    )

    def _try_confirm_opposite_stroke(self, prev_end: Fractal, f: Fractal, t: int) -> bool:
        """Check strict non-sharing (>= 4 merged bars) & extreme clearance."""
        if f.pivot_m_idx - prev_end.pivot_m_idx < 4:
            return False
        mid_bars = self.merged[prev_end.pivot_m_idx + 1 : f.pivot_m_idx]
        if prev_end.kind == "BOTTOM" and f.kind == "TOP":
            if not (f.high > prev_end.high and f.low > prev_end.low):
                return False
            if mid_bars and min(m.low for m in mid_bars) < prev_end.low:
                return False
            return True
        if prev_end.kind == "TOP" and f.kind == "BOTTOM":
            if not (f.low < prev_end.low and f.high < prev_end.high):
                return False
            if mid_bars and max(m.high for m in mid_bars) > prev_end.high:
                return False
            return True
        return False

    def step(self, bar: dict[str, Any]) -> dict[str, Any]:
        """Process one new bar strictly online; returns strictly causal state snapshot at `t`."""
        if bar.get("is_ca_jump", False):
            self._reset_state()

        t = len(self.raw_bars)
        self.raw_bars.append(bar)

        bad = (
            bar.get("is_bad", False)
            or bar.get("volume", 0) <= 0
            or bar.get("open", 0) <= 0
            or bar.get("close", 0) <= 0
            or bar.get("high", 0) < bar.get("low", 0)
        )
        if bad:
            self.dif_series.append(self.dif_series[-1] if self.dif_series else None)
            self.dea_series.append(self.dea_series[-1] if self.dea_series else None)
            self.hist_series.append(self.hist_series[-1] if self.hist_series else None)
            return {
                "raw_idx": t,
                "date": bar.get("date", ""),
                "valid_bars_since_reset": self.valid_bars_since_reset,
                "new_fractal": None,
                "last_fractal_kind": self.confirmed_fractals[-1].kind if self.confirmed_fractals else None,
                "signals": [],
                "dif": self.dif_series[-1] or 0.0,
                "dea": self.dea_series[-1] or 0.0,
                "hist": self.hist_series[-1] or 0.0,
                "hist_rising": False,
                "active_zs": (self.zhongshus[-1].zd, self.zhongshus[-1].zg) if self.zhongshus else None,
            }

        self.valid_bars_since_reset += 1
        close_px = float(bar["close"])
        high_px = float(bar["high"])
        low_px = float(bar["low"])
        open_px = float(bar["open"])

        # 1. Online MACD (12, 26, 9)
        if self.ema12 is None:
            self.ema12 = close_px
            self.ema26 = close_px
            dif = 0.0
            self.dea = 0.0
        else:
            self.ema12 = self.ema12 * (11.0 / 13.0) + close_px * (2.0 / 13.0)
            self.ema26 = self.ema26 * (25.0 / 27.0) + close_px * (2.0 / 27.0)
            dif = self.ema12 - self.ema26
            self.dea = self.dea * (8.0 / 10.0) + dif * (2.0 / 10.0)
        hist = 2.0 * (dif - self.dea)
        prev_hist = self.hist_series[-1] if self.hist_series and self.hist_series[-1] is not None else hist
        hist_rising = hist > prev_hist
        self.dif_series.append(dif)
        self.dea_series.append(self.dea)
        self.hist_series.append(hist)

        # 2. Online K-Bar Inclusion Merging
        created_new_merged = False
        if not self.merged:
            init_dir = 1 if close_px >= open_px else -1
            self.merged.append(MergedBar(0, high_px, low_px, init_dir, t, t, t))
            created_new_merged = True
        else:
            prev = self.merged[-1]
            has_inc = (prev.high >= high_px and prev.low <= low_px) or (high_px >= prev.high and low_px <= prev.low)
            if not has_inc:
                new_dir = 1 if high_px > prev.high else -1
                self.merged.append(MergedBar(len(self.merged), high_px, low_px, new_dir, t, t, t))
                created_new_merged = True
            else:
                if prev.direction == 1:
                    if high_px > prev.high:
                        prev.extreme_raw_idx = t
                    prev.high = max(prev.high, high_px)
                    prev.low = max(prev.low, low_px)
                else:
                    if low_px < prev.low:
                        prev.extreme_raw_idx = t
                    prev.high = min(prev.high, high_px)
                    prev.low = min(prev.low, low_px)
                prev.end_raw_idx = t

        # 3. Causal Fractal Confirmation
        new_fractal: Fractal | None = None
        if created_new_merged and len(self.merged) >= 3:
            k = len(self.merged) - 1
            m0, m1, m2 = self.merged[k - 2], self.merged[k - 1], self.merged[k]
            if m1.high > m0.high and m1.high > m2.high and m1.low > m0.low and m1.low > m2.low:
                new_fractal = Fractal(
                    kind="TOP", pivot_m_idx=k - 1, pivot_raw_idx=m1.extreme_raw_idx,
                    confirm_raw_idx=t, high=m1.high, low=m1.low, pivot_price=m1.high,
                )
            elif m1.low < m0.low and m1.low < m2.low and m1.high < m0.high and m1.high < m2.high:
                new_fractal = Fractal(
                    kind="BOTTOM", pivot_m_idx=k - 1, pivot_raw_idx=m1.extreme_raw_idx,
                    confirm_raw_idx=t, high=m1.high, low=m1.low, pivot_price=m1.low,
                )

        # 4. Stroke & Zhongshu Transition
        signals: list[ChanSignal] = []
        stroke_updated = False

        if new_fractal is not None:
            self.confirmed_fractals.append(new_fractal)
            if self.active_stroke is None:
                if self.anchor is None:
                    self.anchor = new_fractal
                elif new_fractal.kind == self.anchor.kind:
                    if (new_fractal.kind == "BOTTOM" and new_fractal.low < self.anchor.low) or (
                        new_fractal.kind == "TOP" and new_fractal.high > self.anchor.high
                    ):
                        self.anchor = new_fractal
                else:
                    if self._try_confirm_opposite_stroke(self.anchor, new_fractal, t):
                        sdir = 1 if new_fractal.kind == "TOP" else -1
                        self.active_stroke = Stroke(
                            direction=sdir, start=self.anchor, end=new_fractal,
                            confirm_raw_idx=t, lock_raw_idx=None,
                            high=max(self.anchor.high, new_fractal.high),
                            low=min(self.anchor.low, new_fractal.low),
                        )
                        stroke_updated = True
            else:
                cur = self.active_stroke
                if new_fractal.kind == cur.end.kind:
                    if (new_fractal.kind == "BOTTOM" and new_fractal.low < cur.end.low) or (
                        new_fractal.kind == "TOP" and new_fractal.high > cur.end.high
                    ):
                        self.active_stroke = Stroke(
                            direction=cur.direction, start=cur.start, end=new_fractal,
                            confirm_raw_idx=t, lock_raw_idx=None,
                            high=max(cur.start.high, new_fractal.high),
                            low=min(cur.start.low, new_fractal.low),
                        )
                        stroke_updated = True
                else:
                    if self._try_confirm_opposite_stroke(cur.end, new_fractal, t):
                        locked = Stroke(
                            direction=cur.direction, start=cur.start, end=cur.end,
                            confirm_raw_idx=cur.confirm_raw_idx, lock_raw_idx=t,
                            high=cur.high, low=cur.low,
                        )
                        self.locked_strokes.append(locked)
                        self._update_zhongshus(t)
                        sdir = 1 if new_fractal.kind == "TOP" else -1
                        self.active_stroke = Stroke(
                            direction=sdir, start=cur.end, end=new_fractal,
                            confirm_raw_idx=t, lock_raw_idx=None,
                            high=max(cur.end.high, new_fractal.high),
                            low=min(cur.end.low, new_fractal.low),
                        )
                        stroke_updated = True

        # 5. Emit Strictly Causal 1B_TREND / 1B / 2B / 3B / 1S / 2S / 3S Signals on Bar t
        if stroke_updated and self.active_stroke is not None and self.valid_bars_since_reset >= self.min_bars_after_reset:
            act = self.active_stroke
            raw_t2 = self.raw_bars[t - 2] if t >= 2 else bar
            strong_buy_f = close_px > float(raw_t2["high"])
            strong_sell_f = close_px < float(raw_t2["low"])

            prior_s = self.locked_strokes[-1] if self.locked_strokes else None
            prior_vol = self._stroke_avg_vol(prior_s) if prior_s else 0.0
            cur_vol = self._stroke_avg_vol(act)
            vol_ratio_pb = (cur_vol / prior_vol) if prior_vol > 0 else 1.0

            if act.direction == -1:  # Down-stroke just confirmed/extended at BOTTOM fractal
                f_bot = act.end
                if self.zhongshus:
                    zs = self.zhongshus[-1]
                    prior_downs = [s for s in self.locked_strokes if s.direction == -1]
                    if prior_downs and f_bot.low < zs.zd:
                        s_prev_down = prior_downs[-1]
                        if f_bot.low < s_prev_down.low:
                            neg_cur, _, min_dif_cur, _ = self._stroke_macd_stats(act)
                            neg_prev, _, min_dif_prev, _ = self._stroke_macd_stats(s_prev_down)
                            if neg_prev > 0 and neg_cur < neg_prev and min_dif_cur > min_dif_prev:
                                # Check if TRUE Double-Zhongshu Downtrend (a + A + b + B + c: ZS_B.zg < ZS_A.zd)
                                is_2hub_trend = (
                                    len(self.zhongshus) >= 2
                                    and self.zhongshus[-1].zg < self.zhongshus[-2].zd
                                )
                                if is_2hub_trend:
                                    signals.append(ChanSignal(
                                        kind="1B_TREND", confirm_raw_idx=t, earliest_exec_raw_idx=t + 1,
                                        pivot_raw_idx=f_bot.pivot_raw_idx, pivot_price=f_bot.low,
                                        stop_price=f_bot.low, strong_fractal=strong_buy_f,
                                        vol_ratio_pullback=vol_ratio_pb, dif=dif, hist=hist, hist_rising=hist_rising,
                                    ))
                                signals.append(ChanSignal(
                                    kind="1B", confirm_raw_idx=t, earliest_exec_raw_idx=t + 1,
                                    pivot_raw_idx=f_bot.pivot_raw_idx, pivot_price=f_bot.low,
                                    stop_price=f_bot.low, strong_fractal=strong_buy_f,
                                    vol_ratio_pullback=vol_ratio_pb, dif=dif, hist=hist, hist_rising=hist_rising,
                                ))

                if len(self.locked_strokes) >= 2 and self.locked_strokes[-1].direction == 1:
                    s_up = self.locked_strokes[-1]
                    if f_bot.low > s_up.start.low:
                        signals.append(ChanSignal(
                            kind="2B", confirm_raw_idx=t, earliest_exec_raw_idx=t + 1,
                            pivot_raw_idx=f_bot.pivot_raw_idx, pivot_price=f_bot.low,
                            stop_price=f_bot.low, strong_fractal=strong_buy_f,
                            vol_ratio_pullback=vol_ratio_pb, dif=dif, hist=hist, hist_rising=hist_rising,
                        ))

                if self.zhongshus and self.locked_strokes and self.locked_strokes[-1].direction == 1:
                    zs = self.zhongshus[-1]
                    s_break = self.locked_strokes[-1]
                    if zs.confirm_raw_idx < t and s_break.low <= zs.zg and s_break.high > zs.zg and f_bot.low > zs.zg:
                        signals.append(ChanSignal(
                            kind="3B", confirm_raw_idx=t, earliest_exec_raw_idx=t + 1,
                            pivot_raw_idx=f_bot.pivot_raw_idx, pivot_price=f_bot.low,
                            stop_price=zs.zg, strong_fractal=strong_buy_f,
                            vol_ratio_pullback=vol_ratio_pb, dif=dif, hist=hist, hist_rising=hist_rising,
                        ))

            elif act.direction == 1:  # Up-stroke just confirmed/extended at TOP fractal
                f_top = act.end
                # 1S: Breakout above Zhongshu ZG with MACD top divergence
                if self.zhongshus:
                    zs = self.zhongshus[-1]
                    prior_ups = [s for s in self.locked_strokes if s.direction == 1]
                    if prior_ups and f_top.high > zs.zg:
                        s_prev_up = prior_ups[-1]
                        if f_top.high > s_prev_up.high:
                            _, pos_cur, _, max_dif_cur = self._stroke_macd_stats(act)
                            _, pos_prev, _, max_dif_prev = self._stroke_macd_stats(s_prev_up)
                            if pos_prev > 0 and pos_cur < pos_prev and max_dif_cur < max_dif_prev:
                                signals.append(ChanSignal(
                                    kind="1S", confirm_raw_idx=t, earliest_exec_raw_idx=t + 1,
                                    pivot_raw_idx=f_top.pivot_raw_idx, pivot_price=f_top.high,
                                    stop_price=f_top.high, strong_fractal=strong_sell_f,
                                    vol_ratio_pullback=vol_ratio_pb, dif=dif, hist=hist, hist_rising=hist_rising,
                                ))

                # 2S: Lower-high top fractal after locked down-stroke (二卖)
                if len(self.locked_strokes) >= 2 and self.locked_strokes[-1].direction == -1:
                    s_dn = self.locked_strokes[-1]
                    if f_top.high < s_dn.start.high:
                        signals.append(ChanSignal(
                            kind="2S", confirm_raw_idx=t, earliest_exec_raw_idx=t + 1,
                            pivot_raw_idx=f_top.pivot_raw_idx, pivot_price=f_top.high,
                            stop_price=f_top.high, strong_fractal=strong_sell_f,
                            vol_ratio_pullback=vol_ratio_pb, dif=dif, hist=hist, hist_rising=hist_rising,
                        ))

                # 3S: Breakdown below Zhongshu ZD followed by bounce staying strictly below ZD (三卖)
                if self.zhongshus and self.locked_strokes and self.locked_strokes[-1].direction == -1:
                    zs = self.zhongshus[-1]
                    s_bd = self.locked_strokes[-1]
                    if zs.confirm_raw_idx < t and s_bd.high >= zs.zd and s_bd.low < zs.zd and f_top.high < zs.zd:
                        signals.append(ChanSignal(
                            kind="3S", confirm_raw_idx=t, earliest_exec_raw_idx=t + 1,
                            pivot_raw_idx=f_top.pivot_raw_idx, pivot_price=f_top.high,
                            stop_price=zs.zd, strong_fractal=strong_sell_f,
                            vol_ratio_pullback=vol_ratio_pb, dif=dif, hist=hist, hist_rising=hist_rising,
                        ))

        return {
            "raw_idx": t,
            "date": bar.get("date", ""),
            "valid_bars_since_reset": self.valid_bars_since_reset,
            "new_fractal": new_fractal,
            "last_fractal_kind": self.confirmed_fractals[-1].kind if self.confirmed_fractals else None,
            "signals": signals,
            "dif": dif,
            "dea": self.dea,
            "hist": hist,
            "hist_rising": hist_rising,
            "active_zs": (self.zhongshus[-1].zd, self.zhongshus[-1].zg) if self.zhongshus else None,
        }
