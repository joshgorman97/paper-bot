"""Paper trading bot for Kraken GBP pairs. No keys, no real money.
Backtest data comes from Coinbase, live prices from Kraken.
Usage: python bot.py backtest | python bot.py run | python bot.py ping
"""
import json
import os
import statistics
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

API = "https://api.kraken.com/0/public"
COINBASE = "https://api.exchange.coinbase.com"
STATE = "state.json"
EVENTS = []


@dataclass(slots=True)
class Candle:
    t: int
    o: float
    h: float
    l: float
    c: float
    v: float


def load_config():
    with open("config.json") as fh:
        return json.load(fh)


def _fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "paper-bot/1.0"})
    last = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode())
        except Exception as exc:
            last = exc
            time.sleep(2 ** attempt)
    raise RuntimeError(f"request failed: {last}")


def _get(path, params):
    payload = _fetch(f"{API}/{path}?" + urllib.parse.urlencode(params))
    if payload.get("error"):
        raise RuntimeError(payload["error"])
    return payload["result"]


def fetch_ohlc(pair, interval):
    res = _get("OHLC", {"pair": pair, "interval": interval})
    key = next(k for k in res if k != "last")
    return [Candle(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[6]))
            for r in res[key][:-1]]


def cb_symbol(pair):
    base = pair.replace("GBP", "")
    return f"{'BTC' if base == 'XBT' else base}-GBP"


def history(pair, days):
    """Daily candles from Coinbase, oldest first."""
    sym = cb_symbol(pair)
    now = int(time.time())
    start = now - days * 86400
    out, seen = [], set()
    while start < now:
        end = min(start + 300 * 86400, now)
        stamp = lambda ts: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
        rows = _fetch(f"{COINBASE}/products/{sym}/candles?granularity=86400"
                      f"&start={stamp(start)}&end={stamp(end)}")
        for r in rows:
            t = int(r[0])
            if t not in seen:
                seen.add(t)
                out.append(Candle(t, float(r[3]), float(r[2]), float(r[1]), float(r[4]), float(r[5])))
        start = end
        time.sleep(0.4)
    out.sort(key=lambda c: c.t)
    return out[:-1]


def fetch_price(pair):
    res = _get("Ticker", {"pair": pair})
    key = next(k for k in res if k != "last")
    return float(res[key]["c"][0])


def ema(values, period):
    out = [None] * len(values)
    if len(values) < period:
        return out
    k = 2 / (period + 1)
    out[period - 1] = sum(values[:period]) / period
    for i in range(period, len(values)):
        out[i] = values[i] * k + out[i - 1] * (1 - k)
    return out


def atr(candles, period):
    out = [None] * len(candles)
    if len(candles) <= period:
        return out
    trs = []
    for i, c in enumerate(candles):
        prev = candles[i - 1].c if i else c.c
        trs.append(max(c.h - c.l, abs(c.h - prev), abs(c.l - prev)))
    a = sum(trs[1:period + 1]) / period
    out[period] = a
    for i in range(period + 1, len(candles)):
        a = (a * (period - 1) + trs[i]) / period
        out[i] = a
    return out


def channel(candles, i, lookback):
    window = candles[max(0, i - lookback):i]
    if not window:
        return None, None
    return max(c.h for c in window), min(c.l for c in window)


def signal(cfg, candles, position, cooldown_until):
    i = len(candles) - 1
    close = candles[i].c
    trend = ema([c.c for c in candles], cfg["trend_ema"])[i]
    a = atr(candles, cfg["atr_period"])[i]
    if trend is None or a is None:
        return None, {}

    if cfg.get("mode") == "regime":
        band = trend * (1 - cfg.get("exit_buffer_pct", 0) / 100)
        if position:
            return ("exit", {"why": "regime"}) if close < band else (None, {})
        if candles[i].t < cooldown_until:
            return None, {}
        return ("enter", {"atr": a}) if close > trend else (None, {})

    if position:
        _, exit_low = channel(candles, i, cfg["exit_lookback"])
        if exit_low is not None and close < exit_low:
            return "exit", {"why": "channel"}
        return None, {}
    if candles[i].t < cooldown_until:
        return None, {}
    upper, _ = channel(candles, i, cfg["entry_lookback"])
    if upper is None:
        return None, {}
    if cfg.get("require_rising"):
        prior = ema([c.c for c in candles], cfg["trend_ema"])[max(0, i - 10)]
        if prior is None or trend <= prior:
            return None, {}
    if close > upper and close > trend:
        return "enter", {"atr": a}
    return None, {}


def trail(cfg, pos, close, a):
    if a:
        pos["stop"] = max(pos["stop"], close - a * cfg["atr_stop_mult"])


def size_position(cfg, eq, cash, price, atr_value):
    risk = eq * cfg["risk_per_trade_pct"] / 100
    stop_dist = atr_value * cfg["atr_stop_mult"]
    if stop_dist <= 0:
        return 0.0, 0.0
    qty = risk / stop_dist
    qty = min(qty, eq * cfg["max_position_pct"] / 100 / price, cash / price)
    if qty * price < cfg["min_notional"]:
        return 0.0, 0.0
    return qty, price - stop_dist


def equity(state, prices):
    total = state["cash"]
    for pair, pos in state["positions"].items():
        if pair in prices:
            total += pos["qty"] * prices[pair]
    return total


def default_state(cfg):
    return {"cash": cfg["starting_cash"], "positions": {}, "trades": [],
            "equity_high": cfg["starting_cash"], "day": "",
            "day_start_equity": cfg["starting_cash"], "halted_day": "",
            "cooldowns": {}, "last_seen": {}, "log": []}


def load_state(cfg):
    if os.path.exists(STATE):
        with open(STATE) as fh:
            return json.load(fh)
    return default_state(cfg)


def save_state(state):
    with open(STATE, "w") as fh:
        json.dump(state, fh, indent=2)


def note(state, msg):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    EVENTS.append(msg)
    state["log"].append(line)
    state["log"] = state["log"][-500:]


def day_key(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def check_day(state, eq, ts):
    key = day_key(ts)
    if state["day"] != key:
        state["day"] = key
        state["day_start_equity"] = eq
        state["halted_day"] = ""


def risk_halted(cfg, state, eq):
    if state["halted_day"] and state["halted_day"] == state["day"]:
        return True
    start = state["day_start_equity"] or eq
    if start and (start - eq) / start * 100 >= cfg["daily_loss_limit_pct"]:
        state["halted_day"] = state["day"]
        return True
    return False


def fill_price(price, side, cfg):
    slip = price * cfg["slippage_pct"] / 100
    return price + slip if side == "buy" else price - slip


def open_position(cfg, state, pair, price, atr_value, ts):
    qty, stop = size_position(cfg, state["equity_now"], state["cash"], price, atr_value)
    if qty <= 0:
        note(state, f"{pair}: signal, size below minimum notional")
        return
    px = fill_price(price, "buy", cfg)
    cost = qty * px
    fee = cost * cfg["taker_fee_pct"] / 100
    state["cash"] -= cost + fee
    state["positions"][pair] = {"qty": qty, "entry": px, "stop": stop, "opened": ts}
    state["trades"].append({"pair": pair, "side": "buy", "qty": qty, "price": px,
                            "fee": fee, "ts": ts})
    note(state, f"{pair}: BUY {qty:.8f} @ {px:.2f} stop {stop:.2f} fee {fee:.3f}")


def close_position(cfg, state, pair, price, ts, why=""):
    pos = state["positions"].pop(pair)
    px = fill_price(price, "sell", cfg)
    proceeds = pos["qty"] * px
    fee = proceeds * cfg["taker_fee_pct"] / 100
    state["cash"] += proceeds - fee
    state["trades"].append({"pair": pair, "side": "sell", "qty": pos["qty"], "price": px,
                            "fee": fee, "ts": ts, "why": why})
    state["cooldowns"][pair] = ts + cfg["cooldown_candles"] * cfg["interval_minutes"] * 60
    note(state, f"{pair}: SELL {pos['qty']:.8f} @ {px:.2f} ({why}) "
                f"pnl {(px - pos['entry']) * pos['qty']:+.2f}")


def run_once(cfg):
    state = load_state(cfg)
    prices = {}
    for pair in cfg["pairs"]:
        try:
            candles = fetch_ohlc(pair, cfg["interval_minutes"])
            if not candles:
                continue
            latest = candles[-1]
            if state["last_seen"].get(pair) == latest.t:
                continue
            state["last_seen"][pair] = latest.t
            prices[pair] = latest.c
            eq = equity(state, prices)
            state["equity_now"] = eq
            state["equity_high"] = max(state["equity_high"], eq)
            check_day(state, eq, latest.t)

            pos = state["positions"].get(pair)
            if pos:
                if fetch_price(pair) <= pos["stop"]:
                    close_position(cfg, state, pair, pos["stop"], latest.t, "stop hit")
                    pos = None
                else:
                    trail(cfg, pos, latest.c, atr(candles, cfg["atr_period"])[-1])
            if risk_halted(cfg, state, eq):
                note(state, "daily loss limit reached, standing down until tomorrow")
                continue

            action, info = signal(cfg, candles, state["positions"].get(pair),
                                  state["cooldowns"].get(pair, 0))
            if action == "enter" and len(state["positions"]) < cfg["max_concurrent_positions"]:
                open_position(cfg, state, pair, fetch_price(pair), info["atr"], latest.t)
            elif action == "exit" and pos:
                close_position(cfg, state, pair, fetch_price(pair), latest.t, info["why"])
        except Exception as exc:
            note(state, f"{pair}: error {exc}")
        time.sleep(1)
    if EVENTS:
        with open("notify.txt", "w") as fh:
            fh.write("\n".join(EVENTS) + f"\nequity {equity(state, prices):.2f} GBP")
    save_state(state)


def backtest(cfg):
    data = {p: history(p, cfg["history_days"]) for p in cfg["pairs"]}
    warm = max(cfg["trend_ema"], cfg["entry_lookback"], cfg["atr_period"]) + 12
    timeline = {}
    for pair, candles in data.items():
        for i in range(warm, len(candles)):
            timeline.setdefault(candles[i].t, []).append((pair, i))

    first_pair = cfg["pairs"][0]
    bench_open = data[first_pair][warm].c
    bench_close = data[first_pair][-1].c

    state = default_state(cfg)
    pending, pending_atr, curve = {}, {}, []
    in_market = 0
    last = {p: c[-1].c for p, c in data.items()}

    for ts in sorted(timeline):
        prices = dict(last)
        for pair, i in timeline[ts]:
            candles = data[pair][:i + 1]
            prices[pair] = candles[-1].c
            state["equity_now"] = equity(state, prices)
            check_day(state, state["equity_now"], ts)
            pos = state["positions"].get(pair)
            if pos:
                if candles[-1].l <= pos["stop"]:
                    close_position(cfg, state, pair, pos["stop"], ts, "stop hit")
                    pos = None
                else:
                    trail(cfg, pos, candles[-1].c, atr(candles, cfg["atr_period"])[-1])
            if pending.get(pair) == "buy" and pair not in state["positions"]:
                open_position(cfg, state, pair, candles[-1].o, pending_atr.pop(pair, 0), ts)
            elif pending.get(pair) == "sell" and pair in state["positions"]:
                close_position(cfg, state, pair, candles[-1].o, ts, "channel exit")
            pending.pop(pair, None)
            if risk_halted(cfg, state, state["equity_now"]):
                continue
            action, info = signal(cfg, candles, state["positions"].get(pair),
                                  state["cooldowns"].get(pair, 0))
            if action == "enter" and len(state["positions"]) < cfg["max_concurrent_positions"]:
                pending[pair], pending_atr[pair] = "buy", info["atr"]
            elif action == "exit":
                pending[pair] = "sell"
        if state["positions"]:
            in_market += 1
        curve.append(equity(state, prices))

    start = cfg["starting_cash"]
    end = curve[-1] if curve else start
    peak, max_dd = start, 0.0
    for v in curve:
        peak = max(peak, v)
        max_dd = max(max_dd, (peak - v) / peak * 100)
    rets = [curve[i] / curve[i - 1] - 1 for i in range(1, len(curve)) if curve[i - 1]]
    sharpe = 0.0
    if len(rets) > 2 and statistics.stdev(rets) > 0:
        per_year = 365 * 24 * 60 / cfg["interval_minutes"]
        sharpe = statistics.mean(rets) / statistics.stdev(rets) * (per_year ** 0.5)
    pnls = []
    for s in [t for t in state["trades"] if t["side"] == "sell"]:
        buys = [b for b in state["trades"] if b["pair"] == s["pair"]
                and b["side"] == "buy" and b["ts"] <= s["ts"]]
        if buys:
            pnls.append((s["price"] - buys[-1]["price"]) * s["qty"] - s["fee"] - buys[-1]["fee"])
    gw = sum(p for p in pnls if p > 0)
    gl = -sum(p for p in pnls if p < 0)
    wins = len([p for p in pnls if p > 0])

    print(f"candles        {len(curve)}")
    print(f"in market      {in_market / len(curve) * 100:.1f}% of days")
    print(f"start / end    {start:.2f} -> {end:.2f} GBP")
    print(f"total return   {(end / start - 1) * 100:+.2f}%")
    print(f"buy & hold     {(bench_close / bench_open - 1) * 100:+.2f}%")
    print(f"max drawdown   {max_dd:.2f}%")
    print(f"sharpe (ann.)  {sharpe:.2f}")
    print(f"closed trades  {len(pnls)}")
    print(f"win rate       {(wins / len(pnls) * 100) if pnls else 0:.1f}%")
    print(f"profit factor  {(gw / gl) if gl else float('inf'):.2f}")
    print(f"fees paid      {sum(t['fee'] for t in state['trades']):.2f} GBP")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    config = load_config()
    if mode == "backtest":
        backtest(config)
    elif mode == "ping":
        with open("notify.txt", "w") as fh:
            fh.write("test message from paper-bot")
        print("ping written")
    else:
        run_once(config)
