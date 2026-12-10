#!/usr/bin/env python3
"""Bottom Formation Score — daily scorer for Bitcoin, Gold, Silver and Crude oil.

Each asset is scored out of 100 on seven signal groups with fixed weights:
  valuation 25 · momentum 20 · sentiment 15 · cycle 15 · capitulation 10 · demand 10 · reversal 5

Criteria are "auto" (computed from free public data on every run), "hybrid"
(live price compared with a level you keep in config/manual.yaml) or "manual"
(slow fundamentals you set in config/manual.yaml).

Writes:  bottom-score/data/latest.json   (full snapshot for the page)
         bottom-score/data/history.json  (one score row per UTC day)
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import statistics
import sys
import time
import traceback
from dataclasses import dataclass, field

import requests
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(ROOT, "config", "manual.yaml")
DATA_DIR = os.path.join(ROOT, "data")

CATS = [
    ("valuation", "Valuation", 25),
    ("momentum", "Technical momentum", 20),
    ("sentiment", "Sentiment & positioning", 15),
    ("cycle", "Cycle timing", 15),
    ("capitulation", "Capitulation & volume", 10),
    ("demand", "Institutional demand", 10),
    ("reversal", "Reversal confirmation", 5),
]
ZONES = [(80, "Strong bottom zone"), (65, "Bottom forming"), (50, "Early signs"), (0, "No bottom signal")]

UA = {"User-Agent": "Mozilla/5.0 (bottom-score; +https://luviausie.github.io/bottom-score/)"}
S = requests.Session()
S.headers.update(UA)

TODAY = dt.datetime.now(dt.timezone.utc).date()
# History rows are labelled by the date in Jakarta (WIB, UTC+7): the 05:17 WIB run is "today" for the reader.
RUN_DATE = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=7)).date()
DIAG: list[dict] = []


# --------------------------------------------------------------------------- data
@dataclass
class Bar:
    d: dt.date
    c: float
    h: float
    l: float


@dataclass
class Series:
    name: str
    bars: list[Bar] = field(default_factory=list)

    @property
    def closes(self):
        return [b.c for b in self.bars]

    @property
    def last(self):
        return self.bars[-1]


def _get(url, **kw):
    last = None
    for attempt in range(3):
        try:
            r = S.get(url, timeout=40, **kw)
            if r.status_code == 200:
                return r
            last = f"HTTP {r.status_code}: {r.text[:160]}"
        except Exception as e:  # noqa: BLE001
            last = repr(e)[:200]
        time.sleep(2 + attempt * 3)
    raise RuntimeError(last)


def diag(source, ok, **info):
    DIAG.append({"source": source, "ok": ok, **info})


def fetch_yahoo(symbol: str) -> Series:
    err = None
    for host in ("query1", "query2"):
        try:
            # range=max silently returns monthly bars, so ask for an explicit daily window
            r = _get(f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}",
                     params={"period1": int(dt.datetime(2007, 1, 1, tzinfo=dt.timezone.utc).timestamp()),
                             "period2": int(time.time()) + 86400, "interval": "1d", "includePrePost": "false"})
            res = r.json()["chart"]["result"][0]
            off = res.get("meta", {}).get("gmtoffset", 0) or 0
            q = res["indicators"]["quote"][0]
            by_day = {}
            for t, c, h, l in zip(res["timestamp"], q["close"], q["high"], q["low"]):
                if c is None:
                    continue
                d = dt.datetime.fromtimestamp(t + off, dt.timezone.utc).date()
                by_day[d] = Bar(d, float(c), float(h if h is not None else c), float(l if l is not None else c))
            s = Series(symbol, [by_day[d] for d in sorted(by_day)])
            if len(s.bars) < 300:
                raise RuntimeError(f"only {len(s.bars)} bars")
            diag(f"yahoo:{symbol}", True, rows=len(s.bars), latest=str(s.last.d), last_close=round(s.last.c, 4))
            return s
        except Exception as e:  # noqa: BLE001
            err = str(e)
    diag(f"yahoo:{symbol}", False, error=err)
    raise RuntimeError(err)


def fetch_coinmetrics():
    """BTC daily PriceUSD, CapMrktCurUSD and (if free) CapMVRVCur from Coin Metrics community API."""
    base = "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics"
    for metrics in ("PriceUSD,CapMrktCurUSD,CapMVRVCur", "PriceUSD,CapMrktCurUSD"):
        try:
            rows = []
            params = {"assets": "btc", "metrics": metrics, "frequency": "1d",
                      "start_time": "2010-07-18", "page_size": 10000}
            url = base
            while url:
                r = _get(url, params=params)
                j = r.json()
                rows += j.get("data", [])
                url = j.get("next_page_url")
                params = None
            out = []
            for x in rows:
                if not x.get("PriceUSD"):
                    continue
                out.append({
                    "d": dt.date.fromisoformat(x["time"][:10]),
                    "price": float(x["PriceUSD"]),
                    "mcap": float(x["CapMrktCurUSD"]) if x.get("CapMrktCurUSD") else None,
                    "mvrv": float(x["CapMVRVCur"]) if x.get("CapMVRVCur") else None,
                })
            diag("coinmetrics", True, metrics=metrics, rows=len(out), latest=str(out[-1]["d"]))
            return out
        except Exception as e:  # noqa: BLE001
            diag("coinmetrics", False, metrics=metrics, error=str(e)[:200])
    raise RuntimeError("coinmetrics unavailable")


def fetch_coinbase_spot():
    r = _get("https://api.coinbase.com/v2/prices/BTC-USD/spot")
    v = float(r.json()["data"]["amount"])
    diag("coinbase:BTC-USD", True, price=v)
    return v


def fetch_fng():
    r = _get("https://api.alternative.me/fng/", params={"limit": 1})
    x = r.json()["data"][0]
    v = int(x["value"])
    diag("alternative.me:fng", True, value=v, label=x.get("value_classification"))
    return v, x.get("value_classification", "")


def fetch_hl_funding():
    """Average BTC funding over the last 24h on Hyperliquid, as % per 8h."""
    start = int((time.time() - 86400) * 1000)
    r = S.post("https://api.hyperliquid.xyz/info", json={"type": "fundingHistory", "coin": "BTC", "startTime": start},
               timeout=40)
    r.raise_for_status()
    rates = [float(x["fundingRate"]) for x in r.json()]
    if not rates:
        raise RuntimeError("no funding rows")
    v = statistics.mean(rates) * 8 * 100  # hourly -> 8h, in percent
    diag("hyperliquid:funding", True, hours=len(rates), pct_8h=round(v, 5))
    return v


CFTC_URL = "https://publicreporting.cftc.gov/resource/72hh-3qpy.json"  # Disaggregated, futures only


def fetch_cftc(code: str, label: str):
    r = _get(CFTC_URL, params={
        "$select": "report_date_as_yyyy_mm_dd,open_interest_all,m_money_positions_long_all,m_money_positions_short_all",
        "$where": f"cftc_contract_market_code='{code}'",
        "$order": "report_date_as_yyyy_mm_dd DESC",
        "$limit": "1600",
    })
    rows = []
    for x in r.json():
        try:
            rows.append({
                "d": dt.date.fromisoformat(x["report_date_as_yyyy_mm_dd"][:10]),
                "oi": float(x["open_interest_all"]),
                "net": float(x["m_money_positions_long_all"]) - float(x["m_money_positions_short_all"]),
            })
        except (KeyError, ValueError, TypeError):
            continue
    rows.sort(key=lambda z: z["d"])
    if not rows:
        raise RuntimeError("no CFTC rows")
    diag(f"cftc:{label}", True, rows=len(rows), latest=str(rows[-1]["d"]), net=int(rows[-1]["net"]))
    return rows


def safe(fn, *a, source=None):
    try:
        return fn(*a)
    except Exception as e:  # noqa: BLE001
        if source and not any(x["source"].startswith(source) for x in DIAG):
            diag(source, False, error=str(e)[:200])
        return None


# --------------------------------------------------------------------- indicators
def sma(vals, n):
    return sum(vals[-n:]) / n if len(vals) >= n else None


def rsi(vals, n=14):
    """Wilder RSI, aligned with vals (None until enough data)."""
    out = [None] * len(vals)
    if len(vals) <= n:
        return out
    gains = losses = 0.0
    for i in range(1, n + 1):
        ch = vals[i] - vals[i - 1]
        gains += max(ch, 0)
        losses += max(-ch, 0)
    ag, al = gains / n, losses / n
    out[n] = 100 - 100 / (1 + ag / al) if al else 100.0
    for i in range(n + 1, len(vals)):
        ch = vals[i] - vals[i - 1]
        ag = (ag * (n - 1) + max(ch, 0)) / n
        al = (al * (n - 1) + max(-ch, 0)) / n
        out[i] = 100 - 100 / (1 + ag / al) if al else 100.0
    return out


def weekly(bars):
    """Last close of each ISO week (the current week uses the latest bar)."""
    wk = {}
    for b in bars:
        wk[b.d.isocalendar()[:2]] = b
    return [wk[k] for k in sorted(wk)]


def monthly(bars):
    """Per calendar month: (year, month, close, low)."""
    m = {}
    for b in bars:
        k = (b.d.year, b.d.month)
        if k not in m:
            m[k] = [b.c, b.l]
        m[k][0] = b.c
        m[k][1] = min(m[k][1], b.l)
    return [(k[0], k[1], v[0], v[1]) for k, v in sorted(m.items())]


def completed_month_returns(bars):
    ms = monthly(bars)
    if ms and (ms[-1][0], ms[-1][1]) == (TODAY.year, TODAY.month):
        ms = ms[:-1]
    rets = []
    for i in range(1, len(ms)):
        rets.append(((ms[i][0], ms[i][1]), ms[i][2] / ms[i - 1][2] - 1, ms[i][3]))
    return rets


def months_between(a: dt.date, b: dt.date):
    return (b - a).days / 30.44


def peak(bars, since=None):
    """Highest intraday high (how record highs are quoted). Returned as a Bar whose .c is that high."""
    pool = [b for b in bars if since is None or b.d >= since]
    b = max(pool, key=lambda b: b.h)
    return Bar(b.d, b.h, b.h, b.l)


def higher_low(bars, ref_peak: Bar):
    """Returns ('full'|'partial'|'none', reading). Uses closes after the reference peak."""
    after = [b for b in bars if b.d >= ref_peak.d]
    if len(after) < 5:
        return "none", "Too little data since the peak"
    iL = min(range(len(after)), key=lambda i: after[i].c)
    L = after[iL]
    cur = after[-1].c
    rest = after[iL + 1:]
    if len(rest) >= 3:
        iH = max(range(len(rest)), key=lambda i: rest[i].c)
        H = rest[iH]
        tail = rest[iH + 1:]
        if tail:
            M = min(tail, key=lambda b: b.c)
            if (H.c >= L.c * 1.10 and M.c >= L.c * 1.02 and M.c <= H.c * 0.95 and cur >= M.c * 1.05):
                return "full", f"Higher low at {fmt(M.c)} ({M.d:%b %d}) held above {fmt(L.c)}, price back up"
    up = cur / L.c - 1
    if up >= 0.10:
        return "partial", f"{pct(up)} above the {fmt(L.c)} low ({L.d:%b %d}); no confirmed higher low yet"
    return "none", f"{pct(up)} above the {fmt(L.c)} low ({L.d:%b %d}); no higher low yet"


def bullish_divergence(closes, rs, recent=8, back=40):
    """Lower low in price vs the prior swing low, with a higher RSI and the prior RSI oversold (≤35)."""
    n = len(closes)
    if n < back + 2:
        return None
    r_idx = range(n - recent, n)
    p_idx = range(n - back, n - recent)
    i1 = min(r_idx, key=lambda i: closes[i])
    i0 = min(p_idx, key=lambda i: closes[i])
    if rs[i1] is None or rs[i0] is None:
        return None
    ok = closes[i1] < closes[i0] and rs[i1] > rs[i0] and rs[i0] <= 35
    return ok, closes[i1], rs[i1], closes[i0], rs[i0]


def fmt(v):
    if v is None:
        return "—"
    if abs(v) >= 1000:
        return f"${v:,.0f}"
    return f"${v:,.2f}"


def pct(x, signed=True):
    s = f"{x * 100:+.0f}%" if signed else f"{x * 100:.0f}%"
    return s.replace("-", "−")


# ------------------------------------------------------------------------ scoring
@dataclass
class Crit:
    id: str
    cat: str
    text: str
    max: int
    kind: str  # auto | hybrid | manual
    source: str
    fn: object = None
    partial: int = 0
    input_key: str | None = None


def level_points(c: Crit, level):
    return {"full": c.max, "partial": c.partial, "none": 0}[level]


def manual_eval(manual, cid):
    m = (manual.get("items") or {}).get(cid)
    if not m:
        return None
    st = m.get("status", "no")
    if st is True:  # YAML reads bare yes/no as booleans
        st = "yes"
    elif st is False:
        st = "no"
    st = str(st).strip().lower()
    lvl = {"yes": "full", "partial": "partial", "no": "none"}.get(st, "none")
    return lvl, str(m.get("reading", "")), m.get("source"), str(m.get("as_of", "")) or None


def run_asset(asset, crits, ctx, manual):
    out = []
    for c in crits:
        lvl = reading = None
        src = c.source
        as_of = None
        if c.kind == "manual":
            r = manual_eval(manual, c.id)
            if r:
                lvl, reading, s2, as_of = r
                src = s2 or src
        else:
            try:
                r = c.fn(ctx)
                if r is not None:
                    lvl, reading = r
            except Exception as e:  # noqa: BLE001
                print(f"[warn] {c.id}: {e!r}", file=sys.stderr)
                traceback.print_exc()
            if lvl is None:  # no data this run → manual fallback if present
                r = manual_eval(manual, c.id)
                if r:
                    lvl, reading, s2, as_of = r
                    reading = f"{reading} (fallback: live data unavailable)"
                    src = s2 or src
                else:
                    lvl, reading = "none", "No data this run"
            if c.kind == "hybrid" and c.input_key:
                v = (manual.get("inputs") or {}).get(c.input_key) or {}
                as_of = str(v.get("as_of", "")) or None if isinstance(v, dict) else None
        if lvl not in ("full", "partial", "none"):
            lvl = "none"
        pts = level_points(c, lvl)
        out.append({
            "id": c.id, "cat": c.cat, "category": dict((k, l) for k, l, _ in CATS)[c.cat],
            "criterion": c.text, "reading": reading, "points": pts, "max": c.max,
            "status": {"full": "Yes", "partial": "Partial", "none": "Not yet"}[lvl],
            "kind": c.kind, "source": src, "as_of": as_of,
        })
    # integrity: category maxima must match the template
    for k, _, m in CATS:
        got = sum(x["max"] for x in out if x["cat"] == k)
        assert got == m, f"{asset}: {k} max {got} != {m}"
    return out


def inp(manual, key, default=None):
    v = (manual.get("inputs") or {}).get(key)
    if isinstance(v, dict):
        return v.get("value", default)
    return default if v is None else v


def main():
    manual = yaml.safe_load(open(CONFIG, encoding="utf-8")) or {}

    # ---------------------------------------------------------------- fetch all
    cm = safe(fetch_coinmetrics, source="coinmetrics")
    spot = safe(fetch_coinbase_spot, source="coinbase:BTC-USD")
    fng = safe(fetch_fng, source="alternative.me:fng")
    funding = safe(fetch_hl_funding, source="hyperliquid:funding")
    gold = safe(fetch_yahoo, "GC=F", source="yahoo:GC=F")
    silver = safe(fetch_yahoo, "SI=F", source="yahoo:SI=F")
    wti = safe(fetch_yahoo, "CL=F", source="yahoo:CL=F")
    brent = safe(fetch_yahoo, "BZ=F", source="yahoo:BZ=F")
    dxy = safe(fetch_yahoo, "DX-Y.NYB", source="yahoo:DX-Y.NYB")
    cot_gold = safe(fetch_cftc, "088691", "gold", source="cftc:gold")
    cot_silver = safe(fetch_cftc, "084691", "silver", source="cftc:silver")
    cot_wti = safe(fetch_cftc, "067651", "wti", source="cftc:wti")

    # ---------------------------------------------------------------- BTC series
    btc = None
    btc_extra = {}
    if cm:
        bars = [Bar(x["d"], x["price"], x["price"], x["price"]) for x in cm]
        if spot and bars[-1].d < TODAY:
            bars.append(Bar(TODAY, spot, spot, spot))
        elif spot:
            bars[-1] = Bar(TODAY, spot, spot, spot)
        btc = Series("BTC", bars)
        last_mv = next((x for x in reversed(cm) if x["mvrv"]), None)
        if last_mv:
            btc_extra["mvrv"] = last_mv["mvrv"]
            btc_extra["mvrv_date"] = last_mv["d"]
            btc_extra["realized"] = last_mv["price"] / last_mv["mvrv"]
            mc = [x["mcap"] for x in cm if x["mcap"]]
            sd = statistics.pstdev(mc)
            rc = last_mv["mcap"] / last_mv["mvrv"]
            btc_extra["z"] = (last_mv["mcap"] - rc) / sd if sd else None

    def dxy_fn(_):
        if not dxy:
            return None
        cl = dxy.closes
        hi = max(cl[-252:])
        off = cl[-1] / hi - 1
        s50 = sma(cl, 50)
        rd = f"DXY {cl[-1]:.2f}, " + f"{off * 100:.1f}%".replace("-", "−") + f" from its 52-week high ({hi:.2f}); 50-day {s50:.2f}"
        if cl[-1] < s50 and off <= -0.03:
            return "full", rd
        if off <= -0.015:
            return "partial", rd
        return "none", rd

    results = {}

    # ================================================================ BITCOIN
    def b_need():
        if not btc:
            raise RuntimeError("no BTC data")
        return btc

    def b_price():
        return b_need().last.c

    def b_ath():
        return peak(b_need().bars)

    def btc_mvrv(_):
        if "mvrv" not in btc_extra:
            return None
        v = btc_extra["mvrv"]
        rd = f"MVRV {v:.2f} on {btc_extra['mvrv_date']:%b %d}; realized price ≈ {fmt(btc_extra['realized'])}"
        return ("full" if v < 1 else "none"), rd

    def btc_z(_):
        z = btc_extra.get("z")
        if z is None:
            return None
        return ("full" if z <= 0 else "none"), "MVRV Z-score " + f"{z:+.2f}".replace("-", "−")

    def btc_lth(_):
        lth = inp(manual, "btc_lth_cost")
        p = b_price()
        rd = f"Price {fmt(p)} vs LTH cost {fmt(lth)} ({pct(p / lth - 1)})"
        if p <= lth:
            return "full", rd
        if p <= lth * 1.05:
            return "partial", rd
        return "none", rd

    def btc_sth(_):
        sth = inp(manual, "btc_sth_cost")
        v = b_price() / sth
        return ("full" if v <= 0.85 else "none"), f"STH cost {fmt(sth)} → STH MVRV ≈ {v:.2f}"

    def btc_wrsi(_):
        w = weekly(b_need().bars)
        r = rsi([b.c for b in w])
        last4 = [x for x in r[-4:] if x is not None]
        mn = min(last4)
        return ("full" if mn <= 30 else "none"), f"Lowest weekly RSI in 4 weeks: {mn:.0f}; now {r[-1]:.0f}"

    def btc_drsi(_):
        r = rsi(b_need().closes)
        last = [x for x in r[-30:] if x is not None]
        mn = min(last)
        return ("full" if mn <= 20 else "none"), f"Lowest daily RSI in 30 days: {mn:.0f}; now {r[-1]:.0f}"

    def btc_200w(_):
        w = [b.c for b in weekly(b_need().bars)]
        m = sma(w, 200)
        off = b_price() / m - 1
        return ("full" if off <= -0.25 else "none"), f"200-week MA {fmt(m)}; price {pct(off)}"

    def btc_fng(_):
        if not fng:
            return None
        return ("full" if fng[0] <= 10 else "none"), f"{fng[0]} ({fng[1]})"

    def btc_funding(_):
        if funding is None:
            return None
        return ("full" if funding <= 0.005 else "none"), "24h avg " + f"{funding:+.4f}".replace("-", "−") + "% per 8h (Hyperliquid)"

    def btc_ath_months(_):
        a = b_ath()
        m = months_between(a.d, TODAY)
        return ("full" if 11 <= m <= 15 else "none"), f"ATH {fmt(a.c)} on {a.d:%b %d %Y} → {m:.1f} months"

    def btc_dd(_):
        a = b_ath()
        lo = min(b.c for b in b_need().bars if b.d >= a.d)
        dd = lo / a.c - 1
        now = b_price() / a.c - 1
        return ("full" if dd <= -0.60 else "none"), f"{pct(dd)} at the cycle low; {pct(now)} now"

    def btc_halving(_):
        nh = dt.date.fromisoformat(str(inp(manual, "next_halving", "2028-04-15")))
        m = months_between(TODAY, nh)
        return ("full" if 15 <= m <= 18 else "none"), f"~{m:.0f} months to the next halving ({nh:%b %Y})"

    def btc_close_realized(_):
        if "realized" not in btc_extra:
            return None
        rp = btc_extra["realized"]
        p = b_price()
        return ("full" if p > rp else "none"), f"Price {fmt(p)} vs realized price {fmt(rp)}"

    def btc_hl(_):
        return higher_low(b_need().bars, b_ath())

    def btc_div(_):
        w = weekly(b_need().bars)
        cl = [b.c for b in w]
        r = bullish_divergence(cl, rsi(cl), recent=8, back=40)
        if r is None:
            return None
        ok, p1, r1, p0, r0 = r
        rd = (f"Weekly: low {fmt(p1)} (RSI {r1:.0f}) vs prior {fmt(p0)} (RSI {r0:.0f})")
        return ("full" if ok else "none"), rd

    BTC = [
        Crit("btc_mvrv", "valuation", "MVRV below 1 (price under realized price)", 8, "auto", "Coin Metrics", btc_mvrv),
        Crit("btc_mvrv_z", "valuation", "MVRV Z-score at or below 0", 6, "auto", "Coin Metrics", btc_z),
        Crit("btc_lth", "valuation", "Price at or below long-term-holder cost basis (half if within 5%)", 6, "hybrid",
             "Price: Coinbase · LTH cost: manual", btc_lth, partial=3, input_key="btc_lth_cost"),
        Crit("btc_sth_mvrv", "valuation", "Short-term-holder MVRV ≤ 0.85", 5, "hybrid", "Price: Coinbase · STH cost: manual", btc_sth, input_key="btc_sth_cost"),
        Crit("btc_wrsi", "momentum", "Weekly RSI ≤ 30 in the last 4 weeks", 7, "auto", "Coin Metrics", btc_wrsi),
        Crit("btc_drsi", "momentum", "Daily RSI ≤ 20 in the last 30 days", 5, "auto", "Coin Metrics", btc_drsi),
        Crit("btc_200w", "momentum", "Price ≥ 25% below the 200-week MA", 8, "auto", "Coin Metrics", btc_200w),
        Crit("btc_fng", "sentiment", "Crypto Fear & Greed ≤ 10", 8, "auto", "alternative.me", btc_fng),
        Crit("btc_funding", "sentiment", "Perp funding ≤ 0.005% per 8h (no crowded longs)", 4, "auto", "Hyperliquid", btc_funding),
        Crit("btc_oi", "sentiment", "Futures open interest ≤ 5% of market cap", 3, "manual", "CoinDesk"),
        Crit("btc_ath_months", "cycle", "11–15 months after the cycle all-time high", 8, "auto", "Coin Metrics", btc_ath_months),
        Crit("btc_drawdown", "cycle", "Drawdown from ATH ≥ 60%", 4, "auto", "Coin Metrics", btc_dd),
        Crit("btc_halving", "cycle", "15–18 months before the next halving", 3, "auto", "Halving schedule", btc_halving),
        Crit("btc_realized_loss", "capitulation", "Record daily realized losses", 4, "manual", "K33 Research"),
        Crit("btc_liquidations", "capitulation", "Liquidation flush ≥ $2B in a day", 3, "manual", "CoinGlass"),
        Crit("btc_unrealized", "capitulation", "Record unrealized loss across holders", 3, "manual", "Glassnode"),
        Crit("btc_etf_week", "demand", "Spot ETFs net buyers over the last week (half if inflows only resumed)", 4, "manual",
             "Farside", partial=2),
        Crit("btc_etf_month", "demand", "Spot ETF flows positive last month", 3, "manual", "Farside"),
        Crit("macro_fed_easing", "demand", "Fed easing (liquidity tailwind)", 3, "manual", "FOMC"),
        Crit("btc_close_realized", "reversal", "Daily close back above realized price", 2, "auto", "Coin Metrics", btc_close_realized),
        Crit("btc_higher_low", "reversal", "Higher low confirmed above the cycle low (half if ≥ 10% off the low)", 2, "auto",
             "Coin Metrics", btc_hl, partial=1),
        Crit("btc_divergence", "reversal", "Weekly RSI bullish divergence", 1, "auto", "Coin Metrics", btc_div),
    ]

    # ================================================================ METALS
    def metal_fns(ser: Series, label: str):
        def need():
            if not ser:
                raise RuntimeError(f"no {label} data")
            return ser

        def price():
            return need().last.c

        def ath():
            return peak(need().bars)

        def dd(th):
            def f(_):
                a = ath()
                v = price() / a.c - 1
                return ("full" if v <= th else "none"), f"ATH {fmt(a.c)} ({a.d:%b %d %Y}) → {pct(v)}"
            return f

        def w200(full, half):
            def f(_):
                m = sma([b.c for b in weekly(need().bars)], 200)
                v = price() / m - 1
                rd = f"200-week MA {fmt(m)}; price {pct(v)}"
                if v <= full:
                    return "full", rd
                if v <= half:
                    return "partial", rd
                return "none", rd
            return f

        def drsi(full, half=None):
            def f(_):
                r = rsi(need().closes)
                mn = min(x for x in r[-30:] if x is not None)
                rd = f"Lowest daily RSI in 30 days: {mn:.0f}; now {r[-1]:.0f}"
                if mn <= full:
                    return "full", rd
                if half is not None and mn <= half:
                    return "partial", rd
                return "none", rd
            return f

        def d200(full, half=None):
            def f(_):
                m = sma(need().closes, 200)
                v = price() / m - 1
                rd = f"200-day SMA {fmt(m)}; price {pct(v)}"
                if v <= full:
                    return "full", rd
                if half is not None and v <= half:
                    return "partial", rd
                return "none", rd
            return f

        def above_sma(n):
            def f(_):
                m = sma(need().closes, n)
                p = price()
                return ("full" if p > m else "none"), f"Price {fmt(p)} vs {n}-day SMA {fmt(m)}"
            return f

        def age(min_months):
            def f(_):
                a = ath()
                m = months_between(a.d, TODAY)
                return ("full" if m >= min_months else "none"), f"Peak {a.d:%b %d %Y} → {m:.1f} months"
            return f

        def hl(ref_window_days=None):
            def f(_):
                bars = need().bars
                ref = peak(bars, TODAY - dt.timedelta(days=ref_window_days)) if ref_window_days else ath()
                return higher_low(bars, ref)
            return f

        def div(_):
            cl = need().closes
            r = bullish_divergence(cl, rsi(cl), recent=20, back=90)
            if r is None:
                return None
            ok, p1, r1, p0, r0 = r
            return ("full" if ok else "none"), f"Daily: low {fmt(p1)} (RSI {r1:.0f}) vs prior {fmt(p0)} (RSI {r0:.0f})"

        return dict(need=need, price=price, ath=ath, dd=dd, w200=w200, drsi=drsi, d200=d200, above_sma=above_sma,
                    age=age, hl=hl, div=div)

    def cot_range(rows, years=3, th=0.10):
        def f(_):
            if not rows:
                return None
            cut = rows[-1]["d"] - dt.timedelta(days=365 * years)
            win = [r["net"] for r in rows if r["d"] >= cut]
            lo, hi = min(win), max(win)
            cur = rows[-1]["net"]
            pos = (cur - lo) / (hi - lo) if hi > lo else 0
            return ("full" if pos <= th else "none"), f"{cur:,.0f} net on {rows[-1]['d']:%b %d} = {pos * 100:.0f}% of its {years}-year range"
        return f

    def cot_short(rows):
        def f(_):
            if not rows:
                return None
            cur = rows[-1]["net"]
            word = "net short" if cur < 0 else "net long"
            return ("full" if cur < 0 else "none"), f"Managed money {word} {abs(cur):,.0f} contracts on {rows[-1]['d']:%b %d}"
        return f

    def cot_pctile(rows, th=0.05):
        """Percentile of managed-money net as a share of open interest, across all weeks on record."""
        def f(_):
            if not rows:
                return None
            vals = [r["net"] / r["oi"] for r in rows if r["oi"]]
            cur = vals[-1]
            p = sum(1 for x in vals if x < cur) / len(vals)
            return ("full" if p <= th else "none"), (f"Net {cur * 100:+.1f}% of OI: lower than {100 - p * 100:.0f}% "
                                                      f"of {len(vals):,} weeks since {rows[0]['d']:%Y}").replace("+-", "−").replace("-", "−")
        return f

    def spring(ser, level_fn, label):
        def f(_):
            if not ser:
                return None
            lvl = level_fn()
            recent = [b for b in ser.bars if b.d >= TODAY - dt.timedelta(days=60)]
            lo = min(recent, key=lambda b: b.l)
            p = ser.last.c
            rd = f"60-day low {fmt(lo.l)} ({lo.d:%b %d}) vs {label} {fmt(lvl)}; price {fmt(p)}"
            return ("full" if lo.l < lvl < p else "none"), rd
        return f

    def consec_monthly_losses(ser, n):
        def f(_):
            if not ser:
                return None
            rets = completed_month_returns(ser.bars)
            k = 0
            for _m, r, _lo in reversed(rets):
                if r < 0:
                    k += 1
                else:
                    break
            last = rets[-1]
            rd = f"{k} straight monthly losses; last month {pct(last[1])}"
            return ("full" if k >= n else "none"), rd
        return f

    # ---- GOLD
    G = metal_fns(gold, "gold")

    def gold_fib(_):
        a = G["ath"]()
        start = float(inp(manual, "gold_bull_start", 1046))
        lvl = a.c - 0.382 * (a.c - start)
        p = G["price"]()
        return ("full" if p < lvl else "none"), f"38.2% retracement {fmt(lvl)}; price {fmt(p)}"

    gold_support_lvl = lambda: float(inp(manual, "gold_support", 3500))  # noqa: E731

    GOLD = [
        Crit("gold_dd", "valuation", "Drawdown ≥ 30% from all-time high", 8, "auto", "Yahoo (COMEX futures)", G["dd"](-0.30)),
        Crit("gold_fib", "valuation", "Below the 38.2% retracement of the 2015–2026 bull", 7, "auto", "Yahoo", gold_fib),
        Crit("gold_200w", "valuation", "Within 10% of the 200-week MA (half if within 20%)", 6, "auto", "Yahoo",
             G["w200"](0.10, 0.20), partial=3),
        Crit("gold_support", "valuation", "Major support broke intraday, then was reclaimed", 4, "hybrid",
             "Yahoo · level: manual", spring(gold, gold_support_lvl, "support"), input_key="gold_support"),
        Crit("gold_drsi", "momentum", "Daily RSI ≤ 30 in the last 30 days", 7, "auto", "Yahoo", G["drsi"](30)),
        Crit("gold_200d", "momentum", "Price ≥ 15% below the 200-day SMA (partial if 10–15%)", 7, "auto", "Yahoo",
             G["d200"](-0.15, -0.10), partial=3),
        Crit("gold_months", "momentum", "At least 3 straight monthly losses", 6, "auto", "Yahoo", consec_monthly_losses(gold, 3)),
        Crit("gold_cot_range", "sentiment", "Managed-money net long in the bottom 10% of its 3-year range", 8, "auto", "CFTC",
             cot_range(cot_gold, 3, 0.10)),
        Crit("gold_cot_short", "sentiment", "Managed money flipped net short", 7, "auto", "CFTC", cot_short(cot_gold)),
        Crit("macro_fed_easing", "cycle", "Fed easing cycle under way", 7, "manual", "FOMC"),
        Crit("gold_age", "cycle", "Correction at least 9 months old", 4, "auto", "Yahoo", G["age"](9)),
        Crit("gold_dxy", "cycle", "US dollar rolling over (half if ≥ 1.5% off its high)", 4, "auto", "Yahoo (DXY)", dxy_fn, partial=2),
        Crit("gold_volume_drop", "capitulation", "Heavy-volume monthly drop", 4, "manual", "World Gold Council"),
        Crit("gold_spring", "capitulation", "Failed breakdown at major support", 4, "hybrid", "Yahoo · level: manual",
             spring(gold, gold_support_lvl, "support"), input_key="gold_support"),
        Crit("gold_etf_capitulation", "capitulation", "ETF capitulation (large, multi-week outflows)", 2, "manual", "World Gold Council"),
        Crit("gold_cb", "demand", "Central-bank buying above the 5-year average", 4, "manual", "World Gold Council"),
        Crit("gold_pboc", "demand", "China's central bank still buying", 2, "manual", "PBOC"),
        Crit("gold_etf_flows", "demand", "Gold ETF flows positive last month", 4, "manual", "World Gold Council"),
        Crit("gold_50d", "reversal", "Reclaim the 50-day SMA", 2, "auto", "Yahoo", G["above_sma"](50)),
        Crit("gold_higher_low", "reversal", "Higher low confirmed above the correction low (half if ≥ 10% off the low)", 2,
             "auto", "Yahoo", G["hl"](), partial=1),
        Crit("gold_divergence", "reversal", "Daily RSI bullish divergence", 1, "auto", "Yahoo", G["div"]),
    ]

    # ---- SILVER
    SV = metal_fns(silver, "silver")

    def gsr(th):
        def f(_):
            if not (gold and silver):
                return None
            v = gold.last.c / silver.last.c
            return ("full" if v >= th else "none"), f"Gold/silver ratio {v:.1f}"
        return f

    def six_month(_):
        bars = SV["need"]().bars
        ref = next((b for b in reversed(bars) if b.d <= TODAY - dt.timedelta(days=182)), bars[0])
        v = bars[-1].c / ref.c - 1
        return ("full" if v <= -0.30 else "none"), f"{fmt(ref.c)} ({ref.d:%b %d}) → {fmt(bars[-1].c)} = {pct(v)}"

    def month_drop_new_low(_):
        bars = SV["need"]().bars
        rets = completed_month_returns(bars)
        (y, m), r, lo = rets[-1]
        a = SV["ath"]()
        prior = [b.l for b in bars if a.d <= b.d < dt.date(y, m, 1)]
        new_low = not prior or lo < min(prior)
        rd = f"{dt.date(y, m, 1):%b %Y}: {pct(r)}, low {fmt(lo)}{' (new low since the peak)' if new_low else ''}"
        return ("full" if r <= -0.10 and new_low else "none"), rd

    def silver_w200():
        return sma([b.c for b in weekly(SV["need"]().bars)], 200)

    SILVER = [
        Crit("silver_dd", "valuation", "Drawdown ≥ 50% from all-time high", 7, "auto", "Yahoo (COMEX futures)", SV["dd"](-0.50)),
        Crit("silver_200w", "valuation", "Within 10% of the 200-week SMA (partial if within 20%)", 7, "auto", "Yahoo",
             SV["w200"](0.10, 0.20), partial=3),
        Crit("silver_gsr80", "valuation", "Gold/silver ratio ≥ 80 (silver cheap vs gold)", 7, "auto", "Yahoo", gsr(80)),
        Crit("silver_gsr90", "valuation", "Gold/silver ratio ≥ 90 (extreme)", 4, "auto", "Yahoo", gsr(90)),
        Crit("silver_drsi", "momentum", "Daily RSI ≤ 30 in the last 30 days", 7, "auto", "Yahoo", SV["drsi"](30)),
        Crit("silver_200d", "momentum", "Price ≥ 25% below the 200-day SMA", 7, "auto", "Yahoo", SV["d200"](-0.25)),
        Crit("silver_6m", "momentum", "Six-month decline ≥ 30%", 6, "auto", "Yahoo", six_month),
        Crit("silver_cot_short", "sentiment", "Managed money flipped net short", 8, "auto", "CFTC", cot_short(cot_silver)),
        Crit("silver_cot_pctile", "sentiment", "Positioning in the bottom 5% of weeks on record", 7, "auto", "CFTC",
             cot_pctile(cot_silver, 0.05)),
        Crit("macro_fed_easing", "cycle", "Fed easing cycle under way", 7, "manual", "FOMC"),
        Crit("silver_age", "cycle", "Correction at least 9 months old", 4, "auto", "Yahoo", SV["age"](9)),
        Crit("silver_dxy", "cycle", "US dollar rolling over (half if ≥ 1.5% off its high)", 4, "auto", "Yahoo (DXY)", dxy_fn, partial=2),
        Crit("silver_month_drop", "capitulation", "Monthly drop ≥ 10% into a new low", 3, "auto", "Yahoo", month_drop_new_low),
        Crit("silver_spring", "capitulation", "Undercut the 200-week SMA, then reclaimed it", 4, "auto", "Yahoo",
             spring(silver, silver_w200, "200-week SMA")),
        Crit("silver_etf_liquidation", "capitulation", "ETF liquidation (partial if modest)", 3, "manual", "Silver Institute", partial=1),
        Crit("silver_deficit", "demand", "Market still in supply deficit", 3, "manual", "Silver Institute"),
        Crit("silver_industrial", "demand", "Industrial demand growing", 4, "manual", "Silver Institute"),
        Crit("silver_etf_holdings", "demand", "Silver ETF holdings rising", 3, "manual", "SMM"),
        Crit("silver_50d", "reversal", "Reclaim the 50-day SMA", 2, "auto", "Yahoo", SV["above_sma"](50)),
        Crit("silver_higher_low", "reversal", "Higher low confirmed above the correction low (half if ≥ 10% off the low)", 2,
             "auto", "Yahoo", SV["hl"](), partial=1),
        Crit("silver_divergence", "reversal", "Daily RSI bullish divergence", 1, "auto", "Yahoo", SV["div"]),
    ]

    # ================================================================ OIL
    W = metal_fns(wti, "WTI")

    def oil_breakeven(_):
        be = float(inp(manual, "oil_breakeven", 66))
        p = W["price"]()
        return ("full" if p <= be else "none"), f"WTI {fmt(p)} vs new-well breakeven {fmt(be)} ({pct(p / be - 1)})"

    def brent_dd(_):
        if not brent:
            return None
        hi = peak(brent.bars, TODAY - dt.timedelta(days=365))
        v = brent.last.c / hi.c - 1
        rd = f"Brent 52-week high {fmt(hi.c)} ({hi.d:%b %d}) → {fmt(brent.last.c)} = {pct(v)}"
        if v <= -0.35:
            return "full", rd
        if v <= -0.25:
            return "partial", rd
        return "none", rd

    def brent_consensus(_):
        if not brent:
            return None
        cons = float(inp(manual, "brent_consensus_2027", 85))
        p = brent.last.c
        return ("full" if p <= cons else "none"), f"Brent {fmt(p)} vs 2027 consensus {fmt(cons)}"

    def oil_month(_):
        rets = completed_month_returns(W["need"]().bars)
        (y, m), r, _lo = rets[-1]
        return ("full" if r <= -0.15 else "none"), f"{dt.date(y, m, 1):%b %Y}: WTI {pct(r)}"

    def wti_cot_oi(_):
        if not cot_wti:
            return None
        x = cot_wti[-1]
        v = x["net"] / x["oi"]
        return ("full" if v <= 0.02 else "none"), f"{x['net']:,.0f} net = {v * 100:.1f}% of OI on {x['d']:%b %d}"

    def wti_liquidation(_):
        if not cot_wti:
            return None
        cut = cot_wti[-1]["d"] - dt.timedelta(weeks=26)
        win = [r for r in cot_wti if r["d"] >= cut]
        mx = max(win, key=lambda r: r["net"])
        cur = cot_wti[-1]["net"]
        if mx["net"] <= 0:
            return "none", "No speculative long to liquidate in the last 26 weeks"
        v = cur / mx["net"] - 1
        return ("full" if v <= -0.75 else "none"), f"Net long {pct(v)} since {mx['d']:%b %d} ({mx['net']:,.0f} → {cur:,.0f})"

    OIL = [
        Crit("oil_breakeven", "valuation", "WTI at or below US shale new-well breakeven", 10, "hybrid",
             "Yahoo · breakeven: Dallas Fed (manual)", oil_breakeven, input_key="oil_breakeven"),
        Crit("oil_drawdown", "valuation", "Brent ≥ 35% below its 52-week high (partial if ≥ 25%)", 8, "auto", "Yahoo", brent_dd,
             partial=4),
        Crit("oil_consensus", "valuation", "Brent at or below 2027 consensus forecasts", 7, "hybrid", "Yahoo · consensus: manual",
             brent_consensus, input_key="brent_consensus_2027"),
        Crit("oil_drsi", "momentum", "Daily RSI ≤ 30 in the last 30 days (partial if ≤ 35)", 7, "auto", "Yahoo", W["drsi"](30, 35),
             partial=3),
        Crit("oil_month", "momentum", "Monthly drop ≥ 15%", 7, "auto", "Yahoo", oil_month),
        Crit("oil_200d", "momentum", "Price ≥ 10% below the 200-day SMA (partial if ≥ 5%)", 6, "auto", "Yahoo",
             W["d200"](-0.10, -0.05), partial=2),
        Crit("oil_cot_oi", "sentiment", "WTI managed-money net long ≤ 2% of open interest", 8, "auto", "CFTC", wti_cot_oi),
        Crit("oil_brent_cot", "sentiment", "Brent managed money near a multi-month low (partial if just off it)", 7, "manual",
             "ICE via Bloomberg", partial=2),
        Crit("oil_opec", "cycle", "OPEC+ cutting supply (partial if holding)", 5, "manual", "OPEC+", partial=2),
        Crit("oil_balance", "cycle", "Balance moving toward deficit", 6, "manual", "IEA"),
        Crit("oil_forecasts", "cycle", "Forecasts at or above spot", 4, "manual", "EIA, banks"),
        Crit("oil_liquidation", "capitulation", "Speculative long liquidation ≥ 75% (26 weeks)", 5, "auto", "CFTC", wti_liquidation),
        Crit("oil_washout", "capitulation", "Washout low (volume spike or failed breakdown)", 5, "manual", "Price action"),
        Crit("oil_demand", "demand", "Demand growth ≥ 1.5 mb/d next year", 3, "manual", "IEA"),
        Crit("oil_inventories", "demand", "Inventories drawing (partial if only Cushing is low)", 4, "manual", "EIA", partial=1),
        Crit("oil_china", "demand", "China buying again", 3, "manual", "Reuters"),
        Crit("oil_200d_reclaim", "reversal", "Reclaim the 200-day SMA", 2, "auto", "Yahoo", W["above_sma"](200)),
        Crit("oil_higher_low", "reversal", "Higher low above the low since the 6-month high (half if ≥ 10% off it)", 2, "auto",
             "Yahoo", W["hl"](183), partial=1),
        Crit("oil_divergence", "reversal", "Daily RSI bullish divergence", 1, "auto", "Yahoo", W["div"]),
    ]

    # ================================================================ assemble
    assets_meta = manual.get("assets") or {}
    specs = [
        ("BTC", "Bitcoin", "BTC/USD", BTC, btc, lambda: peak(btc.bars) if btc else None),
        ("Gold", "Gold", "gold, $/oz", GOLD, gold, lambda: peak(gold.bars) if gold else None),
        ("Silver", "Silver", "silver, $/oz", SILVER, silver, lambda: peak(silver.bars) if silver else None),
        ("Oil", "Crude oil", "WTI, $/bbl", OIL, wti, lambda: peak(brent.bars, TODAY - dt.timedelta(days=365)) if brent else None),
    ]
    assets = []
    for key, name, unit, crits, ser, pk in specs:
        crit_rows = run_asset(key, crits, None, manual)
        score = sum(c["points"] for c in crit_rows)
        cats = [{"cat": k, "label": l, "points": sum(c["points"] for c in crit_rows if c["cat"] == k), "max": m}
                for k, l, m in CATS]
        p = pk()
        ref_price = (brent.last.c if key == "Oil" and brent else (ser.last.c if ser else None))
        meta = assets_meta.get(key) or {}
        assets.append({
            "asset": key, "name": name, "unit": unit,
            "price": round(ser.last.c, 4) if ser else None,
            "price_date": str(ser.last.d) if ser else None,
            "peak": round(p.c, 4) if p else None, "peak_date": str(p.d) if p else None,
            "peak_label": "Brent 52-week high" if key == "Oil" else "All-time high",
            "from_peak_pct": round((ref_price / p.c - 1) * 100, 1) if (p and ref_price) else None,
            "score": score,
            "zone": next(l for t, l in ZONES if score >= t),
            "categories": cats,
            "criteria": crit_rows,
            "bottom_zone": meta.get("bottom_zone"), "confirm": meta.get("confirm"),
            "notes_as_of": str(meta.get("as_of", "")) or None,
        })

    os.makedirs(DATA_DIR, exist_ok=True)
    latest = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "date": str(RUN_DATE),
        "zones": [{"min": t, "label": l} for t, l in ZONES],
        "categories": [{"cat": k, "label": l, "max": m} for k, l, m in CATS],
        "assets": assets,
        "diagnostics": DIAG,
    }
    with open(os.path.join(DATA_DIR, "latest.json"), "w", encoding="utf-8") as f:
        json.dump(latest, f, ensure_ascii=False, indent=1)

    hpath = os.path.join(DATA_DIR, "history.json")
    hist = []
    if os.path.exists(hpath):
        try:
            hist = json.load(open(hpath, encoding="utf-8"))
        except json.JSONDecodeError:
            hist = []
    row = {"date": str(RUN_DATE)}
    for a in assets:
        row[a["asset"]] = a["score"]
        row[a["asset"] + "_cats"] = {c["cat"]: c["points"] for c in a["categories"]}
    hist = [h for h in hist if h.get("date") != row["date"]] + [row]
    hist.sort(key=lambda h: h["date"])
    with open(hpath, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, indent=1)

    for a in assets:
        print(f"{a['asset']:7s} {a['score']:3d}  " + "  ".join(f"{c['cat'][:4]} {c['points']}/{c['max']}" for c in a["categories"]))
    bad = [d for d in DIAG if not d["ok"]]
    for d in bad:
        print("DATA SOURCE FAILED:", d, file=sys.stderr)


if __name__ == "__main__":
    main()
