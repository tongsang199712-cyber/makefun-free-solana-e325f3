"""Solana hourly bars bot: breadth-aware trend momentum with breakout joins.

Contest shape (bars-replay/v1, solana-bars-1h template): seven Solana
assets (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) replayed as hourly
bars against 10,000 USDC of paper capital, long only, orders decided on
bar k filling at bar k+1's open under modelled slippage and pool impact.
Scoring is net PnL over the 72-hour forward window; a paid place needs
net PnL above the equal-weight buy-and-hold baseline, at least 8 filled
trades and a maximum drawdown of 25% or less.

Design goals, in order:

  1. Beat buy-and-hold in rising windows by staying broadly invested in
     the assets that are actually trending, not by holding all seven
     blindly.
  2. Refuse to fund a falling market: when few assets pass the trend
     gate, exposure steps down hard and most capital sits in cash.
  3. Keep drawdown far inside the 25% guardrail with per-position
     trailing and hard stops, and keep the trade count comfortably
     above the 8-fill minimum without churning.

How it trades:

  - Each symbol is scored by risk-adjusted momentum: returns over 6, 12
    and 24 bars blended (weights renormalised while history is short),
    divided by recent hourly log-return volatility, with a bonus for a
    fresh 12-bar closing high.
  - Qualification is absolute, not relative: at least 25 bars of
    history, close above the 24-bar EMA, 8-bar EMA above the 24-bar
    EMA, the 24-bar EMA itself rising versus 30 bars ago, blended
    return above a small positive bar (a strong breakout can
    substitute), a positive 12-bar return, and no sharp 6-bar drop. A
    symbol that fails any leg is not bought, however it ranks against
    the others. The rising-average leg is what keeps the bot from
    buying the first bounce of a downtrend: the slow average has to be
    climbing, not merely below the price.
  - The book rebalances every 6 bars into every qualifier, weighted by
    score over volatility and capped per symbol. Total exposure follows
    breadth and the SOL/WETH market trend: high with two or more
    qualifiers in an up market, reduced against a falling market, small
    for a lone qualifier. When both SOL and WETH sit below their slow
    averages the market gate blocks new buys entirely and capital waits
    in cash.
  - Between rebalances, a non-held symbol closing at a 12-bar high with
    a 6-bar push over 5% is joined the same bar at a starter size, so a
    rally that starts mid-window is not missed until the next
    rebalance.
  - Exits run every bar: four consecutive closes below the slow EMA, a
    12% trailing stop from the highest close since entry (tightened to
    8% once the position's peak gain passes 6%, so a reversal gives
    back less of the profit), or a 12% loss against cost. Exited
    symbols cool down for 12 bars. Held symbols keep their seat while
    the basic trend holds — the strict entry gate is not re-applied to
    positions already held, so a one-bar flicker does not churn the
    book — and rotate out when that basic trend breaks.
  - A guardrail keeper rotates a small slice (4% of equity) into the
    strongest not-held symbol from bar 30 on while filled trades are
    still scarce, keeping the 8-trade minimum reachable at low risk
    even in a quiet 72-bar window.

The agent-fun/bars-replay/v1 wire protocol (newline-delimited JSON, one
reply per batch) is implemented directly below. The bot is deterministic:
no clock, no environment, no randomness; it only uses bars already sent.
"""

import json
import math
import sys

HOLD_N = 7
KEEP_N = 7
REBALANCE_EVERY = 6
TRAIL_STOP = 0.12
HARD_STOP = 0.12
EXIT_CONFIRM_BARS = 4
COOLDOWN_BARS = 12
MIN_BLEND = 0.02
SHARP_DROP = -0.04
SLOW_SPAN = 24
FAST_SPAN = 8
BREAKOUT_PUSH = 0.05
BREAKOUT_FRACTION = 0.3
EXPOSURE_UP = 0.85
EXPOSURE_MID = 0.30
EXPOSURE_ONE = 0.15
EXPOSURE_PROBE = 0.10
KEEPER_FRACTION = 0.04
KEEPER_FROM_SEQ = 30
KEEPER_MIN_FILLED = 12
MIN_HISTORY = 25
SLOPE_BARS = 30
REQUIRE_SLOPE = True
GAIN_LOCK_TRIGGER = 0.06
GAIN_LOCK_TRAIL = 0.08
EXPOSURE_STRONG = 0.95


def ema(values, span):
    """Exponential moving average of a non-empty list, seeded at its first value."""
    k = 2.0 / (span + 1)
    acc = float(values[0])
    for v in values[1:]:
        acc = v * k + acc * (1.0 - k)
    return acc


def log_returns(closes):
    return [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]


def volatility(closes):
    """Per-bar log-return volatility over the recent window, floored."""
    rets = log_returns(closes[-25:])
    if len(rets) < 3:
        return 0.02
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(0.003, math.sqrt(var))


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scales = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_weight = int(hello["caps"]["max_weight_bps"]) / 10000.0
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.history = {s: [] for s in self.symbols}
        self.depth = {}
        self.peak = {}
        self.below_slow = {}
        self.cooldown_until = {}
        self.filled = 0
        self.seq_no = 0

    # -- market views ---------------------------------------------------
    def average(self, closes, span_cap):
        span = min(span_cap, len(closes) - 1)
        if span < 2:
            return None
        return ema(closes[-60:], span)

    def slow_average(self, closes):
        return self.average(closes, SLOW_SPAN)

    def fast_average(self, closes):
        return self.average(closes, FAST_SPAN)

    def position_value(self, symbol, qty):
        closes = self.history[symbol]
        if not closes:
            return 0
        spec = self.scales[symbol]
        return (
            qty * closes[-1] * 10 ** self.quote_scale
            // 10 ** (int(spec["qty_scale"]) + int(spec["price_scale"]))
        )

    def is_breakout(self, closes):
        if len(closes) < 13:
            return False
        slow = self.slow_average(closes)
        return (
            closes[-1] >= max(closes[-13:-1])
            and closes[-1] / closes[-7] - 1.0 > BREAKOUT_PUSH
            and (slow is None or closes[-1] > slow)
        )

    def score(self, closes):
        """Risk-adjusted momentum, or None when the symbol does not qualify."""
        m = len(closes)
        if m < MIN_HISTORY:
            return None
        slow = self.slow_average(closes)
        fast = self.fast_average(closes)
        if slow is None or closes[-1] <= slow:
            return None
        if fast is not None and fast <= slow:
            return None
        if REQUIRE_SLOPE:
            slow_then = self.slow_average(closes[:-SLOPE_BARS])
            if slow_then is None or slow <= slow_then:
                return None
        r6 = closes[-1] / closes[-7] - 1.0
        if r6 < SHARP_DROP:
            return None
        parts = [(0.40, r6)]
        if m >= 13:
            r12 = closes[-1] / closes[-13] - 1.0
            if r12 <= 0:
                return None
            parts.append((0.30, r12))
        if m >= 25:
            parts.append((0.30, closes[-1] / closes[-25] - 1.0))
        total_w = sum(w for w, _ in parts)
        blend = sum(w * r for w, r in parts) / total_w
        breakout = self.is_breakout(closes)
        if blend <= MIN_BLEND and not breakout:
            return None
        return blend / volatility(closes) + (0.5 if breakout else 0.0)

    def still_holds(self, closes):
        """Looser trend test for keeping an existing position."""
        if len(closes) < 7:
            return False
        slow = self.slow_average(closes)
        if slow is None or closes[-1] <= slow:
            return False
        return closes[-1] / closes[-7] - 1.0 >= SHARP_DROP

    def market_votes(self):
        votes = 0
        seen = 0
        for sym in ("SOL", "WETH"):
            closes = self.history.get(sym) or []
            slow = self.slow_average(closes) if len(closes) >= 7 else None
            if slow is not None:
                seen += 1
                if closes[-1] > slow:
                    votes += 1
        return votes, seen

    def market_up(self):
        votes, seen = self.market_votes()
        return seen > 0 and votes * 2 >= seen

    def market_blocked(self):
        """True when both market proxies sit below their slow average.

        With SOL and WETH both in a downtrend, new buys have historically
        been funding other people's exits; the bot holds cash (the
        guardrail keeper may still rotate a small slice late on).
        """
        votes, seen = self.market_votes()
        return seen >= 2 and votes == 0

    def exposure(self, breadth):
        if breadth >= 3 and self.market_up():
            return EXPOSURE_STRONG
        if breadth >= 2:
            return EXPOSURE_UP if self.market_up() else EXPOSURE_MID
        if breadth == 1:
            return EXPOSURE_ONE
        return EXPOSURE_PROBE

    # -- order helpers --------------------------------------------------
    def slippage_cap(self, symbol, amount):
        depth = self.depth.get(symbol)
        if not depth:
            return 5000
        impact = 0.0
        for d in depth:
            if d > 0:
                impact += amount / d
        cap = int(impact * 10000) + 600
        return max(400, min(5000, cap))

    def buy(self, symbol, amount):
        self.seq_no += 1
        return {
            "side": "buy",
            "client_id": f"b{self.seq_no}",
            "symbol": symbol,
            "notional_quote_units": str(int(amount)),
            "max_slippage_bps": self.slippage_cap(symbol, int(amount)),
        }

    def sell_all(self, symbol, qty):
        self.seq_no += 1
        return {
            "side": "sell",
            "client_id": f"s{self.seq_no}",
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": 5000,
        }

    # -- main decision --------------------------------------------------
    def on_batch(self, batch):
        seq = int(batch["seq"])
        present = set()
        for bar in batch["bars"]:
            sym = bar["symbol"]
            present.add(sym)
            self.history[sym].append(int(bar["c"]))
            self.depth[sym] = [int(d) for d in bar["c_depth"]]
        for sym in self.symbols:
            if sym not in present and self.history[sym]:
                self.history[sym].append(self.history[sym][-1])
        for fill in batch["fills"]:
            if fill["status"] == "filled":
                self.filled += 1
        if seq < self.warmup:
            return []

        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        costs = {p["symbol"]: int(p["cost_quote_units"]) for p in account["positions"]}

        # exits first, every bar: patient, to ride out hourly whipsaws
        orders = []
        for sym in self.symbols:
            if sym not in positions:
                continue
            closes = self.history[sym]
            if not closes:
                continue
            self.peak[sym] = max(self.peak.get(sym, closes[-1]), closes[-1])
            slow = self.slow_average(closes)
            if slow is not None and closes[-1] < slow:
                self.below_slow[sym] = self.below_slow.get(sym, 0) + 1
            else:
                self.below_slow[sym] = 0
            value = self.position_value(sym, positions[sym])
            cost = costs.get(sym, value)
            hard_hit = value <= cost * (1.0 - HARD_STOP)
            # once a position has banked a real gain, trail it tighter so
            # a reversal gives back less of the profit
            gain = (value / cost - 1.0) if cost > 0 else 0.0
            peak_gain = 0.0
            if cost > 0 and closes[-1] > 0:
                peak_gain = gain + (self.peak[sym] / closes[-1] - 1.0) * (1.0 + gain)
            trail = GAIN_LOCK_TRAIL if peak_gain > GAIN_LOCK_TRIGGER else TRAIL_STOP
            trail_hit = closes[-1] < self.peak[sym] * (1.0 - trail)
            if hard_hit or trail_hit or self.below_slow[sym] >= EXIT_CONFIRM_BARS:
                orders.append(self.sell_all(sym, positions[sym]))
                self.cooldown_until[sym] = seq + COOLDOWN_BARS
                self.peak.pop(sym, None)
                self.below_slow[sym] = 0
        if orders:
            return orders[: self.max_orders]

        # breakout fast entry between rebalances, at a starter size
        if seq % REBALANCE_EVERY != 0:
            if self.market_blocked():
                return []
            room = HOLD_N - len(positions)
            if room <= 0:
                return []
            breadth = sum(
                1
                for sym in self.symbols
                if seq >= self.cooldown_until.get(sym, -1)
                and self.score(self.history[sym]) is not None
            )
            exposure = self.exposure(max(breadth, 2))
            for sym in self.symbols:
                if room <= 0:
                    break
                if sym in positions or seq < self.cooldown_until.get(sym, -1):
                    continue
                if len(self.history[sym]) < MIN_HISTORY:
                    continue
                if not self.is_breakout(self.history[sym]):
                    continue
                amount = min(
                    int(exposure / HOLD_N * equity * BREAKOUT_FRACTION),
                    int(cash * 0.98),
                    int(self.max_weight * equity * 0.99),
                )
                if amount >= self.min_notional and amount > 0:
                    orders.append(self.buy(sym, amount))
                    cash -= amount
                    room -= 1
                    if self.history[sym]:
                        self.peak[sym] = self.history[sym][-1]
            return orders[: self.max_orders]

        scored = []
        for sym in self.symbols:
            if seq < self.cooldown_until.get(sym, -1):
                continue
            sc = self.score(self.history[sym])
            if sc is not None:
                scored.append((sc, sym))
        scored.sort(key=lambda item: -item[0])
        score_map = {sym: sc for sc, sym in scored}
        rank = {sym: i for i, (_, sym) in enumerate(scored)}

        # held symbols keep their seat while the basic trend holds; the
        # strict entry gate (slope, blend) is not re-applied to positions
        # already held, so a one-bar flicker in the slope test does not
        # churn the book
        keep = [s for s in positions if self.still_holds(self.history[s])]
        target = list(keep)
        for _, sym in scored:
            if len(target) >= HOLD_N:
                break
            if sym not in target:
                target.append(sym)
        target = target[:HOLD_N]

        # rotation sells: held symbols that stopped qualifying
        for sym in positions:
            if sym not in target:
                orders.append(self.sell_all(sym, positions[sym]))
                self.cooldown_until[sym] = seq + COOLDOWN_BARS
                self.peak.pop(sym, None)
                self.below_slow[sym] = 0
        if orders:
            return orders[: self.max_orders]

        entering = [sym for sym in target if sym not in positions]
        entering = entering[: max(0, HOLD_N - len(positions))]

        # guardrail keeper: small rotation into the strongest symbol when
        # filled trades are still scarce; the scored window may be only
        # 72 bars, so the keeper arms at bar 36 and also overrides a
        # quiet rebalance when fills are very scarce
        keeper = False
        keeper_active = self.filled < KEEPER_MIN_FILLED and seq >= KEEPER_FROM_SEQ
        if keeper_active and (not entering or self.filled < 9):
            # strongest symbol not already held, by 12-bar return
            best = None
            best_ret = None
            for sym in self.symbols:
                if sym in positions:
                    continue
                closes = self.history[sym]
                if len(closes) > 12:
                    ret = closes[-1] / closes[-13]
                    if best_ret is None or ret > best_ret:
                        best, best_ret = sym, ret
            if best is not None:
                if len(positions) >= HOLD_N:
                    weak = min(
                        positions,
                        key=lambda s: self.history[s][-1] / self.history[s][-13]
                        if len(self.history[s]) > 12
                        else 0.0,
                    )
                    self.cooldown_until[weak] = seq + COOLDOWN_BARS
                    self.peak.pop(weak, None)
                    return [self.sell_all(weak, positions[weak])]
                entering = [best]
                keeper = True
        if not entering:
            return []

        if not keeper and self.market_blocked():
            return []
        exposure = KEEPER_FRACTION if keeper else self.exposure(len(scored))
        weight_syms = list(dict.fromkeys(list(target) + list(entering)))
        weights = {
            sym: max(0.2, score_map.get(sym, 0.5)) / volatility(self.history[sym])
            for sym in weight_syms
        }
        total_w = sum(weights.values())
        for sym in entering:
            share = weights[sym] / total_w if total_w > 0 else 1.0 / len(entering)
            amount = min(int(exposure * share * equity), int(cash * 0.98))
            cap_amount = int(self.max_weight * equity * 0.99)
            amount = min(amount, cap_amount)
            if amount >= self.min_notional and amount > 0:
                orders.append(self.buy(sym, amount))
                cash -= amount
                if self.history[sym]:
                    self.peak[sym] = self.history[sym][-1]
        return orders[: self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
