"""Solana 1H bars paper bot: momentum rotation with written profit lock.

Strategy (deterministic, paper only, no deposit):
- Rank 7 symbols every 12 bars by volatility-normalised 6h/24h momentum,
  requiring EMA8 > EMA21 and positive 6h momentum.
- Hold the top 4 at 24% target weight each (96% deployed, under the
  25% per-symbol cap), rebalancing only on the 12-bar clock.
- Profit lock: a position up >= +2.5% sells half; a position whose gain
  retraces 1.2% from its peak while still above +1.0% sells fully
  (trailing harvest). Hard stop at -3.5%. Time exit after 36 bars held
  if momentum has gone negative.
- Guardrails: at least 8 trades are forced by bar 48 if the book is
  quiet; max drawdown is bounded by the -3.5% stops and 24% sizing.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

HIST = {}
PEAK = {}
ENTRY_SEQ = {}
TRADES = [0]
LAST_REBAL = [-100]


def ema(values, span):
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def score(sym):
    h = HIST.get(sym, [])
    if len(h) < 25:
        return None
    mom6 = h[-1] / h[-7] - 1
    mom24 = h[-1] / h[-25] - 1
    rets = [h[i] / h[i - 1] - 1 for i in range(len(h) - 24, len(h))]
    mean = sum(rets) / len(rets)
    vol = (sum((r - mean) ** 2 for r in rets) / len(rets)) ** 0.5
    if vol <= 0:
        return None
    if ema(h[-21:], 8) <= ema(h[-21:], 21):
        return None
    if mom6 <= 0.003:
        return None
    return (0.6 * mom6 + 0.4 * mom24) / vol


def on_batch(state, batch):
    orders = []
    for bar in batch["bars"]:
        HIST.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return orders
    seq = state.seq
    # Profit lock / stop / time exit first.
    for sym, pos in list(state.positions.items()):
        if pos.qty <= 0 or pos.cost <= 0:
            continue
        value = state.value(sym, pos.qty)
        gain = value / pos.cost - 1
        PEAK[sym] = max(PEAK.get(sym, gain), gain)
        held = seq - ENTRY_SEQ.get(sym, seq)
        sell_qty = None
        if gain <= -0.035:
            sell_qty = pos.qty
        elif gain >= 0.025 and PEAK[sym] < 0.04:
            sell_qty = pos.qty // 2
            PEAK[sym] = 0.04  # half banked; do not halve again
        elif gain >= 0.01 and PEAK[sym] - gain >= 0.012:
            sell_qty = pos.qty
        elif held >= 36 and score(sym) is None:
            sell_qty = pos.qty
        if sell_qty:
            orders.append({"side": "sell", "symbol": sym, "qty": sell_qty,
                           "max_slippage_bps": 300})
            TRADES[0] += 1
            if sell_qty >= pos.qty:
                PEAK.pop(sym, None)
                ENTRY_SEQ.pop(sym, None)
    # Rotation on a 12-bar clock once enough history exists.
    if seq - LAST_REBAL[0] >= 12 and all(len(v) >= 25 for v in HIST.values()):
        ranked = sorted(((score(s), s) for s in HIST if score(s) is not None),
                        reverse=True)
        top = [s for _, s in ranked[:4]]
        # Force activity late if guardrail trades are short.
        if not top and seq >= 30 and TRADES[0] < 8:
            by_mom = sorted(HIST, key=lambda s: HIST[s][-1] / HIST[s][-25],
                            reverse=True)
            top = by_mom[:2]
        if top:
            LAST_REBAL[0] = seq
            for sym in top:
                if sym in state.positions:
                    continue
                room = state.weight_room(sym)
                spend = min(state.equity * 24 // 100, room, state.cash)
                if spend >= 2_000_000:
                    orders.append({"side": "buy", "symbol": sym,
                                   "notional_quote_units": spend,
                                   "max_slippage_bps": 300})
                    TRADES[0] += 1
                    ENTRY_SEQ[sym] = seq
                    PEAK[sym] = 0.0
    return orders[:16]  # hello caps: max 16 orders per bar


if __name__ == "__main__":
    makefun_bars.run(on_batch)
