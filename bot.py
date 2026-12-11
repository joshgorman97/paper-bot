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
    slip = price * cfg["s
