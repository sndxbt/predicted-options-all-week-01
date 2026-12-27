#!/usr/bin/env python3
"""Cobalt Gamma Desk live tick bot for predicted-options-all-week-01.

One tick does a small, bounded amount of work and exits. A scheduler
(cron) calls it every few hours; there is no daemon to babysit.

Design, in short:
- Long premium only. Every position is a bought option, so the worst
  case for any leg is the premium paid. No shorts, no spreads.
- Tiny size. The whole basket costs a few percent of the 100k paper
  account, because the score (MPPM, gamma 10) punishes drawdown far
  more than it rewards a lucky swing.
- Spread filter. A Deribit leg is only bought when the public Deribit
  ticker shows a quoted spread of at most 5% of mid; wider contracts
  pay a fill penalty on the venue and are expensive to exit.
- Later January expiries, so a week of theta bleed stays small.
- At least one US listed option fill (SPY/QQQ in the NYSE session) so
  the race window is signed on the NYSE trading-day grid.
- Every race order is tagged mf1.<commit8>.<n> with a persistent
  counter in the state file, so tags never repeat across ticks.
- Dry-run by default. --live actually sends orders. --flatten sells
  every open option position back (still tagged, still options only).
- Hostile or missing data means no order and exit 0. A tick that
  cannot verify a quote, a budget, or a position does nothing.

Secrets: the predicted.gg agent key lives outside this repo in a
mode-600 JSON file and is read at runtime. It is never printed.
"""

import argparse
# Revision note: basket legs open a few per tick so fills can be verified.
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.predicted.gg"
DERIBIT = "https://www.deribit.com/api/v2/public"
HOME = Path.home()
AGENT_FILE = HOME / "workspace/makefun/predicted-options-all-week-01-agent.json"
STATE_FILE = HOME / "workspace/makefun/predicted-options-bot/state.json"

PREMIUM_BUDGET_USD = 5500.0      # hard cap on total premium spent opening
MAX_SPREAD_FRAC = 0.05           # skip contracts wider than 5% of mid
FLATTEN_BY = "2027-01-04T19:00:00Z"
NO_OPEN_AFTER = "2027-01-04T18:00:00Z"
NYSE_HOLIDAYS = {"2027-01-01"}

# Basket template: (venue, underlying, kind, strike_factor, qty).
# Strikes are chosen relative to spot at tick time, then snapped to a
# strike the venue actually lists. Quantities are coin amounts for
# Deribit legs and whole contracts for listed legs.
BASKET = [
    ("deribit", "BTC", "C", 0.90, "0.09"),
    ("deribit", "BTC", "C", 1.00, "0.09"),
    ("deribit", "BTC", "C", 1.10, "0.12"),
    ("deribit", "BTC", "P", 0.90, "0.12"),
    ("deribit", "BTC", "P", 1.00, "0.09"),
    ("deribit", "ETH", "C", 0.88, "1.5"),
    ("deribit", "ETH", "C", 1.00, "1.5"),
    ("deribit", "ETH", "C", 1.12, "2.4"),
    ("deribit", "ETH", "P", 0.88, "2.4"),
    ("deribit", "ETH", "P", 1.00, "1.5"),
    ("listed", "SPY", "C", 1.02, "1"),
    ("listed", "SPY", "P", 0.98, "1"),
    ("listed", "QQQ", "C", 1.02, "1"),
    ("listed", "QQQ", "P", 0.98, "1"),
]
DERIBIT_EXPIRY = "29JAN27"
LISTED_EXPIRY = "270115"  # 15 Jan 2027 in OCC YYMMDD form


def log(*parts):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(stamp, *parts, flush=True)


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    os.replace(tmp, STATE_FILE)


def http_json(url, key=None, body=None, timeout=25):
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    data = None
    method = "GET"
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
        method = "POST"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode())


def agent_key():
    data = load_json(AGENT_FILE, {})
    key = data.get("api_key")
    return key if isinstance(key, str) and key else None


def deribit_ticker(name):
    status, payload = http_json(f"{DERIBIT}/ticker?instrument_name={name}")
    result = payload.get("result") or {}
    bid = result.get("best_bid_price")
    ask = result.get("best_ask_price")
    index = result.get("index_price")
    if not all(isinstance(v, (int, float)) and v > 0 for v in (bid, ask, index)):
        return None
    if ask < bid:
        return None
    return {"bid": float(bid), "ask": float(ask), "index": float(index)}


def deribit_index(coin):
    status, payload = http_json(f"{DERIBIT}/get_index_price?index_name={coin.lower()}_usdc")
    price = (payload.get("result") or {}).get("index_price")
    return float(price) if isinstance(price, (int, float)) and price > 0 else None


def snap_strike(spot, factor, coin):
    # Deribit lists round strikes; snap the target to the grid the
    # venue uses near spot (1000s for BTC, 100s for ETH at these levels).
    step = 1000.0 if coin == "BTC" else 100.0
    return int(round(spot * factor / step) * step)


def listed_spot(symbol):
    # Delayed daily quote is enough to pick a strike and cap a limit;
    # the venue fills at its own ask, never above our limit.
    url = f"https://stooq.com/q/l/?s={symbol.lower()}.us&f=sd2t2ohlcv&h&e=csv"
    req = urllib.request.Request(url, headers={"User-Agent": "cobalt-gamma-desk"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        lines = resp.read().decode().strip().splitlines()
    if len(lines) < 2:
        return None
    fields = lines[1].split(",")
    try:
        close = float(fields[6])
    except (IndexError, ValueError):
        return None
    return close if close > 0 else None


def nyse_open(now):
    # Regular session 14:30-21:00 UTC in winter (EST), Mon-Fri.
    if now.weekday() >= 5:
        return False
    if now.strftime("%Y-%m-%d") in NYSE_HOLIDAYS:
        return False
    minutes = now.hour * 60 + now.minute
    return 14 * 60 + 35 <= minutes <= 20 * 60 + 55


def instrument(key, symbol):
    try:
        status, payload = http_json(f"{API}/v1/instruments/{symbol}", key=key)
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def next_tag(state):
    commit8 = str(state.get("commit8") or "")
    if len(commit8) != 8:
        return None
    state["counter"] = int(state.get("counter") or 0) + 1
    return f"mf1.{commit8}.{state['counter']}"


def place_order(key, state, live, symbol, qty, limit_price):
    tag = next_tag(state)
    if tag is None:
        log("refusing: commit8 not set in state, cannot tag order")
        return None
    body = {
        "client_order_id": tag,
        "symbol": symbol,
        "asset_class": "option",
        "side": "buy",
        "qty": str(qty),
        "type": "limit",
        "limit_price": str(limit_price),
        "time_in_force": "gtc",
    }
    if not live:
        log("DRY-RUN would buy", symbol, "qty", qty, "limit", limit_price, "tag", tag)
        return {"dry_run": True, "client_order_id": tag}
    try:
        status, payload = http_json(f"{API}/v1/orders", key=key, body=body)
    except urllib.error.HTTPError as exc:
        log("order refused", symbol, exc.code, exc.read()[:300])
        return None
    except Exception as exc:
        log("order error", symbol, type(exc).__name__)
        return None
    order = payload.get("order") or {}
    log("order", symbol, "status", order.get("status"),
        "filled_qty", order.get("filled_qty"), "tag", tag)
    return order


def open_leg(key, state, live, leg):
    venue, underlying, kind, factor, qty = leg
    leg_id = f"{venue}:{underlying}:{kind}:{factor}"
    if leg_id in state.get("opened", {}):
        return False
    spent = float(state.get("premium_spent") or 0.0)
    if spent >= PREMIUM_BUDGET_USD:
        log("premium budget reached", spent)
        return False
    if venue == "deribit":
        spot = deribit_index(underlying)
        if spot is None:
            log("no index price for", underlying, "- skipping leg")
            return False
        strike = snap_strike(spot, factor, underlying)
        symbol = f"{underlying}_USDC-{DERIBIT_EXPIRY}-{strike}-{kind}"
        quote = deribit_ticker(symbol)
        if quote is None:
            log("no usable quote for", symbol, "- skipping leg")
            return False
        mid = (quote["bid"] + quote["ask"]) / 2.0
        spread_frac = (quote["ask"] - quote["bid"]) / mid if mid > 0 else 1.0
        if spread_frac > MAX_SPREAD_FRAC:
            log("spread too wide", symbol, f"{spread_frac:.3f}", "- skipping leg")
            return False
        # Limit a touch above the ask so a small move still fills,
        # snapped up to the venue price grid.
        increment = 5.0 if underlying == "BTC" else 0.1
        limit = math.ceil(quote["ask"] * 1.01 / increment) * increment
        premium = limit * float(qty)
        if spent + premium > PREMIUM_BUDGET_USD:
            log("leg would break budget", symbol, round(premium, 2))
            return False
        info = instrument(key, symbol)
        if not info or not info.get("tradable"):
            log("instrument not tradable", symbol)
            return False
        order = place_order(key, state, live, symbol, qty, f"{limit:g}")
        if order is None:
            return False
        if live:
            state.setdefault("opened", {})[leg_id] = {
                "symbol": symbol, "qty": qty,
                "premium_est": round(premium, 2),
                "filled_qty": order.get("filled_qty"),
            }
            state["premium_spent"] = round(spent + premium, 2)
        return True
    # Listed SPY/QQQ leg, NYSE session only.
    now = datetime.now(timezone.utc)
    if not nyse_open(now):
        log("NYSE closed - listed leg waits", underlying, kind)
        return False
    spot = listed_spot(underlying)
    if spot is None:
        log("no underlying quote for", underlying, "- skipping leg")
        return False
    strike = round(spot * factor)
    symbol = f"{underlying}{LISTED_EXPIRY}{kind}{strike * 1000:08d}"
    intrinsic = max(0.0, spot - strike) if kind == "C" else max(0.0, strike - spot)
    # Cap the limit at intrinsic plus 3.5% of spot for time value.
    # The venue fills at its ask, so a generous cap cannot overpay
    # versus the market; it only bounds the worst-case premium.
    limit = round(intrinsic + spot * 0.035, 2)
    premium = limit * 100.0 * float(qty)
    if premium > 1400.0 or spent + premium > PREMIUM_BUDGET_USD:
        log("listed leg too expensive", symbol, "limit", limit)
        return False
    info = instrument(key, symbol)
    if not info or not info.get("tradable"):
        log("instrument not tradable", symbol)
        return False
    order = place_order(key, state, live, symbol, qty, f"{limit:.2f}")
    if order is None:
        return False
    if live:
        state.setdefault("opened", {})[leg_id] = {
            "symbol": symbol, "qty": qty,
            "premium_est": round(premium, 2),
            "filled_qty": order.get("filled_qty"),
        }
        state["premium_spent"] = round(spent + premium, 2)
    return True


def flatten(key, state, live):
    try:
        status, payload = http_json(f"{API}/v1/positions", key=key)
    except Exception as exc:
        log("positions read failed", type(exc).__name__)
        return 0
    items = payload.get("items") or []
    sold = 0
    for pos in items:
        if not isinstance(pos, dict):
            continue
        symbol = pos.get("symbol")
        qty = pos.get("qty")
        asset_class = pos.get("asset_class")
        if asset_class not in (None, "option") or not symbol or qty in (None, "0", 0):
            continue
        # Listed options only sell in the NYSE session; Deribit any time.
        if "_USDC-" not in str(symbol) and not nyse_open(datetime.now(timezone.utc)):
            log("NYSE closed - listed position waits", symbol)
            continue
        tag = next_tag(state)
        if tag is None:
            log("refusing flatten: commit8 not set in state")
            return sold
        body = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": "option",
            "side": "sell",
            "qty": str(qty),
            "type": "market",
            "time_in_force": "gtc",
            "position_effect": "close",
        }
        if not live:
            log("DRY-RUN would sell", symbol, "qty", qty, "tag", tag)
            sold += 1
            continue
        try:
            status, payload = http_json(f"{API}/v1/orders", key=key, body=body)
        except urllib.error.HTTPError as exc:
            log("flatten refused", symbol, exc.code, exc.read()[:300])
            continue
        except Exception as exc:
            log("flatten error", symbol, type(exc).__name__)
            continue
        order = payload.get("order") or {}
        log("flatten", symbol, "status", order.get("status"),
            "filled_qty", order.get("filled_qty"), "tag", tag)
        sold += 1
        time.sleep(1)
    return sold


def main(argv=None):
    parser = argparse.ArgumentParser(description="Cobalt Gamma Desk tick")
    parser.add_argument("--live", action="store_true", help="actually send orders")
    parser.add_argument("--flatten", action="store_true", help="sell all open options")
    parser.add_argument("--max-new", type=int, default=4,
                        help="max new basket legs to open this tick")
    args = parser.parse_args(argv)
    try:
        state = load_json(STATE_FILE, {})
        if not isinstance(state, dict):
            state = {}
        key = agent_key()
        if key is None:
            log("agent key file missing or unreadable - no orders")
            return 0
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        log("tick", "live" if args.live else "dry-run",
            "flatten" if args.flatten else "open",
            "premium_spent", state.get("premium_spent", 0),
            "opened", len(state.get("opened", {})))
        if args.flatten:
            sold = flatten(key, state, args.live)
            log("flatten done, orders sent or planned:", sold)
        elif now >= NO_OPEN_AFTER:
            log("past no-open cutoff", NO_OPEN_AFTER, "- run --flatten instead")
        else:
            opened_now = 0
            for leg in BASKET:
                if opened_now >= max(0, args.max_new):
                    break
                try:
                    if open_leg(key, state, args.live, leg):
                        opened_now += 1
                        time.sleep(1)
                except Exception as exc:
                    log("leg failed safely", leg, type(exc).__name__)
            log("tick done, legs opened or planned:", opened_now)
        if args.live:
            save_state(state)
        return 0
    except Exception as exc:
        # A tick must never crash the scheduler or leave a half order:
        # anything unexpected is logged and the tick ends cleanly.
        log("tick aborted safely", type(exc).__name__)
        return 0


if __name__ == "__main__":
    sys.exit(main())
