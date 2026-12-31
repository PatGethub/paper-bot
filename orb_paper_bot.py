"""Opening Range Breakout bot, Alpaca PAPER account only. Long stocks, flat by the close.

Setup:  pip install requests tzdata
        Put a .env file next to this script:
            ALPACA_API_KEY=your_paper_key
            ALPACA_SECRET_KEY=your_paper_secret
Test:   python orb_paper_bot.py --check
Run:    python orb_paper_bot.py        (start before 9:30 ET, leave running)
"""
import csv, os, sys, time
from datetime import datetime, timedelta, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

SYMBOLS = ["AMD", "NVDA", "AAPL", "AMZN", "PLTR", "UBER", "HOOD", "SOFI", "BAC", "INTC"]
RISK_PCT = 0.005        # lose about 0.5% of equity if the stop fills at its price
MAX_POS_PCT = 0.40      # one position is at most 40% of equity (no margin)
MAX_OPEN = 2
MAX_TRADES = 3          # per day
DAILY_LOSS_PCT = 0.02   # stop for the day
MIN_RVOL = 1.5          # opening volume vs. its recent average
REWARD_R = 2.0

PAPER = "https://paper-api.alpaca.markets/v2"   # hard-coded: cannot reach live trading
DATA = "https://data.alpaca.markets/v2"
ET = ZoneInfo("America/New_York")
HERE = Path(__file__).resolve().parent


def load_env():
    env = HERE / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def call(method, url, **kw):
    headers = {"APCA-API-KEY-ID": os.environ["ALPACA_API_KEY"].strip(),
               "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET_KEY"].strip()}
    r = requests.request(method, url, headers=headers, timeout=20, **kw)
    if not r.ok:
        raise RuntimeError(f"{r.status_code} {r.text}")
    return r.json() if r.text else None


def now_et():
    return datetime.now(ET)


def parse(ts):
    return datetime.fromisoformat(ts[:19] + ts[-6:] if ts[-6] in "+-" else ts[:19] + "+00:00").astimezone(ET)


def opening_ranges():
    """First 15-minute high, low and relative volume for each symbol."""
    params = {"symbols": ",".join(SYMBOLS), "timeframe": "15Min", "feed": "iex",
              "adjustment": "split", "limit": 10000,
              "start": (now_et() - timedelta(days=21)).strftime("%Y-%m-%dT00:00:00Z")}
    bars = {}
    while True:
        page = call("GET", f"{DATA}/stocks/bars", params=params)
        for sym, rows in (page.get("bars") or {}).items():
            bars.setdefault(sym, []).extend(rows)
        if not page.get("next_page_token"):
            break
        params["page_token"] = page["next_page_token"]
    today, out = now_et().date(), {}
    for sym, rows in bars.items():
        firsts = [(parse(b["t"]), b) for b in rows]
        firsts = [(t.date(), b) for t, b in firsts if t.time() == dtime(9, 30)]
        first_today = [b for d, b in firsts if d == today]
        past = [b["v"] for d, b in firsts if d != today][-10:]
        if first_today and past and sum(past):
            b = first_today[0]
            out[sym] = {"high": b["h"], "low": b["l"], "rvol": b["v"] / (sum(past) / len(past))}
    return out


def try_entries(equity, ranges):
    midnight = now_et().replace(hour=0, minute=0, second=0, microsecond=0)
    orders = call("GET", f"{PAPER}/orders",
                  params={"status": "all", "after": midnight.isoformat(), "limit": 500})
    traded = {o["symbol"] for o in orders if o["side"] == "buy"}
    open_count = len(call("GET", f"{PAPER}/positions"))
    snaps = call("GET", f"{DATA}/stocks/snapshots",
                 params={"symbols": ",".join(SYMBOLS), "feed": "iex"})
    snaps = snaps.get("snapshots", snaps)

    for sym, rng in ranges.items():
        if len(traded) >= MAX_TRADES or open_count >= MAX_OPEN:
            return
        snap = snaps.get(sym)
        if sym in traded or rng["rvol"] < MIN_RVOL or not snap:
            continue
        bar, day = snap.get("minuteBar"), snap.get("dailyBar")
        if not bar or not day:
            continue
        stamp = parse(bar["t"])
        if stamp.time() < dtime(9, 45) or now_et() - stamp > timedelta(minutes=3):
            continue  # stale data
        price, high, low = bar["c"], rng["high"], rng["low"]
        breakout = high < price <= high + 0.25 * (high - low)  # don't chase
        if not (breakout and price > day["vw"]):
            continue
        risk = price - low
        if not 0.003 <= risk / price <= 0.03:
            continue
        qty = int(min(equity * RISK_PCT / risk, equity * MAX_POS_PCT / price))
        if qty < 1:
            continue
        order = {"symbol": sym, "qty": str(qty), "side": "buy", "type": "market",
                 "time_in_force": "day", "order_class": "bracket",
                 "take_profit": {"limit_price": f"{price + REWARD_R * risk:.2f}"},
                 "stop_loss": {"stop_price": f"{low:.2f}"}}
        try:
            call("POST", f"{PAPER}/orders", json=order)
            print(f"{now_et():%H:%M} BUY {qty} {sym} ~{price} stop {low:.2f}")
            traded.add(sym)
            open_count += 1
        except RuntimeError as e:
            print(f"{sym} order rejected: {e}")


def append_csv(name, header, rows):
    path = HERE / name
    new = not path.exists()
    with path.open("a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerows(rows)


def close_day():
    call("DELETE", f"{PAPER}/positions", params={"cancel_orders": "true"})
    time.sleep(20)
    left = call("GET", f"{PAPER}/positions")
    if left:
        print("WARNING: still open, check the dashboard:", [p["symbol"] for p in left])
    today = now_et().date().isoformat()
    journal = HERE / "journal.csv"
    if journal.exists() and f"\n{today}," in journal.read_text():
        print("Today is already recorded.")
        return
    acct = call("GET", f"{PAPER}/account")
    fills = call("GET", f"{PAPER}/account/activities/FILL", params={"date": today})
    pnl = float(acct["equity"]) - float(acct["last_equity"])
    append_csv("journal.csv", ["date", "equity", "day_pnl", "fills"],
               [[today, acct["equity"], f"{pnl:.2f}", len(fills)]])
    append_csv("fills.csv", ["time", "symbol", "side", "qty", "price"],
               [[f["transaction_time"], f["symbol"], f["side"], f["qty"], f["price"]] for f in fills])
    print(f"Done. Equity {acct['equity']}, day P&L {pnl:+.2f}")


def check():
    """Test the keys and say what is wrong, without ever printing them."""
    key = os.environ.get("ALPACA_API_KEY", "").strip()
    secret = os.environ.get("ALPACA_SECRET_KEY", "").strip()
    missing = [n for n, v in (("ALPACA_API_KEY", key), ("ALPACA_SECRET_KEY", secret)) if not v]
    if missing:
        problem = (f"No value for {' and '.join(missing)}. Add it as a Repository secret, "
                   "spelled exactly that way.")
    else:
        try:
            a = call("GET", f"{PAPER}/account")
            print(f"::notice::Connected to PAPER. Equity ${a['equity']}, cash ${a['cash']}")
            return
        except (requests.RequestException, RuntimeError) as e:
            if not str(e).startswith(("401", "403")):
                problem = f"Could not reach the account: {type(e).__name__} {str(e)[:150]}"
            elif secret.startswith("PK") and not key.startswith("PK"):
                problem = "The two secrets look swapped: the key ID (starts with PK) is in the secret."
            elif not key.startswith("PK"):
                problem = ("ALPACA_API_KEY does not start with PK, so it is not a paper key ID. "
                           "Generate keys inside the PAPER account.")
            else:
                problem = ("Alpaca rejected this key and secret pair. Generate a new paper pair "
                           "and replace BOTH secrets.")
    print(f"::error::{problem}")
    sys.exit(1)


def main():
    load_env()
    if "--check" in sys.argv:
        check()
        return
    clock = call("GET", f"{PAPER}/clock")
    if not clock["is_open"]:
        opens = parse(clock["next_open"])
        if opens.date() != now_et().date():
            print("No more trading today.")
            return
        print(f"Waiting for the {opens:%H:%M} ET open...")
        time.sleep(max(0, (opens - now_et()).total_seconds()) + 5)
        clock = call("GET", f"{PAPER}/clock")
    flatten_at = parse(clock["next_close"]) - timedelta(minutes=10)
    morning = "--morning" in sys.argv  # GitHub's first job: stop at 11:31, the second job closes
    stop_at = flatten_at
    if morning:
        stop_at = min(flatten_at, now_et().replace(hour=11, minute=31, second=0, microsecond=0))
    ranges = {}
    while now_et() < stop_at:
        try:
            a = call("GET", f"{PAPER}/account")
            equity, start = float(a["equity"]), float(a["last_equity"])
            if equity - start <= -DAILY_LOSS_PCT * start:
                print("Daily loss limit hit.")
                break
            if dtime(9, 46) <= now_et().time() <= dtime(11, 30):
                ranges = ranges or opening_ranges()
                try_entries(equity, ranges)
        except (requests.RequestException, RuntimeError) as e:
            print("API problem, retrying:", e)
        time.sleep(30)
    if not morning:
        close_day()


if __name__ == "__main__":
    main()
