#!/usr/bin/env python3
"""Trend-filtered NVDA PMCC: LSEG closes + Sanji's book -> next-session Sanji orders.

Poor man's covered call: a deep in-the-money LEAP stands in for the shares and
weekly out-of-the-money calls are written against it. The 20/50-day moving
average decides whether to be in the position at all:
  trend up, no LEAP            -> BUY 1 call  270DTE+ pct:-N  (about 0.75 delta)
  trend up, LEAP, no short     -> SHT calls   5DTE+   pct:+N  (about 0.30 delta)
                                  skipped when an earnings date falls in the week
  trend up, LEAP < 90 days     -> SEL it and BUY a new LEAP (only with no short open)
  short call open              -> wait for expiry or assignment (Sanji applies both)
  trend down                   -> BTC the short call, SEL the LEAP
  short shares from assignment -> BTC them; the LEAP stays

Sanji cannot resolve delta: or mid tokens yet (no chain snapshot in Robin), so the
target deltas are turned into pct: strikes with Black-Scholes at the latest 30-day
implied volatility from the thesis tracker, and every order is a market order.
"""

from __future__ import annotations

import json
import math
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
CONID = 4815747  # NVDA common stock, NASDAQ, USD
RIC = "NVDA.O"
MULTIPLIER = 100
SHORT_EXPIRY = "5DTE+"   # weekly call: listed expiry nearest 5 calendar days out
LEAP_EXPIRY = "270DTE+"  # LEAP: listed expiry nearest 270 days out, at least 270 left
LEAP_DELTA, SHORT_DELTA = 0.75, 0.30
LEAP_YEARS, SHORT_YEARS = 0.8, 7 / 365  # time to expiry used to turn delta into pct:
ROLL_DAYS = 90           # roll the LEAP when fewer calendar days than this remain
RATE = 0.04
DEFAULT_IV = 0.55        # used only if the tracker has no implied vol yet
VRP_PATH = ROOT / "gh-pages" / "helios" / "thesis" / "vrp.json"
# Announced NVDA earnings dates (YYYY-MM-DD). No weekly call is written when one of
# these falls between the session and seven days later. Add each date when NVDA
# announces it; with no upcoming date here the earnings filter cannot act.
EARNINGS_DATES: list[str] = []
HISTORY_DAYS = 420  # calendar days pulled; enough for ~250 sessions with a 50-day mean
CHART_SESSIONS = 250


def credential(name: str) -> str:
    value = os.environ.get(f"LSEG_{name.upper()}")
    path = Path.home() / ".lseg" / name
    if not value and path.is_file():
        value = path.read_text().strip()
    if not value:
        raise RuntimeError(f"Missing LSEG_{name.upper()}")
    return value


def fetch_closes() -> list[tuple[date, float]]:
    import lseg.data as ld
    import pandas as pd

    today = datetime.now(ZoneInfo("America/New_York")).date()
    session = ld.session.platform.Definition(
        app_key=credential("app_key"),
        grant=ld.session.platform.GrantPassword(
            username=credential("username"), password=credential("password")
        ),
        signon_control=True,
    ).get_session()
    session.open()
    ld.session.set_default(session)
    try:
        frame = ld.get_history(
            universe=RIC,
            fields=["TRDPRC_1"],
            interval="daily",
            start=(today - timedelta(days=HISTORY_DAYS)).isoformat(),
            end=(today + timedelta(days=1)).isoformat(),
        )
    finally:
        ld.close_session()
    if frame is None or frame.empty:
        raise RuntimeError("LSEG returned no NVDA daily prices")
    column = "TRDPRC_1" if "TRDPRC_1" in frame else frame.columns[0]
    series = pd.to_numeric(frame[column], errors="coerce").dropna()
    closes = [(pd.Timestamp(index).date(), float(value)) for index, value in series.items()]
    return sorted(set(closes))


def _qty(item: dict) -> int:
    qty = item.get("qty", item.get("quantity", item.get("position", item.get("shares"))))
    if isinstance(qty, bool) or not isinstance(qty, (int, float)) or not float(qty).is_integer():
        raise ValueError(f"Position entry has no integral quantity: {item}")
    side = str(item.get("side", item.get("action", ""))).lower()
    if side in ("short", "sht", "sell_to_open") and qty > 0:
        qty = -qty
    return int(qty)


def _entries(book: object) -> list[dict]:
    if book in ({}, [], None):
        return []
    items = book.get("positions", book.get("holdings", book)) if isinstance(book, dict) else book
    if isinstance(items, dict):
        if "conid" in items or "underlying" in items:
            items = [items]
        else:  # keyed by conid or by an id; skip scalar fields such as cash
            rows = []
            for key, value in items.items():
                if isinstance(value, dict):
                    rows.append(value if ("conid" in value or "underlying" in value) else {**value, "conid": key})
                elif isinstance(value, (int, float)) and not isinstance(value, bool) and str(key).isdigit():
                    rows.append({"conid": key, "qty": value})
            items = rows
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise ValueError("Unrecognized positions.json structure")
    return items


def book_state(book: object) -> dict:
    """NVDA shares and option legs from Sanji's book.

    Sanji has not published the positions.json shape yet, so this accepts the
    common ones and fails loudly on anything it cannot read. Short positions may
    be negative quantities or carry side/action "short"/"SHT". Option legs keep
    their expiry and strike when the book has them, so they can be closed by name.
    Short shares are allowed: a short call assigned against a LEAP leaves the book
    short 100 shares.
    """
    state = {"shares": 0, "short_puts": 0, "short_calls": 0, "long_options": 0,
             "long_calls": 0, "long_puts": 0, "cash": None, "legs": []}
    if isinstance(book, dict):
        cash = book.get("cash")
        if isinstance(cash, (int, float)) and not isinstance(cash, bool):
            state["cash"] = float(cash)
    for item in _entries(book):
        asset = item.get("underlying", item.get("conid"))
        if asset is None:
            raise ValueError(f"Position entry has no conid: {item}")
        if str(asset) != str(CONID):
            continue
        contract = str(item.get("contract", "underlying")).lower()
        qty = _qty(item)
        if contract == "underlying":
            state["shares"] += qty
        elif contract in ("put", "call"):
            if qty < 0:
                state[f"short_{contract}s"] += -qty
            else:
                state["long_options"] += qty
                state[f"long_{contract}s"] += qty
            state["legs"].append({"contract": contract, "qty": qty,
                                  "expiry": item.get("expiry"), "strike": item.get("strike")})
        else:
            raise ValueError(f"Unknown contract type: {contract}")
    return state


def signal_from_closes(prices: list[float]) -> tuple[float, float, bool]:
    """The trend filter. Shared by the nightly order run and the backtest.

    Bullish when the 20-day mean close is above the 50-day mean. Ties are not bullish.
    """
    ma20 = sum(prices[-20:]) / 20
    ma50 = sum(prices[-50:]) / 50
    return ma20, ma50, ma20 > ma50


def nasdaq_schedule(now: datetime):
    import pandas_market_calendars as mcal

    day = now.astimezone(ZoneInfo("America/New_York")).date()
    return mcal.get_calendar("NASDAQ").schedule(
        start_date=day - timedelta(days=14), end_date=day + timedelta(days=14)
    )


def next_session(now: datetime) -> date:
    """First session that has not opened yet. Orders cannot target a session already trading."""
    import pandas as pd

    schedule = nasdaq_schedule(now)
    upcoming = schedule[schedule["market_open"] > pd.Timestamp(now)]
    if upcoming.empty:
        raise RuntimeError("No next NASDAQ session found")
    return upcoming.index[0].date()


def latest_session(now: datetime) -> date:
    """Last session that has already closed, so its daily close is final.

    GitHub can start the 03:00 UTC run hours late, e.g. 06:30 New York the next
    morning. Using the calendar date there would treat today's not-yet-open
    session as the latest one and call yesterday's close stale.
    """
    import pandas as pd

    schedule = nasdaq_schedule(now)
    done = schedule[schedule["market_close"] <= pd.Timestamp(now)]
    if done.empty:
        raise RuntimeError("No recent NASDAQ session found")
    return done.index[-1].date()


def _ncdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _ninv(p: float) -> float:
    lo, hi = -10.0, 10.0
    for _ in range(100):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if _ncdf(mid) < p else (lo, mid)
    return (lo + hi) / 2


def delta_to_pct(delta: float, iv: float, years: float, rate: float = RATE) -> int:
    """Call strike with the given delta, as a whole-percent offset from the open.

    Black-Scholes: N(d1) = delta  =>  K = S * exp(-(d1*s*sqrt(T) - (r + s^2/2)*T)).
    """
    d1 = _ninv(delta)
    ratio = math.exp(-(d1 * iv * math.sqrt(years) - (rate + iv * iv / 2) * years))
    return round((ratio - 1) * 100)


def latest_iv(path: Path = VRP_PATH) -> tuple[float, str]:
    """Most recent 30-day ATM implied vol from the thesis tracker, as a decimal."""
    try:
        rows = json.loads(path.read_text())["series"]
        row = next(r for r in reversed(rows) if r.get("iv") is not None)
        return float(row["iv"]) / 100, f"tracker IV {row['iv']:.1f}% ({row['d']})"
    except (OSError, ValueError, KeyError, StopIteration, TypeError):
        return DEFAULT_IV, f"no tracker IV, default {DEFAULT_IV:.0%}"


def earnings_in_week(session: date, dates: list[str] | None = None) -> str | None:
    for d in EARNINGS_DATES if dates is None else dates:
        day = date.fromisoformat(d)
        if session <= day <= session + timedelta(days=7):
            return d
    return None


def _pct_token(pct: int) -> str:
    return f"pct:{pct}"


def pmcc_orders(state: dict, bullish: bool, close: float, session: date,
                iv: float = DEFAULT_IV, earnings: list[str] | None = None) -> tuple[list[dict], str]:
    """Pick tomorrow's PMCC step. Returns (orders, reason)."""
    day = session.isoformat()
    orders: list[dict] = []
    reasons: list[str] = []

    def order(kind: str, action: str, qty: int, contract: str,
              expiry: str | None = None, strike: object = None) -> dict:
        n = sum(1 for o in orders if o["id"].startswith(f"nvda-{kind}-"))
        o = {"id": f"nvda-{kind}-{day}" + (f"-{n + 1}" if n else ""), "for": day,
             "order_type": "mkt", "action": action, "qty": qty, "underlying": CONID,
             "contract": contract}
        if contract != "underlying":
            o.update(expiry=expiry, strike=strike)
        o["ref"] = "open"
        orders.append(o)
        return o

    def named(leg: dict) -> bool:
        return leg["expiry"] is not None and leg["strike"] is not None

    if state["short_puts"] or state["long_puts"]:
        return [], "The book holds NVDA puts this strategy did not open. No new orders."

    shares = state["shares"]
    if shares < 0:
        order("cover", "BTC", -shares, "underlying")
        reasons.append(f"Short call was assigned. Buy back {-shares} shares; the LEAP stays.")
    elif shares > 0:
        order("shares-exit", "SEL", shares, "underlying")
        reasons.append(f"Sell {shares} NVDA shares; this strategy holds the LEAP instead.")

    calls = [leg for leg in state["legs"] if leg["contract"] == "call"]
    shorts = [leg for leg in calls if leg["qty"] < 0]
    longs = [leg for leg in calls if leg["qty"] > 0]

    if not bullish:
        if not calls:
            reasons.append("Trend is down and no LEAP is held. Stay out.")
            return orders, " ".join(reasons)
        missing = [leg for leg in calls if not named(leg)]
        if missing:
            reasons.append("Trend is down, but the book does not give expiry and strike for every "
                           "call, so they cannot be closed by name. Close them by hand.")
            return orders, " ".join(reasons)
        for leg in shorts:
            order("btc", "BTC", -leg["qty"], "call", str(leg["expiry"]), leg["strike"])
        for leg in longs:
            order("leap-exit", "SEL", leg["qty"], "call", str(leg["expiry"]), leg["strike"])
        reasons.append("Trend is down. Buy back the short call and sell the LEAP.")
        return orders, " ".join(reasons)

    leap_pct = delta_to_pct(LEAP_DELTA, iv, LEAP_YEARS)
    short_pct = delta_to_pct(SHORT_DELTA, iv, SHORT_YEARS)
    leaps = state["long_calls"]

    if not leaps:
        order("leap", "BUY", 1, "call", LEAP_EXPIRY, _pct_token(leap_pct))
        reasons.append(f"Trend is up and no LEAP is held. Buy one {LEAP_EXPIRY} call at {_pct_token(leap_pct)} "
                       f"(about {LEAP_DELTA:.2f} delta).")
        return orders, " ".join(reasons)

    if state["short_calls"]:
        reasons.append("Trend is up and a short call is open. Wait for it to expire or be assigned.")
        return orders, " ".join(reasons)

    expiring = [leg for leg in longs if leg["expiry"] is not None
                and (date.fromisoformat(str(leg["expiry"])[:10]) - session).days < ROLL_DAYS]
    if expiring:
        for leg in expiring:
            order("leap-roll-out", "SEL", leg["qty"], "call", str(leg["expiry"]), leg["strike"])
            order("leap-roll-in", "BUY", leg["qty"], "call", LEAP_EXPIRY, _pct_token(leap_pct))
        reasons.append(f"The LEAP has under {ROLL_DAYS} days left. Roll it to a new {LEAP_EXPIRY} call.")
        return orders, " ".join(reasons)

    report = earnings_in_week(session, earnings)
    if report:
        reasons.append(f"NVDA reports on {report}. No short call this week; keep the LEAP.")
        return orders, " ".join(reasons)

    order("cc", "SHT", leaps, "call", SHORT_EXPIRY, _pct_token(short_pct))
    reasons.append(f"Trend is up and the LEAP is held. Write {leaps} weekly call(s) at {_pct_token(short_pct)} "
                   f"(about {SHORT_DELTA:.2f} delta).")
    return orders, " ".join(reasons)


def plan(closes: list[tuple[date, float]], book: object, now: datetime) -> tuple[list[dict], dict]:
    last = latest_session(now)
    # Drop any partial bar for a session still trading (manual run during market hours).
    clean = sorted((day, price) for day, price in closes if day <= last and math.isfinite(price) and price > 0)
    if len(clean) < 50 or len({day for day, _ in clean}) != len(clean):
        raise ValueError("Need at least 50 distinct, valid daily closes")
    if clean[-1][0] != last:
        raise ValueError(f"Latest LSEG price is stale: {clean[-1][0]}, expected {last}")
    prices = [price for _, price in clean]
    ma20, ma50, bullish = signal_from_closes(prices)
    history = []
    for i in range(max(49, len(clean) - CHART_SESSIONS), len(clean)):
        m20, m50, _ = signal_from_closes(prices[: i + 1])
        history.append({"d": clean[i][0].isoformat(), "c": round(prices[i], 2),
                        "m20": round(m20, 2), "m50": round(m50, 2)})
    session = next_session(now)
    state = book_state(book)
    iv, iv_note = latest_iv()
    orders, reason = pmcc_orders(state, bullish, clean[-1][1], session, iv)
    signal = {
        "strategy": "NVDA PMCC (LEAP + weekly calls) with a 20/50-day trend filter",
        "as_of": clean[-1][0].isoformat(),
        "for": session.isoformat(),
        "close": round(clean[-1][1], 2),
        "ma20": round(ma20, 4),
        "ma50": round(ma50, 4),
        "trend": "up" if bullish else "down",
        "book": state,
        "reason": reason,
        "iv": round(iv * 100, 2),
        "iv_note": iv_note,
        "strikes": {"leap": _pct_token(delta_to_pct(LEAP_DELTA, iv, LEAP_YEARS)),
                    "short": _pct_token(delta_to_pct(SHORT_DELTA, iv, SHORT_YEARS))},
        "earnings_dates": EARNINGS_DATES,
        "orders": orders,
        "history": history,
    }
    return orders, signal


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def main() -> None:
    now = datetime.now(ZoneInfo("UTC"))
    book_path = ROOT / "mkt" / "positions.json"
    book = json.loads(book_path.read_text()) if book_path.exists() else {}
    orders, signal = plan(fetch_closes(), book, now)
    # The assignment requests a root file; Sanji's published schema reads mkt/.
    write_json(ROOT / "open_orders.json", orders)
    write_json(ROOT / "mkt" / "open_orders.json", orders)
    write_json(ROOT / "gh-pages" / "helios" / "orders" / "signal.json", signal)
    print(f"NVDA {signal['as_of']} close={signal['close']} MA20={signal['ma20']} MA50={signal['ma50']} "
          f"trend={signal['trend']}; {len(orders)} order(s) for {signal['for']}: {signal['reason']}")


if __name__ == "__main__":
    main()
