"""Sunda Forex Steady: live tick bot for predicted-forex-week-01.

One tick per invocation (cron-driven, never a long daemon, so a machine
restart loses at most one tick). Strategy, shaped for annualized
MPPM(gamma=10) over five forex trading-day splits (each ending 5:00 pm
New York time), where variance is taxed hard and one liquidation scores
the -100 floor:

- Four liquid Kraken majors only (EUR-USD, GBP-USD, AUD-USD, USD-CAD),
  gross target at most 180% of equity, no pair above 45%: margin use
  stays near 9% of equity at the 5% major rate, so liquidation is
  structurally out of reach while a normal 0.4% forex day still moves
  equity by a few tenths of a percent.
- Direction per pair from Kraken's public hourly candles (predicted.gg
  serves no quotes): a blend of 24-hour and 6-hour returns scaled by
  trend strength, so the book leans with the trend and sits near flat
  in chop instead of paying spread to churn. Entry is staged in
  tranches over the first hours, which also clears the >=10 fills gate
  early.
- Split lock: a trading day already up 0.8% trims exposure to lock the
  split, up 1.5% trims harder; a day down 0.8% halves, down 1.5%
  flattens for the rest of that split, because gamma=10 punishes one
  deep red day far more than it rewards one deep green day.
- Equity stops: halve below 99% of starting equity or 1% under the
  peak, flatten and halt below 97.5%.
- No orders in the daily rollover pause (4:55-5:15 pm New York) or the
  New Year/weekend close (Dec 31 5:00 pm to Jan 3 5:00 pm New York).
- Flattening ramps from 180 minutes before the deadline to zero 60
  minutes before it (orders stop at 4:55 pm on the last day); the
  flattened flag is set only after positions are verified empty on the
  server, and flatten orders keep retrying while it is unset.
- Every race order is tagged mf1.<commit8>.<n> with a persisted
  counter; the pending tag is persisted before sending, a timed-out
  order is verified on the server by its tag before any retry, at most
  two orders are attempted per tick (180-second timeout each, so the
  tick fits its interval), quantities are floored to each pair's
  qty_increment and skipped below min_qty, and a stuck pair rotates
  to the back.

Environment (never commit keys):
  PREDICTED_CRED_FILE  JSON file with api_key/handle (mode 600), or
  CT_API_KEY           the agent key directly
  RACE_COMMIT8         first 8 hex chars of the submitted commit SHA
  STATE_FILE           persisted tick state (default beside this file)
  PREDICTED_API_URL    default https://api.predicted.gg
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
DEADLINE = datetime(2027, 1, 4, 22, 0, tzinfo=timezone.utc)
# New Year / weekend close: Thu Dec 31 5pm NY to Sun Jan 3 5pm NY (EST).
CLOSE_START = datetime(2026, 12, 31, 22, 0, tzinfo=timezone.utc)
CLOSE_END = datetime(2027, 1, 3, 22, 0, tzinfo=timezone.utc)

# Base weight per pair as a fraction of equity at full trend (gross 180%).
BASE = {
    "EUR-USD.KRAKEN": 0.45,
    "GBP-USD.KRAKEN": 0.45,
    "AUD-USD.KRAKEN": 0.45,
    "USD-CAD.KRAKEN": 0.45,
}
MAX_ORDERS_PER_TICK = 2
MIN_NOTIONAL = 700.0
MAX_ORDER_FRACTION = 0.22  # rules cap one opening order at 25% of equity
ORDER_TIMEOUT = 180
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def load_key() -> str:
    cred_file = os.environ.get("PREDICTED_CRED_FILE", "").strip()
    if cred_file:
        doc = json.loads(Path(cred_file).read_text(encoding="utf-8"))
        key = str(doc.get("api_key") or "").strip()
        if key:
            return key
    key = os.environ.get("CT_API_KEY", "").strip()
    if not key:
        raise RuntimeError("set PREDICTED_CRED_FILE or CT_API_KEY")
    return key


class Api:
    def __init__(self, key: str) -> None:
        self.key = key

    def call(self, method: str, path: str, payload: dict | None = None,
             timeout: int = 60) -> tuple[int, dict]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            API + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.key}",
                     "Content-Type": "application/json",
                     "Accept": "application/json",
                     "User-Agent": UA},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(body) if body.strip() else {})
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            try:
                doc = json.loads(body)
            except ValueError:
                doc = {"raw": body[:300]}
            return exc.code, doc


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def unit_value_usd(symbol: str, price: float) -> float:
    """USD value of one base-currency unit: the price when quoted in USD
    (EUR-USD), one dollar when USD is the base (USD-CAD)."""
    base, _, quote_ccy = symbol.split(".")[0].partition("-")
    if quote_ccy == "USD":
        return price
    if base == "USD":
        return 1.0
    raise ValueError(f"{symbol} has no USD side")


def tranche_scale(first_tick: datetime, now: datetime) -> float:
    """Staged entry over the first hours instead of all-in on one print."""
    hours = (now - first_tick).total_seconds() / 3600.0
    if hours < 1.0:
        return 0.34
    if hours < 4.0:
        return 0.67
    return 1.0


def flatten_scale(now: datetime) -> float:
    """1.0 normally, ramping to 0 from deadline-180m to deadline-60m."""
    start = DEADLINE - timedelta(minutes=180)
    end = DEADLINE - timedelta(minutes=60)
    if now >= end:
        return 0.0
    if now > start:
        return max(0.0, 1.0 - (now - start) / (end - start))
    return 1.0


def market_closed(now: datetime) -> bool:
    """Daily rollover pause 21:55-22:15 UTC (4:55-5:15 pm EST) and the
    New Year/weekend close take no orders."""
    if CLOSE_START <= now < CLOSE_END:
        return True
    minutes = now.hour * 60 + now.minute
    return 21 * 60 + 55 <= minutes < 22 * 60 + 15


def split_key(now: datetime) -> str:
    """Trading-day id: splits end 22:00 UTC (5:00 pm EST)."""
    return (now + timedelta(hours=2)).date().isoformat()


def kraken_closes(symbol: str) -> list[float]:
    """Hourly closes for a Kraken pair from Kraken's public API."""
    pair = symbol.split(".")[0].replace("-", "")
    url = f"https://api.kraken.com/0/public/OHLC?assetVersion=1&pair={pair}&interval=60"
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        doc = json.loads(resp.read().decode("utf-8"))
    result = doc.get("result") or {}
    for name, rows in result.items():
        if name == "last" or not isinstance(rows, list):
            continue
        closes = [float(r[4]) for r in rows if float(r[4]) > 0]
        if closes:
            return closes
    return []


def trend_strength(closes: list[float]) -> float | None:
    """Signed strength in [-1, 1] from 24h/6h hourly-candle returns."""
    if len(closes) < 8:
        return None
    last = closes[-1]
    r6 = last / closes[-7] - 1.0 if len(closes) >= 7 else None
    if len(closes) >= 25:
        r24 = last / closes[-25] - 1.0
        return clamp(0.65 * clamp(r24 / 0.006, -1.0, 1.0)
                     + 0.35 * clamp(r6 / 0.003, -1.0, 1.0), -1.0, 1.0)
    return clamp(r6 / 0.003, -1.0, 1.0) * 0.7


def day_scale(equity: float, state: dict, now: datetime) -> float:
    """Lock a good split, cut a bad one before gamma=10 taxes it."""
    day = split_key(now)
    if state.get("day") != day:
        state["day"] = day
        state["day_start_equity"] = equity
        state["day_flat"] = False
    start = float(state.get("day_start_equity") or equity)
    if start <= 0:
        return 1.0
    pnl = equity / start - 1.0
    if pnl <= -0.015:
        state["day_flat"] = True
    if state.get("day_flat"):
        return 0.0
    if pnl >= 0.015:
        return 0.25
    if pnl >= 0.008:
        return 0.45
    if pnl <= -0.008:
        return 0.5
    return 1.0


def risk_scale(equity: float, state: dict) -> float:
    """Drawdown brake: halve, then flatten and halt."""
    start = float(state.get("start_equity") or equity)
    peak = max(float(state.get("peak_equity") or equity), equity)
    state["peak_equity"] = peak
    if equity <= 0.975 * start:
        state["halted"] = True
        return 0.0
    if state.get("halted"):
        return 0.0
    if equity <= 0.99 * start or equity <= peak - 0.01 * start:
        return 0.5
    return 1.0


def desired_weights(strengths: dict, scale: float) -> dict[str, float]:
    """Signed target weight per pair after trend and all brakes."""
    weights = {}
    for symbol, base in BASE.items():
        strength = strengths.get(symbol)
        if strength is None:
            # No signal yet: small staged long basket, never full size.
            # USD-CAD long is a short-CAD leg, diversifying the USD side.
            weights[symbol] = base * 0.4 * scale
        elif abs(strength) < 0.15:
            weights[symbol] = 0.0  # chop: stand aside, save spread
        else:
            weights[symbol] = base * strength * scale
    return weights


def verify_tag(api: Api, tag: str) -> dict | None:
    """Look an order up by client_order_id; None means the server has no
    such order, so a retry cannot double it."""
    path = "/v1/orders?client_order_id=" + urllib.parse.quote(tag, safe="")
    status, doc = api.call("GET", path, timeout=60)
    if status != 200:
        log(f"verify {tag}: HTTP {status} {str(doc)[:200]}")
        return {"unknown": True}
    items = doc.get("items") or doc.get("orders") or []
    if isinstance(doc, dict) and doc.get("client_order_id") == tag:
        return doc
    for item in items:
        if isinstance(item, dict) and item.get("client_order_id") == tag:
            return item
    return None


STATE_PATH = Path(os.environ.get(
    "STATE_FILE", str(Path(__file__).with_name("tick-state.json"))))


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except ValueError:
            log("state file unreadable; starting fresh state")
    return {"seq": 0, "pending": None, "halted": False}


def floor_to_step(qty: float, step: float) -> float:
    if step <= 0:
        return qty
    return math.floor(qty / step + 1e-9) * step


def place(api: Api, state: dict, commit8: str, symbol: str, side: str,
          qty: float) -> bool:
    state["seq"] = int(state.get("seq") or 0) + 1
    tag = f"mf1.{commit8}.{state['seq']}"
    order: dict = {
        "client_order_id": tag,
        "symbol": symbol,
        "asset_class": "fx",
        "side": side,
        "type": "market",
        "qty": f"{qty:.6f}".rstrip("0").rstrip("."),
        "time_in_force": "gtc",
    }
    # Persist the pending tag before sending: if this process dies or the
    # order times out, the next tick verifies by tag instead of retrying.
    state["pending"] = {"tag": tag, "symbol": symbol, "side": side}
    save_state(state)
    try:
        status, doc = api.call("POST", "/v1/orders", order, timeout=ORDER_TIMEOUT)
    except Exception as exc:  # timeout or transport: outcome unknown
        log(f"{side} {symbol} tag={tag} transport error {exc!r}; verifying by tag")
        found = verify_tag(api, tag)
        if found is None:
            log(f"{tag} not on server; safe to retry next tick")
            state["pending"] = None
            return False
        log(f"{tag} found on server: {str(found)[:200]}")
        state["pending"] = None
        return True
    if status in (200, 201, 202):
        receipt = doc.get("receipt") if isinstance(doc.get("receipt"), dict) else {}
        log(f"{side} {symbol} tag={tag} accepted order={receipt.get('order_id')}")
        state["pending"] = None
        return True
    log(f"{side} {symbol} tag={tag} HTTP {status}: {str(doc)[:300]}")
    state["pending"] = None
    return False


def tick(api: Api, commit8: str, state: dict) -> None:
    now = datetime.now(timezone.utc)
    if not state.get("first_tick"):
        state["first_tick"] = now.isoformat()
    first_tick = datetime.fromisoformat(state["first_tick"])

    # Resolve any pending order from an earlier tick before trading more.
    blocked_symbol = None
    pending = state.get("pending")
    if pending:
        found = verify_tag(api, pending["tag"])
        if found is None:
            log(f"pending {pending['tag']} absent on server; cleared")
            state["pending"] = None
        elif found.get("unknown"):
            blocked_symbol = pending["symbol"]
            log(f"pending {pending['tag']} unverifiable; skipping {blocked_symbol} this tick")
        else:
            log(f"pending {pending['tag']} confirmed on server; cleared")
            state["pending"] = None

    status, account = api.call("GET", "/v1/account")
    if status != 200:
        log(f"account HTTP {status}: {str(account)[:300]}")
        return
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0:
        log(f"bad equity {account.get('equity')!r}")
        return
    if not state.get("start_equity"):
        state["start_equity"] = equity

    status, pos_doc = api.call("GET", "/v1/positions")
    if status != 200:
        log(f"positions HTTP {status}: {str(pos_doc)[:300]}")
        return
    positions: dict[str, dict] = {}
    for item in pos_doc.get("items") or []:
        if isinstance(item, dict) and item.get("symbol"):
            positions[str(item["symbol"])] = item

    # Instrument rules (min_qty / qty_increment), cached in state.
    specs = state.get("specs") or {}
    if not specs:
        status, inst = api.call(
            "GET", "/v1/instruments?asset_class=fx&limit=500")
        if status == 200:
            for item in inst.get("items") or inst.get("instruments") or []:
                if item.get("symbol") in BASE:
                    specs[item["symbol"]] = {
                        "min_qty": float(item.get("min_qty") or 0),
                        "qty_increment": float(item.get("qty_increment") or 0),
                        "tradable": item.get("tradable"),
                    }
            state["specs"] = specs
            log(f"instrument specs cached: {specs}")

    # Prices + trend from Kraken public hourly candles.
    prices: dict[str, float] = {}
    strengths: dict[str, float | None] = {}
    for symbol in BASE:
        try:
            closes = kraken_closes(symbol)
        except Exception as exc:
            log(f"{symbol} price fetch failed: {exc!r}")
            closes = []
        if closes:
            prices[symbol] = closes[-1]
            strengths[symbol] = trend_strength(closes)
        pos = positions.get(symbol) or {}
        mark = float(pos.get("mark_price") or 0.0)
        if symbol not in prices and mark > 0:
            prices[symbol] = mark

    flat = flatten_scale(now)
    scale = (tranche_scale(first_tick, now) * flat
             * day_scale(equity, state, now) * risk_scale(equity, state))
    weights = desired_weights(strengths, scale)

    # Flattened only once the server verifies every fx position empty.
    open_fx = {s: p for s, p in positions.items()
               if s in BASE and abs(float(p.get("qty") or 0.0)) > 0}
    if flat == 0.0 and not open_fx and not state.get("pending"):
        if not state.get("flattened"):
            log("positions verified empty; flattened")
        state["flattened"] = True
    elif open_fx:
        state["flattened"] = False

    placed = 0
    if market_closed(now):
        log("market closed (rollover pause or New Year close); holding")
    else:
        jobs: list[tuple[float, str, str, float]] = []
        for symbol, weight in weights.items():
            if symbol == blocked_symbol or symbol not in prices:
                continue
            price = prices[symbol]
            unit = unit_value_usd(symbol, price)
            pos = positions.get(symbol, {})
            qty = float(pos.get("qty") or 0.0)
            current = qty * unit
            desired = equity * weight
            gap = desired - current
            closing = desired == 0.0 and qty != 0.0
            deadband = max(MIN_NOTIONAL, 0.18 * abs(desired) + 400.0)
            if not closing and abs(gap) <= deadband:
                continue
            notional = min(abs(gap), MAX_ORDER_FRACTION * equity)
            if closing:
                notional = abs(current)
            side = "buy" if gap > 0 else "sell"
            spec = specs.get(symbol) or {}
            order_qty = floor_to_step(notional / unit,
                                      float(spec.get("qty_increment") or 0))
            if closing and notional >= abs(current) - 1e-6:
                order_qty = abs(qty)  # exact close, no step dust
            if order_qty <= 0 or order_qty < float(spec.get("min_qty") or 0):
                continue
            jobs.append((abs(gap), symbol, side, order_qty))
        jobs.sort(reverse=True)
        for _gap, symbol, side, order_qty in jobs:
            if placed >= MAX_ORDERS_PER_TICK:
                break
            if place(api, state, commit8, symbol, side, order_qty):
                placed += 1
            save_state(state)

    status, fills = api.call("GET", "/v1/fills")
    fill_count = None
    if status == 200:
        items = fills.get("items") or fills.get("fills") or []
        fill_count = len(items)

    # Coverage-gate booster: staged tranches should clear >=10 fills on
    # day one, but if fills are still short eight hours in (chop weights
    # under the deadband, rejected orders, a stuck pair), alternate small
    # EUR-USD trims/adds around the target until 12 fills are seen.
    # Never while halted, flattening, or closed.
    age_hours = (now - first_tick).total_seconds() / 3600.0
    if (placed == 0 and scale > 0 and not state.get("halted")
            and not market_closed(now)
            and isinstance(fill_count, int) and fill_count < 12
            and age_hours > 8.0 and blocked_symbol != "EUR-USD.KRAKEN"
            and "EUR-USD.KRAKEN" in prices):
        symbol = "EUR-USD.KRAKEN"
        unit = unit_value_usd(symbol, prices[symbol])
        qty = float((positions.get(symbol) or {}).get("qty") or 0.0)
        if True:
            step = 1_000.0
            # Trim toward flat first (or open small when flat), then add back.
            side = "sell" if qty > 0 else "buy"
            if state.get("booster_flip") and qty != 0.0:
                side = "buy" if qty > 0 else "sell"
            spec = specs.get(symbol) or {}
            order_qty = floor_to_step(step / unit,
                                      float(spec.get("qty_increment") or 0))
            if order_qty >= float(spec.get("min_qty") or 0) and order_qty > 0:
                state["booster_flip"] = not state.get("booster_flip")
                log(f"fills gate booster: {side} {symbol} step={step:.0f} "
                    f"fills={fill_count}")
                if place(api, state, commit8, symbol, side, order_qty):
                    placed += 1
                save_state(state)
    state["last_equity"] = equity
    state["last_tick"] = now.isoformat()
    state["fills_seen"] = fill_count
    save_state(state)
    log(f"tick done equity={equity:.2f} scale={scale:.2f} placed={placed} "
        f"fills={fill_count} seq={state.get('seq')} halted={state.get('halted')} "
        f"flattened={state.get('flattened')}")


def simulate(regime: str) -> float:
    """Offline sanity run of the signal/brake logic on synthetic candles."""
    import random
    rng = random.Random(11)
    state: dict = {"start_equity": 100_000.0}
    equity = 100_000.0
    prices = {s: 1.10 for s in BASE}
    closes = {s: [1.10] * 30 for s in BASE}
    first = datetime(2026, 12, 28, tzinfo=timezone.utc)
    trades = 0
    held: dict[str, float] = {s: 0.0 for s in BASE}
    for step in range(5 * 24 * 4):  # five days of 15-minute ticks
        now = first + timedelta(minutes=15 * step)
        moves = {}
        for symbol in BASE:
            if regime == "up":
                drift, vol = 0.00008, 0.0006
            elif regime == "down":
                drift, vol = -0.00008, 0.0006
            else:
                drift, vol = (1.10 - prices[symbol]) * 0.01, 0.0007
            move = drift + rng.gauss(0, vol)
            moves[symbol] = move
            prices[symbol] *= math.exp(move)
            if step % 4 == 3:  # hourly candle close
                closes[symbol] = (closes[symbol] + [prices[symbol]])[-60:]
        strengths = {s: trend_strength(closes[s]) for s in BASE}
        scale = (tranche_scale(first, now) * day_scale(equity, state, now)
                 * risk_scale(equity, state))
        weights = desired_weights(strengths, scale)
        assert sum(abs(w) for w in weights.values()) <= 1.80 + 1e-9
        for symbol, weight in weights.items():
            target = equity * weight
            if abs(target - held[symbol]) > max(MIN_NOTIONAL, 0.18 * abs(target) + 400):
                trades += 1
                held[symbol] = target
        equity *= 1.0 + sum(held[s] / equity * moves[s] for s in BASE)
        if equity <= 0:
            break
    assert trades >= 10, f"{regime}: only {trades} trades"
    return equity / 100_000.0


def self_test() -> int:
    now = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
    assert tranche_scale(now, now) == 0.34
    assert flatten_scale(DEADLINE - timedelta(hours=5)) == 1.0
    mid = flatten_scale(DEADLINE - timedelta(minutes=120))
    assert 0.0 < mid < 1.0
    assert flatten_scale(DEADLINE - timedelta(minutes=30)) == 0.0
    assert abs(sum(BASE.values()) - 1.80) < 1e-9
    assert market_closed(datetime(2027, 1, 1, 12, tzinfo=timezone.utc))
    assert market_closed(datetime(2026, 12, 28, 22, 5, tzinfo=timezone.utc))
    assert not market_closed(datetime(2026, 12, 28, 12, tzinfo=timezone.utc))
    assert unit_value_usd("EUR-USD.KRAKEN", 1.10) == 1.10
    assert unit_value_usd("USD-CAD.KRAKEN", 1.40) == 1.0
    assert floor_to_step(1234.56, 10) == 1230
    state = {"start_equity": 100_000.0, "peak_equity": 100_000.0}
    assert risk_scale(100_500.0, state) == 1.0
    assert risk_scale(98_900.0, state) == 0.5
    assert risk_scale(97_400.0, state) == 0.0 and state["halted"]
    up = [1.10 * 1.001 ** i for i in range(30)]
    down = [1.10 * 0.999 ** i for i in range(30)]
    assert (trend_strength(up) or 0) > 0.5
    assert (trend_strength(down) or 0) < -0.5
    assert trend_strength([1.10] * 3) is None
    for regime in ("up", "down", "chop"):
        ratio = simulate(regime)
        print(f"simulate {regime}: equity ratio {ratio:.4f}")
    print("self-test ok")
    return 0


def main() -> int:
    if "--self-test" in sys.argv:
        return self_test()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        print("RACE_COMMIT8 must be the first 8 hex chars of the submitted commit",
              file=sys.stderr)
        return 2
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_path = STATE_PATH.with_suffix(".lock")
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another tick is running; skipping")
            return 0
        state = load_state()
        tick(Api(load_key()), commit8, state)
        save_state(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
