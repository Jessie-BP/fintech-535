#!/usr/bin/env python3
"""NVDA volatility risk premium tracker: 30-day ATM implied vol vs. realized vol.

Thesis: NVDA options usually price more volatility than the stock then delivers,
so a disciplined option seller earns the gap; the gap shrinks or flips in
downtrends, which is why the wheel pauses when the 20-day mean is below the 50.

Implied vol: each session, take the monthly NVDA expiry closest to 30 calendar
days out (14-70 DTE), the two $5 strikes that bracket the close, and average the
call and put TR.IMPLIEDVOLATILITY at each. Interpolate linearly to the close.
Expired contracts use LSEG's ^<month><yy> suffix, so history can be rebuilt.

Realized vol: annualized standard deviation of daily log returns.
  rv    = trailing 21 sessions (known today)
  rvf   = the 5 sessions after the day, the life of a 5DTE+ wheel option;
          iv - rvf is the premium a seller earned on that day's quote
  rvf21 = the 21 sessions after the day, the 30-day option's own horizon
          (kept for comparison; 2026 looks worse on this window)

Writes gh-pages/helios/thesis/vrp.json. Nightly runs refresh the last few weeks
and keep older rows; --start rebuilds from that date.

    python scripts/nvda_vrp.py                    # nightly incremental update
    python scripts/nvda_vrp.py --start 2025-01-02 # full rebuild
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import statistics
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "gh-pages" / "helios" / "thesis" / "vrp.json"
ROOT_SYMBOL = "NVDA"
STRIKE_STEP = 5.0
TARGET_DTE = 30
MIN_DTE, MAX_DTE = 14, 70
RV_WINDOW = 21     # trailing realized vol
RV_FWD = 5         # forward realized vol: the wheel holds each option about 5 sessions
REFRESH_DAYS = 21  # nightly: recompute implied vol for the last N calendar days
PASSES = 4         # LSEG drops requests at random; re-ask for sessions still missing

_spec = importlib.util.spec_from_file_location("nvda_orders", Path(__file__).with_name("nvda_orders.py"))
orders = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(orders)


# ---------- contracts ----------

def monthly_expiries(start: date, end: date) -> list[date]:
    """Third-Friday monthly expiries, moved to Thursday when Friday is an exchange holiday."""
    import pandas_market_calendars as mcal

    sessions = set(mcal.get_calendar("NASDAQ").valid_days(start - timedelta(days=40), end + timedelta(days=120)).date)
    out = []
    y, m = start.year, start.month
    while date(y, m, 1) <= end + timedelta(days=MAX_DTE + 31):
        first = date(y, m, 1)
        friday = first + timedelta(days=(4 - first.weekday()) % 7 + 14)
        out.append(friday if friday in sessions else friday - timedelta(days=1))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def opra_ric(expiry: date, strike: float, right: str, today: date) -> str:
    """LSEG OPRA RIC, same rule as the course's options_seeder.construct_opra_ric."""
    letter = chr(ord("A" if right == "C" else "M") + expiry.month - 1)
    ric = f"{ROOT_SYMBOL}{letter}{expiry.day:02d}{expiry.year % 100:02d}{int(round(strike * 100)):05d}.U"
    if expiry < today:
        ric += f"^{chr(ord('A') + expiry.month - 1)}{expiry.year % 100:02d}"
    return ric


def pick_expiry(day: date, expiries: list[date]) -> date | None:
    live = [e for e in expiries if MIN_DTE <= (e - day).days <= MAX_DTE]
    return min(live, key=lambda e: abs((e - day).days - TARGET_DTE)) if live else None


def bracket(spot: float) -> tuple[float, float]:
    low = math.floor(spot / STRIKE_STEP) * STRIKE_STEP
    return low, low + STRIKE_STEP


# ---------- LSEG ----------

def open_session():
    import lseg.data as ld

    ld.get_config()["http.request-timeout"] = 120
    session = ld.session.platform.Definition(
        app_key=orders.credential("app_key"),
        grant=ld.session.platform.GrantPassword(
            username=orders.credential("username"), password=orders.credential("password")
        ),
        signon_control=True,
    ).get_session()
    session.open()
    ld.session.set_default(session)
    return ld


def retry(fn, tries=3):
    for k in range(tries):
        try:
            return fn()
        except Exception as exc:  # LSEG times out now and then
            if k == tries - 1:
                raise
            print(f"  retry after: {str(exc)[:100]}")
            time.sleep(5 * (k + 1))


def fetch_closes(ld, start: date, end: date) -> list[tuple[date, float]]:
    import pandas as pd

    frame = retry(lambda: ld.get_history(universe=orders.RIC, fields=["TRDPRC_1"], interval="daily",
                                         start=start.isoformat(), end=(end + timedelta(days=1)).isoformat()))
    series = pd.to_numeric(frame["TRDPRC_1"], errors="coerce").dropna()
    return sorted({(pd.Timestamp(i).date(), float(v)) for i, v in series.items()})


def fetch_iv(ld, rics: list[str], start: date, end: date) -> dict[tuple[str, date], float]:
    """{(ric, day): implied vol in %} for whatever contracts LSEG resolves."""
    import pandas as pd

    def one(batch):
        frame = ld.get_data(batch, ["TR.IMPLIEDVOLATILITY.date", "TR.IMPLIEDVOLATILITY"],
                            {"SDate": start.isoformat(), "EDate": end.isoformat(), "Frq": "D"})
        out = {}
        for _, row in frame.iterrows():
            iv = pd.to_numeric(row.iloc[2], errors="coerce")
            when = pd.to_datetime(row.iloc[1], errors="coerce")
            if pd.notna(iv) and pd.notna(when) and 5 < iv < 300:
                out[(row.iloc[0], when.date())] = float(iv)
        if not out:  # LSEG sometimes answers with an all-empty frame instead of an error
            raise RuntimeError("empty implied-vol frame")
        return out

    try:
        return retry(lambda: one(rics))
    except Exception as exc:  # one unresolvable RIC can sink the batch; go one by one
        print(f"  batch failed ({str(exc)[:80]}); per-contract")
        out = {}
        for ric in rics:
            try:
                out.update(retry(lambda: one([ric]), tries=2))
            except Exception:
                print(f"  no data: {ric}")
        return out


# ---------- series ----------

def atm_iv(day: date, spot: float, expiry: date, ivs: dict, today: date) -> float | None:
    """Call/put average at each bracketing strike, interpolated to the close."""
    points = []
    for k in bracket(spot):
        vals = [ivs.get((opra_ric(expiry, k, r, today), day)) for r in ("C", "P")]
        vals = [v for v in vals if v is not None]
        if vals:
            points.append((k, sum(vals) / len(vals)))
    if not points:
        return None
    if len(points) == 1:
        return points[0][1]
    (k0, v0), (k1, v1) = points
    return v0 + (v1 - v0) * (spot - k0) / (k1 - k0)


def implied_series(ld, closes: list[tuple[date, float]], start: date, today: date) -> dict[date, dict]:
    days = [(d, c) for d, c in closes if d >= start]
    expiries = monthly_expiries(start, days[-1][0])
    plan: dict[date, list[tuple[date, float]]] = {}
    for d, c in days:
        e = pick_expiry(d, expiries)
        if e:
            plan.setdefault(e, []).append((d, c))
    out = {}
    ivs: dict = {}
    for attempt in range(PASSES):
        todo = {e: [(d, c) for d, c in rows if d not in out] for e, rows in plan.items()}
        todo = {e: rows for e, rows in todo.items() if rows}
        if not todo:
            break
        if attempt:
            print(f"pass {attempt + 1}: {sum(map(len, todo.values()))} sessions still missing")
            time.sleep(10)
        for e, rows in sorted(todo.items()):
            strikes = sorted({k for _, c in rows for k in bracket(c)})
            rics = [opra_ric(e, k, r, today) for k in strikes for r in ("C", "P")]
            print(f"expiry {e}: {len(rows)} sessions, {len(rics)} contracts")
            ivs.update(fetch_iv(ld, rics, rows[0][0], rows[-1][0]))
            for d, c in rows:
                iv = atm_iv(d, c, e, ivs, today)
                if iv is not None:
                    out[d] = {"iv": round(iv, 2), "exp": e.isoformat()}
    return out


def realized(closes: list[tuple[date, float]]) -> dict[date, dict]:
    px = [c for _, c in closes]
    rets = [math.log(px[i] / px[i - 1]) for i in range(1, len(px))]  # rets[i-1] is day i's return

    def vol(window, n):
        return round(statistics.stdev(window) * math.sqrt(252) * 100, 2) if len(window) == n else None

    out = {}
    for i, (d, _) in enumerate(closes):
        out[d] = {"rv": vol(rets[i - RV_WINDOW:i], RV_WINDOW) if i >= RV_WINDOW else None,
                  "rvf": vol(rets[i:i + RV_FWD], RV_FWD),
                  "rvf21": vol(rets[i:i + RV_WINDOW], RV_WINDOW)}
    return out


def summarize(rows: list[dict], key: str = "rvf") -> dict:
    done = [r for r in rows if r.get("iv") is not None and r.get(key) is not None]

    def block(rs):
        if not rs:
            return {"n": 0}
        spread = [r["iv"] - r[key] for r in rs]
        return {"n": len(rs), "mean_spread": round(statistics.mean(spread), 2),
                "median_spread": round(statistics.median(spread), 2),
                "hit_rate": round(sum(s > 0 for s in spread) / len(spread), 3),
                "mean_iv": round(statistics.mean(r["iv"] for r in rs), 2),
                "mean_rv": round(statistics.mean(r[key] for r in rs), 2)}

    last = next((r for r in reversed(rows) if r.get("iv") is not None), {})
    recent = done[-60:]
    return {
        "all": block(done),
        "trend_up": block([r for r in done if r.get("trend") == "up"]),
        "trend_down": block([r for r in done if r.get("trend") == "down"]),
        "last_60": block(recent),
        "latest": {k: last.get(k) for k in ("d", "c", "iv", "rv", "trend")},
        "latest_resolved": done[-1]["d"] if done else None,
    }


def build(start: date | None) -> dict:
    now = datetime.now(ZoneInfo("UTC"))
    today = now.astimezone(ZoneInfo("America/New_York")).date()
    last_session = orders.latest_session(now)
    old = json.loads(OUT.read_text()) if OUT.exists() and start is None else None
    first = start or date.fromisoformat(old["series"][0]["d"])
    refresh_from = first if old is None else last_session - timedelta(days=REFRESH_DAYS)

    ld = open_session()
    try:
        # 80 extra calendar days: 50 sessions for the trend filter, 21 for trailing vol.
        closes = [(d, c) for d, c in fetch_closes(ld, first - timedelta(days=80), today) if d <= last_session]
        iv_new = implied_series(ld, closes, refresh_from, today)
    finally:
        ld.close_session()

    iv = {date.fromisoformat(r["d"]): {"iv": r["iv"], "exp": r.get("exp")}
          for r in (old or {}).get("series", []) if r.get("iv") is not None and date.fromisoformat(r["d"]) < refresh_from}
    iv.update(iv_new)
    rv = realized(closes)
    prices = [c for _, c in closes]
    rows = []
    for i, (d, c) in enumerate(closes):
        if d < first:
            continue
        trend = None
        if i >= 49:
            trend = "up" if orders.signal_from_closes(prices[: i + 1])[2] else "down"
        rows.append({"d": d.isoformat(), "c": round(c, 2), **iv.get(d, {"iv": None}), **rv[d], "trend": trend})
    if not any(r["iv"] is not None for r in rows[-5:]):
        raise RuntimeError("No implied vol for the last five sessions; LSEG option data missing")
    return {
        "as_of": rows[-1]["d"],
        "method": {
            "iv": f"30-day ATM implied vol: monthly expiry nearest {TARGET_DTE} DTE ({MIN_DTE}-{MAX_DTE}), "
                  "call/put TR.IMPLIEDVOLATILITY averaged at the two $5 strikes around the close, "
                  "interpolated to the close",
            "rv": f"realized vol of daily log returns, annualized: rv trailing {RV_WINDOW} sessions, "
                  f"rvf next {RV_FWD} sessions (the wheel's holding period), rvf21 next {RV_WINDOW}",
            "caveat": "The 5-session forward window was chosen after seeing that the 21-session window "
                      "was negative in 2026's uptrend; it matches the 5DTE+ holding period but is a "
                      "post-hoc choice. 30-day IV is compared with a shorter realized window.",
            "trend": "20-day mean close above 50-day mean = up (the wheel's filter)",
            "source": "LSEG NVDA.O TRDPRC_1 and OPRA option RICs",
        },
        "summary": summarize(rows),
        "summary_21d": summarize(rows, "rvf21"),
        "series": rows,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=date.fromisoformat, help="rebuild from this date")
    args = ap.parse_args()
    data = build(args.start)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, separators=(",", ":")) + "\n")
    s = data["summary"]
    print(f"as of {data['as_of']}: latest {s['latest']}")
    for k in ("all", "trend_up", "trend_down", "last_60"):
        print(f"  {k:10} {s[k]}")


if __name__ == "__main__":
    main()
