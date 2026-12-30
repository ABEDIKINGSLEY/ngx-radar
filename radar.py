"""
NGX Radar by Abedi Kingsley
Records NGX prices every trading day, works out trends, 52-week ranges and technical setups,
sends a private Telegram summary after the close and publishes an educational dashboard.

Modes (python radar.py <mode>):
  check     test the connections and show how much history is stored
  seed      one-off: try to load up to 5 years of past prices (needs the API's history endpoint)
  daily     after the close: record today's prices, analyse, update the dashboard, send Telegram
  backtest  test the built-in rules on the stored history (after fees) and send the results
  report    analyse and send Telegram again without recording new prices

Education and research only. Not investment advice.
"""

# ======================================================================== settings you can change
BRAND = "NGX Radar"
SITE_URL = "https://abedikingsley.github.io/ngx-radar/"
LIQUIDITY_MIN_VALUE = 5_000_000        # average daily value traded (₦, last 20 days) for a stock to get alerts
MAX_ZERO_VOLUME_DAYS = 6               # of the last 20 days; more than this = too illiquid for alerts
NEAR_LOW_PCT = 5                       # "near 52-week low" = within this % of the low
RSI_LOW, RSI_HIGH = 30, 70
ALERT_COOLDOWN_DAYS = 7                # the same alert for the same stock is not repeated within this many days
MAX_LIST = 6                           # stocks per section in the Telegram message
DAILY_LIMIT_PCT = 10                   # NGX daily price limit (±10%)

# NGX fee schedule (ngxgroup.com, trading market structure). Commission is your broker's: 0.75% to 1.35%.
COMMISSION = 0.0135                    # set to your broker's rate, e.g. 0.0075
SEC_FEE_BUY = 0.003
NGX_FEE_SELL = 0.003
CSCS_FEE_SELL = 0.003
STAMP_DUTY = 0.0008                    # both sides
VAT = 0.075                            # buy: on commission + SEC fee; sell: on commission + NGX + CSCS fees
ALERT_FEE = 4                          # ₦ per trade
# ========================================================================

import csv, json, math, os, sys, time
from datetime import datetime, timedelta, timezone
import requests

NGN_BASE = "https://api.ngnmarket.com/v1"
NGN_KEY = os.environ.get("NGN_API_KEY", "")
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
WATCHLIST = os.environ.get("WATCHLIST_JSON", "")           # private: kept in a GitHub secret, never published
LAGOS = timezone(timedelta(hours=1))
PRICES, ASI_FILE, COMPANIES, STATE = "data/prices.csv", "data/asi.csv", "data/companies.json", "data/state.json"
SITE_DATA, SITE_BT = "docs/data.json", "docs/backtest.json"
FIELDS = ["date", "symbol", "open", "high", "low", "close", "volume", "value", "pct"]
UA = {"User-Agent": "ngx-radar/1.0 (+github actions)"}


def log(*a):
    print(*a, flush=True)


def num(x):
    try:
        if x is None or x == "":
            return None
        if isinstance(x, str):
            x = x.replace(",", "").replace("₦", "").replace("%", "").strip()
        v = float(x)
        return v if math.isfinite(v) else None
    except Exception:
        return None


def today_lagos():
    return datetime.now(LAGOS).strftime("%Y-%m-%d")


# ------------------------------------------------------------------ storage
def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj, compact=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":") if compact else None, indent=None if compact else 1)
    os.replace(tmp, path)


def load_prices():
    """{symbol: [rows sorted by date]}"""
    hist = {}
    if not os.path.exists(PRICES):
        return hist
    with open(PRICES, newline="") as f:
        for r in csv.DictReader(f):
            row = {"date": r["date"]}
            for k in FIELDS[2:]:
                row[k] = num(r.get(k))
            if row["close"]:
                hist.setdefault(r["symbol"], []).append(row)
    for s in hist:
        seen = {}
        for r in hist[s]:
            seen[r["date"]] = r                     # last write for a date wins
        hist[s] = sorted(seen.values(), key=lambda r: r["date"])
    return hist


def save_prices(hist):
    os.makedirs("data", exist_ok=True)
    tmp = PRICES + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(FIELDS)
        for s in sorted(hist):
            for r in hist[s]:
                w.writerow([r["date"], s] + ["" if r.get(k) is None else (round(r[k], 4) if isinstance(r[k], float) else r[k])
                                             for k in FIELDS[2:]])
    os.replace(tmp, PRICES)


def load_asi():
    out = {}
    if os.path.exists(ASI_FILE):
        with open(ASI_FILE, newline="") as f:
            for r in csv.DictReader(f):
                v = num(r.get("asi"))
                if v:
                    out[r["date"]] = v
    return dict(sorted(out.items()))


def save_asi(asi):
    with open(ASI_FILE, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "asi"])
        for d, v in sorted(asi.items()):
            w.writerow([d, round(v, 2)])


# ------------------------------------------------------------------ NGN Market API
def ngn(path, params=None, quiet=False):
    if not NGN_KEY:
        raise RuntimeError("NGN_API_KEY secret is missing")
    for attempt in range(3):
        try:
            r = requests.get(NGN_BASE + path, params=params, timeout=40,
                             headers={"Authorization": "Bearer " + NGN_KEY, **UA})
        except requests.RequestException as e:
            if attempt == 2:
                raise RuntimeError(f"NGN Market {path}: {type(e).__name__}")
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code in (429, 500, 502, 503) and attempt < 2:
            time.sleep(10 * (attempt + 1))
            continue
        try:
            body = r.json()
        except Exception:
            raise RuntimeError(f"NGN Market {path}: not JSON (HTTP {r.status_code})")
        if r.status_code != 200 or (isinstance(body, dict) and body.get("success") is False):
            err = body.get("error") if isinstance(body, dict) else None
            msg = err.get("message") if isinstance(err, dict) else err
            raise RuntimeError(f"NGN Market {path}: HTTP {r.status_code} {str(msg)[:150]}")
        if isinstance(body, dict) and "data" in body:
            return body["data"], body.get("meta") or {}
        return body, {}
    raise RuntimeError(f"NGN Market {path}: no answer")


def find_list(d):
    if isinstance(d, list):
        return d
    if isinstance(d, dict):
        for k in ("companies", "items", "results", "data", "rows", "candles", "prices", "history", "chart", "ohlcv"):
            if isinstance(d.get(k), list):
                return d[k]
    return []


def get_snapshot():
    d, _ = ngn("/market/snapshot")
    b = d.get("breadth") or {}
    return {"date": str(d.get("date", ""))[:10], "asi": num(d.get("asi")), "pct": num(d.get("asi_change_percent")),
            "value": num(d.get("value_traded")), "adv": b.get("advancers"), "dec": b.get("decliners")}


def get_companies():
    out, page = [], 1
    while page <= 6:
        d, meta = ngn("/companies", {"page": page, "limit": 100})
        rows = find_list(d)
        out += rows
        pag = (meta.get("pagination") if isinstance(meta, dict) else None) or \
              (d.get("pagination") if isinstance(d, dict) else None) or {}
        total = pag.get("total_pages") or pag.get("pages")
        if not rows or len(rows) < 100 or (total and page >= int(total)):
            break
        page += 1
    clean = []
    for c in out:
        sym = c.get("symbol") or c.get("ticker")
        close = num(c.get("current_price", c.get("price", c.get("todays_close", c.get("close")))))
        if not sym or not close or close <= 0:
            continue
        vol = num(c.get("volume")) or 0
        clean.append({
            "symbol": str(sym).upper().strip(), "name": c.get("name") or c.get("company") or sym,
            "sector": c.get("sector") or c.get("industry") or "Other",
            "open": num(c.get("open", c.get("day_open", c.get("open_price")))), "high": num(c.get("high", c.get("day_high"))),
            "low": num(c.get("low", c.get("day_low"))), "close": close, "volume": vol,
            "value": num(c.get("value", c.get("value_traded"))) or round(vol * close, 2),
            "pct": num(c.get("price_change_percent", c.get("change_percent"))),
            "hi52": num(c.get("high_52wk", c.get("week_52_high", c.get("fifty_two_week_high")))),
            "lo52": num(c.get("low_52wk", c.get("week_52_low", c.get("fifty_two_week_low")))),
            "mcap": num(c.get("market_cap")),
            "prev": num(c.get("prev_close", c.get("previous_close"))),
        })
    return clean


def parse_candles(d):
    rows = []
    for c in find_list(d):
        if isinstance(c, dict):
            date = str(c.get("date") or c.get("time") or c.get("timestamp") or c.get("t") or "")
            if date.isdigit():
                ts = int(date) / (1000 if len(date) > 10 else 1)
                date = datetime.fromtimestamp(ts, LAGOS).strftime("%Y-%m-%d")
            row = {"date": date[:10], "open": num(c.get("open", c.get("o"))), "high": num(c.get("high", c.get("h"))),
                   "low": num(c.get("low", c.get("l"))), "close": num(c.get("close", c.get("c", c.get("price")))),
                   "volume": num(c.get("volume", c.get("v"))) or 0}
        elif isinstance(c, (list, tuple)) and len(c) >= 5:
            t = c[0]
            date = (datetime.fromtimestamp(t / (1000 if t > 1e11 else 1), LAGOS).strftime("%Y-%m-%d")
                    if isinstance(t, (int, float)) else str(t)[:10])
            row = {"date": date, "open": num(c[1]), "high": num(c[2]), "low": num(c[3]), "close": num(c[4]),
                   "volume": num(c[5]) if len(c) > 5 else 0}
        else:
            continue
        if len(row["date"]) == 10 and row["close"] and row["close"] > 0:
            row["value"] = round((row["volume"] or 0) * row["close"], 2)
            row["pct"] = None
            rows.append(row)
    return rows


# ------------------------------------------------------------------ indicators
def sma(xs, n):
    out, s = [None] * len(xs), 0.0
    for i, x in enumerate(xs):
        s += x
        if i >= n:
            s -= xs[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(xs, n):
    out, k, e = [None] * len(xs), 2 / (n + 1), None
    for i, x in enumerate(xs):
        if i == n - 1:
            e = sum(xs[:n]) / n
        elif i >= n:
            e = x * k + e * (1 - k)
        out[i] = e
    return out


def rsi(xs, n=14):
    out = [None] * len(xs)
    if len(xs) <= n:
        return out
    gains = [max(xs[i] - xs[i - 1], 0) for i in range(1, len(xs))]
    losses = [max(xs[i - 1] - xs[i], 0) for i in range(1, len(xs))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for i in range(n, len(xs)):
        if i > n:
            ag = (ag * (n - 1) + gains[i - 1]) / n
            al = (al * (n - 1) + losses[i - 1]) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def atr(rows, n=14):
    """Average true range; uses daily high/low when available, otherwise close-to-close moves."""
    tr = []
    for i, r in enumerate(rows):
        pc = rows[i - 1]["close"] if i else r["close"]
        if r.get("high") and r.get("low") and r["high"] >= r["low"] > 0:
            tr.append(max(r["high"] - r["low"], abs(r["high"] - pc), abs(r["low"] - pc)))
        else:
            tr.append(abs(r["close"] - pc))
    out, a = [None] * len(rows), None
    for i in range(len(tr)):
        if i == n:
            a = sum(tr[1:n + 1]) / n
        elif i > n:
            a = (a * (n - 1) + tr[i]) / n
        out[i] = a
    return out


def macd(xs):
    e12, e26 = ema(xs, 12), ema(xs, 26)
    line = [a - b if a is not None and b is not None else None for a, b in zip(e12, e26)]
    valid = [x for x in line if x is not None]
    sig_v = ema(valid, 9) if len(valid) >= 9 else [None] * len(valid)
    sig = [None] * (len(line) - len(valid)) + sig_v
    return line, sig


def buy_cost(value):
    return value * (COMMISSION + SEC_FEE_BUY + STAMP_DUTY + VAT * (COMMISSION + SEC_FEE_BUY)) + ALERT_FEE


def sell_cost(value):
    return value * (COMMISSION + NGX_FEE_SELL + CSCS_FEE_SELL + STAMP_DUTY
                    + VAT * (COMMISSION + NGX_FEE_SELL + CSCS_FEE_SELL)) + ALERT_FEE


def round_trip_pct():
    """% rise needed to break even after buying and selling (on a ₦1m trade)."""
    v = 1_000_000
    total_in = v + buy_cost(v)
    sell_rate = COMMISSION + NGX_FEE_SELL + CSCS_FEE_SELL + STAMP_DUTY + VAT * (COMMISSION + NGX_FEE_SELL + CSCS_FEE_SELL)
    needed = (total_in + ALERT_FEE) / (1 - sell_rate)
    return (needed / v - 1) * 100


# ------------------------------------------------------------------ analysis
def analyse_stock(sym, rows, info):
    closes = [r["close"] for r in rows]
    n = len(rows)
    last = rows[-1]
    a = {"s": sym, "n": info.get("name", sym), "sec": info.get("sector", "Other"), "p": last["close"],
         "d": last["date"], "days": n}
    prev = rows[-2]["close"] if n > 1 else None
    a["chg"] = last.get("pct") if last.get("pct") is not None else ((last["close"] / prev - 1) * 100 if prev else None)
    win = rows[-252:]
    hi = max(r.get("high") or r["close"] for r in win)
    lo = min(r.get("low") or r["close"] for r in win)
    o_hi, o_lo = info.get("hi52"), info.get("lo52")
    official = bool(o_hi and o_lo and o_hi >= o_lo > 0 and info.get("date") == last["date"]
                    and o_lo * 0.97 <= last["close"] <= o_hi * 1.03)          # sanity: today's price must sit inside it
    if official:
        hi, lo = max(o_hi, last["close"]), min(o_lo, last["close"])
    a.update(hi=hi, lo=lo, full_year=official or n >= 252, src52="NGX" if official else f"{min(n, 252)} stored days",
             mcap=info.get("mcap"))
    a["from_lo"] = (last["close"] / lo - 1) * 100 if lo else None
    a["from_hi"] = (last["close"] / hi - 1) * 100 if hi else None
    a["pos"] = (last["close"] - lo) / (hi - lo) * 100 if hi > lo else 50
    lo_idx = [i for i, r in enumerate(win) if (r.get("low") or r["close"]) <= lo * 1.0001]
    a["since_lo"] = len(win) - 1 - max(lo_idx) if lo_idx else None
    m20, m50, m200 = sma(closes, 20), sma(closes, 50), sma(closes, 200)
    r14, at = rsi(closes), atr(rows)
    ml, ms = macd(closes)
    a.update(m20=m20[-1], m50=m50[-1], m200=m200[-1], rsi=r14[-1], atr=at[-1], macd=ml[-1], macds=ms[-1])
    vals = [r.get("value") or (r.get("volume") or 0) * r["close"] for r in rows[-20:]]
    a["adv"] = sum(vals) / len(vals)
    a["zero"] = sum(1 for r in rows[-20:] if not r.get("volume"))
    a["liquid"] = a["adv"] >= LIQUIDITY_MIN_VALUE and a["zero"] <= MAX_ZERO_VOLUME_DAYS * min(n, 20) / 20
    vol20 = sma([r.get("volume") or 0 for r in rows], 20)
    a["vol_x"] = (last.get("volume") or 0) / vol20[-2] if n > 21 and vol20[-2] else None

    # trend label
    if m50[-1] is None:
        a["trend"] = "Building history"
    else:
        slope50 = (m50[-1] / m50[-11] - 1) * 100 if n >= 60 and m50[-11] else 0
        above = last["close"] > m50[-1]
        if m200[-1] is not None:
            if last["close"] > m50[-1] > m200[-1] and slope50 > 0:
                a["trend"] = "Uptrend"
            elif last["close"] < m50[-1] < m200[-1] and slope50 < 0:
                a["trend"] = "Downtrend"
            else:
                a["trend"] = "Sideways"
        else:
            a["trend"] = "Uptrend" if above and slope50 > 0 else "Downtrend" if not above and slope50 < 0 else "Sideways"

    # corporate action guard: NGX limits daily moves to ±10%, so a bigger gap usually means a bonus, split or rights issue
    gap = next((r["date"] for i, r in enumerate(rows[-15:]) if i and abs(r["close"] / rows[-15:][i - 1]["close"] - 1) * 100
                > DAILY_LIMIT_PCT + 1.5), None)
    a["ca"] = gap

    # dividend / bonus / rights events from the filings (recorded nightly): a drop around them is usually an adjustment
    a["ex"] = None
    for ev in sorted(info.get("events") or [], key=lambda e: e["date"], reverse=True):
        try:
            age = (datetime.strptime(last["date"], "%Y-%m-%d") - datetime.strptime(ev["date"], "%Y-%m-%d")).days
        except Exception:
            continue
        drops = [r for r in rows[-10:] if r["date"] >= ev["date"] and r.get("pct") is not None and r["pct"] <= -2.5] or \
                [rows[i] for i in range(max(1, n - 10), n) if rows[i]["date"] >= ev["date"]
                 and (rows[i]["close"] / rows[i - 1]["close"] - 1) * 100 <= -2.5]
        if 0 <= age <= 45 and drops:
            a["ex"] = {"date": ev["date"], "title": ev["title"], "drop_on": drops[-1]["date"]}
            break

    # signals with plain-English reasons
    sig = []
    def add(code, text):
        sig.append({"k": code, "t": text})
    if n >= 20 or a["full_year"]:
        if last["close"] <= lo * 1.001 and (n >= 60 or a["full_year"]):
            add("new_low", f"New {'52-week' if a['full_year'] else str(n) + '-day'} low at ₦{lo:,.2f}")
        elif a["from_lo"] is not None and a["from_lo"] <= NEAR_LOW_PCT:
            add("near_low", f"{a['from_lo']:.1f}% above its {'52-week' if a['full_year'] else str(n) + '-day'} low (₦{lo:,.2f})")
        if last["close"] >= hi * 0.999 and (n >= 60 or a["full_year"]):
            add("new_high", f"New {'52-week' if a['full_year'] else str(n) + '-day'} high at ₦{hi:,.2f}")
    if a["rsi"] is not None:
        if a["rsi"] < RSI_LOW:
            add("oversold", f"RSI {a['rsi']:.0f}: oversold (below {RSI_LOW})")
        elif a["rsi"] > RSI_HIGH:
            add("overbought", f"RSI {a['rsi']:.0f}: overbought (above {RSI_HIGH})")
    if n >= 201 and m50[-2] and m200[-2]:
        if m50[-2] <= m200[-2] and m50[-1] > m200[-1]:
            add("golden", "50-day average crossed ABOVE the 200-day (golden cross)")
        elif m50[-2] >= m200[-2] and m50[-1] < m200[-1]:
            add("death", "50-day average crossed BELOW the 200-day (death cross)")
    if n >= 22 and m20[-2] and closes[-2] <= m20[-2] and closes[-1] > m20[-1] and (a["vol_x"] or 0) >= 1.5:
        add("breakout", f"Closed above its 20-day average on {a['vol_x']:.1f}x normal volume")
    if n >= 35 and ml[-1] is not None and ms[-1] is not None and ml[-2] is not None and ms[-2] is not None:
        if ml[-2] <= ms[-2] and ml[-1] > ms[-1]:
            add("macd_up", "MACD turned up through its signal line")
        elif ml[-2] >= ms[-2] and ml[-1] < ms[-1]:
            add("macd_down", "MACD turned down through its signal line")

    # setup summary (educational labels, not instructions)
    codes = {s["k"] for s in sig}
    if a["ca"]:
        a["setup"] = "Check: possible corporate action"
    elif a["trend"] == "Uptrend" and a["rsi"] is not None and a["rsi"] < 45 and a["m50"] and abs(last["close"] / a["m50"] - 1) < 0.05:
        a["setup"] = "Pullback in an uptrend"
    elif codes & {"new_low", "near_low"} and a["trend"] == "Downtrend":
        a["setup"] = "Falling: near low, trend still down"
    elif codes & {"new_low", "near_low"} and "oversold" in codes:
        a["setup"] = "Near low and oversold"
    elif codes & {"golden", "breakout", "macd_up"} and a["trend"] != "Downtrend":
        a["setup"] = "Momentum turning up"
    elif "new_high" in codes:
        a["setup"] = "At a new high"
    elif codes & {"death", "macd_down"}:
        a["setup"] = "Momentum turning down"
    else:
        a["setup"] = ""
    if a["ex"]:
        sig.append({"k": "ex", "t": f"Price drop on {a['ex']['drop_on']} follows a corporate action filed {a['ex']['date']} "
                                    f"(“{a['ex']['title'][:60]}”): likely a dividend/bonus adjustment, not a sell-off"})
    a["sig"] = sig

    # levels to study (not recommendations): support, ATR guide, resistance, break-even after fees
    if n >= 20 and a["atr"]:
        sup = min(r["close"] for r in rows[-20:])
        a["lv"] = {"support20": sup, "atr_guide": max(last["close"] - 2 * a["atr"], 0.01), "resist": hi,
                   "breakeven": last["close"] * (1 + round_trip_pct() / 100)}
    # compact history for the chart: last 260 closes and volumes
    tail = rows[-260:]
    a["h"] = {"d": [r["date"] for r in tail], "c": [round(r["close"], 4) for r in tail],
              "v": [int(r.get("volume") or 0) for r in tail]}
    return a


def seasonality(rows):
    """Average month-of-year return, using whole months only. Needs at least 2 years."""
    by_month = {}
    for r in rows:
        by_month.setdefault(r["date"][:7], []).append(r["close"])
    keys = sorted(by_month)
    rets = {}
    for i in range(1, len(keys)):
        prev_close, close = by_month[keys[i - 1]][-1], by_month[keys[i]][-1]
        rets.setdefault(int(keys[i][5:7]), []).append((close / prev_close - 1) * 100)
    if len({k[:4] for k in keys}) < 3:
        return None
    return {m: {"avg": round(sum(v) / len(v), 2), "win": round(sum(1 for x in v if x > 0) / len(v) * 100),
                "yrs": len(v)} for m, v in rets.items()}


def analyse_all(hist, companies_info):
    out = []
    events = load_json("data/events.json", {})
    for s_, ev in events.items():
        if s_ in companies_info:
            companies_info[s_] = dict(companies_info[s_], events=ev)
    for sym, rows in hist.items():
        if not rows:
            continue
        try:
            a = analyse_stock(sym, rows, companies_info.get(sym, {}))
            a["season"] = seasonality(rows)
            out.append(a)
        except Exception as e:
            log(f"  {sym}: analysis failed: {e}")
    return out


# ------------------------------------------------------------------ verification of new data
def verify(today_rows, hist, snap_date, date):
    good, issues = [], []
    if snap_date and snap_date != date:
        raise RuntimeError(f"market data is for {snap_date}, not {date} (holiday or not updated yet)")
    for c in today_rows:
        rows = hist.get(c["symbol"], [])
        prev = next((r for r in reversed(rows) if r["date"] < date), None)
        if prev:
            move = (c["close"] / prev["close"] - 1) * 100
            if c["pct"] is not None and abs(move - c["pct"]) > 1.0 and abs(move) > DAILY_LIMIT_PCT + 0.5:
                issues.append(f"{c['symbol']}: price jump {move:+.1f}% doesn't match the reported {c['pct']:+.1f}% (kept, flagged)")
        if c["pct"] is not None and abs(c["pct"]) > DAILY_LIMIT_PCT + 0.5:
            issues.append(f"{c['symbol']}: {c['pct']:+.1f}% is beyond NGX's ±10% limit (possible corporate action)")
        good.append(c)
    return good, issues


# ------------------------------------------------------------------ Telegram
def tg(text):
    if not (TG_TOKEN and TG_CHAT):
        log("(Telegram not set up)\n" + text)
        return
    for chunk in [text[i:i + 3900] for i in range(0, len(text), 3900)]:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", timeout=30,
                          json={"chat_id": TG_CHAT, "text": chunk, "disable_web_page_preview": True})
        if r.status_code != 200:
            raise RuntimeError(f"Telegram failed: {r.status_code} {r.text[:150]}")


def money(x):
    return "—" if x is None else (f"₦{x:,.2f}" if x < 1000 else f"₦{x:,.0f}")


def big(x):
    if x is None:
        return "—"
    for div, unit in ((1e12, "tn"), (1e9, "bn"), (1e6, "m")):
        if x >= div:
            return f"₦{x / div:,.1f}{unit}"
    return f"₦{x:,.0f}"


def watchlist():
    if not WATCHLIST.strip():
        return {"holdings": [], "watch": []}
    try:
        w = json.loads(WATCHLIST)
        return {"holdings": w.get("holdings", []), "watch": [s.upper() for s in w.get("watch", [])]}
    except Exception as e:
        raise RuntimeError(f"WATCHLIST_JSON secret is not valid JSON ({e})")


def watch_lines(by_sym, wl, st, date):
    lines = []
    for h in wl["holdings"]:
        s = str(h.get("symbol", "")).upper()
        a = by_sym.get(s)
        if not a:
            lines.append(f"• {s}: no price data")
            continue
        entry, units = num(h.get("entry")), num(h.get("units")) or 0
        stop, target = num(h.get("stop")), num(h.get("target"))
        txt = f"• {s} {money(a['p'])}"
        if entry:
            gross = (a["p"] / entry - 1) * 100
            if units:
                cost = entry * units + buy_cost(entry * units)
                net = a["p"] * units - sell_cost(a["p"] * units)
                txt += f" | {gross:+.1f}% on price, {(net / cost - 1) * 100:+.1f}% after fees ({big(net - cost) if net >= cost else '-' + big(cost - net)})"
            else:
                txt += f" | {gross:+.1f}% vs your entry {money(entry)}"
        flags = []
        if stop and a["p"] <= stop:
            flags.append(f"⛔ AT/BELOW your stop {money(stop)}")
        elif stop and a["p"] <= stop * 1.03:
            flags.append(f"⚠️ within 3% of your stop {money(stop)}")
        if target and a["p"] >= target:
            flags.append(f"🎯 reached your target {money(target)}")
        flags += [x["t"] for x in a["sig"] if x["k"] in ("new_low", "death", "macd_down")]
        if a.get("ca"):
            flags.append(f"price gap on {a['ca']}: check for a dividend, bonus or rights issue")
        lines.append(txt + ("\n   " + "; ".join(flags) if flags else ""))
    for s in wl["watch"]:
        a = by_sym.get(s)
        if a:
            extra = "; ".join(x["t"] for x in a["sig"]) or a["trend"]
            lines.append(f"• {s} {money(a['p'])} ({a['chg']:+.1f}%): {extra}" if a.get("chg") is not None
                         else f"• {s} {money(a['p'])}: {extra}")
    return lines


def fresh(st, key, date):
    last = st.setdefault("alerts", {}).get(key)
    if last and (datetime.strptime(date, "%Y-%m-%d") - datetime.strptime(last, "%Y-%m-%d")).days < ALERT_COOLDOWN_DAYS:
        return False
    st["alerts"][key] = date
    return True


def build_message(analysis, snap, date, st, issues, hist_days):
    by_sym = {a["s"]: a for a in analysis}
    liquid = [a for a in analysis if a["liquid"] and a["d"] == date and not a.get("ca")]
    L = [f"📡 {BRAND} — {datetime.strptime(date, '%Y-%m-%d').strftime('%a %d %b %Y')}"]
    if snap and snap.get("asi"):
        L.append(f"ASI {snap['asi']:,.2f} ({snap['pct']:+.2f}%)" + (f", {snap['adv']} up / {snap['dec']} down"
                                                                     if snap.get("adv") is not None else ""))
    L.append(f"History stored: {hist_days} trading days. 52-week high/low: NGX's own figures.")
    if hist_days < 20:
        L.append(f"52-week alerts work now. RSI, averages and trend alerts start after 20 trading days "
                 f"({20 - hist_days} to go).")
    if True:
        L.append(f"Alerts cover {len(liquid)} liquid stocks (avg ≥ {big(LIQUIDITY_MIN_VALUE)}/day traded).")

    def section(title, codes, sort_key):
        rows = [a for a in liquid if any(s["k"] in codes for s in a["sig"])]
        rows = [a for a in sorted(rows, key=sort_key) if fresh(st, f"{a['s']}:{title}", date)][:MAX_LIST]
        if rows:
            L.append(f"\n{title}")
            for a in rows:
                reason = "; ".join(s["t"] for s in a["sig"] if s["k"] in codes)
                if a.get("ex") and codes & {"new_low", "near_low"}:
                    reason += f" (⚠️ after a dividend/bonus filing on {a['ex']['date']}: may be an adjustment)"
                L.append(f"• {a['s']} {money(a['p'])} ({a['chg']:+.1f}%): {reason}" + (f" | {a['trend'].lower()}"
                         if a["trend"] not in ("Building history",) else ""))
    section("📉 Near or at 52-week lows", {"new_low", "near_low"}, lambda a: a["from_lo"] or 0)
    section("🟢 Oversold (RSI)", {"oversold"}, lambda a: a["rsi"] or 50)
    section("📈 New highs", {"new_high"}, lambda a: -(a["chg"] or 0))
    section("🔁 Trend changes", {"golden", "death", "breakout", "macd_up", "macd_down"}, lambda a: -a["adv"])
    setups = [a for a in liquid if a["setup"] in ("Pullback in an uptrend", "Near low and oversold")]
    if setups:
        L.append("\n🔎 Setups worth studying")
        for a in sorted(setups, key=lambda a: -a["adv"])[:MAX_LIST]:
            lv = a.get("lv") or {}
            L.append(f"• {a['s']}: {a['setup'].lower()}. 20-day low {money(lv.get('support20'))}, "
                     f"2×ATR guide {money(lv.get('atr_guide'))}, 52-wk high {money(a['hi'])}, "
                     f"break-even after fees {money(lv.get('breakeven'))}")
    wl = watchlist()
    wlines = watch_lines(by_sym, wl, st, date)
    if wlines:
        L.append("\n👀 Your watchlist")
        L += wlines
    if issues:
        L.append("\n🧪 Data checks: " + "; ".join(issues[:5]) + (" …" if len(issues) > 5 else ""))
    if len(L) <= 4:
        L.append("\nNo new alerts today.")
    L.append(f"\n📊 Full screener: {SITE_URL}")
    L.append("Education and research only, not investment advice. Fees assume "
             f"{COMMISSION * 100:.2f}% commission; a round trip needs about +{round_trip_pct():.1f}% to break even.")
    return "\n".join(L)


# ------------------------------------------------------------------ site data
def write_site(analysis, snap, date, asi):
    sectors = {}
    for a in analysis:
        if a["d"] == date and a.get("chg") is not None and a["adv"] > 0:
            sectors.setdefault(a["sec"], []).append(a)
    sec = [{"name": k, "n": len(v), "avg": round(sum(x["chg"] for x in v) / len(v), 2),
            "up": sum(1 for x in v if x["chg"] > 0), "down": sum(1 for x in v if x["chg"] < 0)} for k, v in sectors.items()]
    out = {"updated": datetime.now(LAGOS).strftime("%d %B %Y, %H:%M"), "date": date, "brand": BRAND,
           "asi": snap, "asi_hist": {"d": list(asi)[-260:], "c": list(asi.values())[-260:]},
           "sectors": sorted(sec, key=lambda s: -s["avg"]), "liq_min": LIQUIDITY_MIN_VALUE,
           "fees": {"commission": COMMISSION, "round_trip": round(round_trip_pct(), 2)},
           "stocks": []}
    for a in sorted(analysis, key=lambda a: a["s"]):
        x = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in a.items() if k != "lv"}
        if a.get("lv"):
            x["lv"] = {k: round(v, 4) for k, v in a["lv"].items()}
        out["stocks"].append(x)
    save_json(SITE_DATA, out, compact=True)


# ------------------------------------------------------------------ backtester
def backtest(hist):
    """Three simple rules, filled at the NEXT day's close (we only have end-of-day prices).
    A sale can't fill on a day the stock closed at its -10% limit (sellers queue), so it waits.
    All results are after NGX fees."""
    rules = {
        "RSI rebound": "Buy when RSI(14) falls below 30; sell when RSI rises above 55, or after 40 days, "
                       "or if price falls 2×ATR below entry",
        "Golden cross": "Buy when the 50-day average crosses above the 200-day; sell on the opposite cross",
        "52-week low bounce": "Buy the day after a stock within 3% of its 52-week low closes up; "
                              "sell at +15%, -10%, or after 60 days",
    }
    results = {k: [] for k in rules}
    for sym, rows in hist.items():
        if len(rows) < 80:
            continue
        closes = [r["close"] for r in rows]
        r14, at, m50, m200 = rsi(closes), atr(rows), sma(closes, 50), sma(closes, 200)
        vals = [r.get("value") or (r.get("volume") or 0) * r["close"] for r in rows]

        def liquid_at(i):
            w = vals[max(0, i - 19):i + 1]
            return sum(w) / len(w) >= LIQUIDITY_MIN_VALUE

        def limit_down(i):
            return i > 0 and (closes[i] / closes[i - 1] - 1) * 100 <= -(DAILY_LIMIT_PCT - 0.2)

        def run(rule, entry_fn, exit_fn):
            i = 1
            while i < len(rows) - 2:
                if entry_fn(i) and liquid_at(i):
                    e = i + 1
                    j = e + 1
                    while j < len(rows) and not exit_fn(e, j):
                        j += 1
                    if j >= len(rows):
                        break                            # still open at the end: not counted
                    while j < len(rows) - 1 and limit_down(j):
                        j += 1                           # couldn't sell into a limit-down queue
                    if any(abs(closes[k] / closes[k - 1] - 1) * 100 > DAILY_LIMIT_PCT + 1.5 for k in range(e, j + 1)):
                        i = j + 1                        # a bonus/split/rights gap would fake the result: skip
                        continue
                    v = 1_000_000
                    units = v / closes[e]
                    cost = v + buy_cost(v)
                    proceeds = units * closes[j] - sell_cost(units * closes[j])
                    results[rule].append({"s": sym, "in": rows[e]["date"], "out": rows[j]["date"],
                                          "ret": (proceeds / cost - 1) * 100, "days": j - e})
                    i = j + 1
                else:
                    i += 1

        run("RSI rebound", lambda i: r14[i] is not None and r14[i] < 30 and (r14[i - 1] or 50) >= 30,
            lambda e, j: (r14[j] or 0) > 55 or j - e >= 40 or (at[e] and closes[j] < closes[e] - 2 * at[e]))
        run("Golden cross", lambda i: m50[i] and m200[i] and m50[i - 1] and m200[i - 1]
            and m50[i - 1] <= m200[i - 1] and m50[i] > m200[i],
            lambda e, j: m50[j] and m200[j] and m50[j] < m200[j])

        def near_low_up(i):
            if i < 60:
                return False
            lo = min(closes[max(0, i - 251):i + 1])
            return closes[i] <= lo * 1.03 and closes[i] > closes[i - 1]
        run("52-week low bounce", near_low_up,
            lambda e, j: closes[j] >= closes[e] * 1.15 or closes[j] <= closes[e] * 0.90 or j - e >= 60)

    summary = []
    for k, trades in results.items():
        if trades:
            rets = sorted(t["ret"] for t in trades)
            summary.append({"rule": k, "how": rules[k], "trades": len(trades),
                            "win": round(sum(1 for r in rets if r > 0) / len(rets) * 100, 1),
                            "avg": round(sum(rets) / len(rets), 2), "median": round(rets[len(rets) // 2], 2),
                            "best": round(rets[-1], 1), "worst": round(rets[0], 1),
                            "days": round(sum(t["days"] for t in trades) / len(trades)),
                            "recent": sorted(trades, key=lambda t: t["out"])[-5:]})
        else:
            summary.append({"rule": k, "how": rules[k], "trades": 0})
    return summary


# ------------------------------------------------------------------ modes
def companies_info(rows=None):
    info = load_json(COMPANIES, {})
    for c in rows or []:
        info[c["symbol"]] = {"name": c["name"], "sector": c["sector"], "hi52": c.get("hi52"), "lo52": c.get("lo52"),
                             "mcap": c.get("mcap"), "date": today_lagos()}
    return info


def run_daily(record=True):
    st = load_json(STATE, {})
    hist, asi = load_prices(), load_asi()
    date, issues, snap = today_lagos(), [], None
    if record and st.get("done") == date:
        log(f"Already recorded and sent for {date}.")
        return
    if record:
        snap = get_snapshot()
        rows = get_companies()
        if len(rows) < 30:
            raise RuntimeError(f"only {len(rows)} companies came back from NGN Market")
        rows, issues = verify(rows, hist, snap["date"], date)
        for c in rows:
            hist.setdefault(c["symbol"], [])
            hist[c["symbol"]] = [r for r in hist[c["symbol"]] if r["date"] != date] + \
                                [{k: c.get(k) for k in FIELDS if k not in ("symbol",)} | {"date": date}]
        if snap.get("asi"):
            asi[date] = snap["asi"]
        save_prices(hist)
        save_asi(asi)
        save_json(COMPANIES, companies_info(rows))
        st["last_snapshot"] = snap
        log(f"Recorded {len(rows)} stocks for {date}")
    else:
        snap = st.get("last_snapshot")
        date = max((r[-1]["date"] for r in hist.values() if r), default=date)
    analysis = analyse_all(hist, companies_info())
    write_site(analysis, snap, date, asi)
    days = max((len(r) for r in hist.values()), default=0)
    msg = build_message(analysis, snap, date, st, issues, days)
    tg(msg)
    st["last_run"] = datetime.now(LAGOS).isoformat()
    if record:
        st["done"] = date
    save_json(STATE, st)
    log(msg)


def run_seed():
    """Try the API's history endpoint for every stock (about 150 calls, once)."""
    hist = load_prices()
    rows = get_companies()
    save_json(COMPANIES, companies_info(rows))
    loaded, failed = 0, None
    for i, c in enumerate(rows):
        candles = None
        for period in ("5y", "1y", "max"):
            try:
                d, _ = ngn(f"/companies/{c['symbol']}/chart", {"period": period, "format": "ohlcv"})
                candles = parse_candles(d)
                if candles:
                    break
            except RuntimeError as e:
                failed = str(e)
                if " 401" in failed or " 403" in failed or "plan" in failed.lower() or "upgrade" in failed.lower():
                    if i == 0:
                        tg(f"📡 {BRAND}: the history endpoint isn't available on your NGN Market plan, so history will "
                           f"build up from today, one trading day at a time.\n({failed[:160]})")
                        log("History endpoint not on this plan; stopping seed.")
                        return
                    break
        if not candles:
            continue
        existing = {r["date"]: r for r in hist.get(c["symbol"], [])}
        for r in candles:
            existing.setdefault(r["date"], r)           # never overwrite a day we recorded ourselves
        hist[c["symbol"]] = sorted(existing.values(), key=lambda r: r["date"])
        loaded += 1
        time.sleep(0.3)
    save_prices(hist)
    longest = max((len(v) for v in hist.values()), default=0)
    tg(f"📡 {BRAND}: history loaded for {loaded} of {len(rows)} stocks (up to {longest} trading days)."
       + (f"\nLast error: {failed[:150]}" if failed and loaded < len(rows) else "")
       + "\nRun 'report' or wait for tonight's run to see the analysis.")


def run_backtest():
    hist = load_prices()
    longest = max((len(v) for v in hist.values()), default=0)
    if longest < 120:
        tg(f"🧪 {BRAND} backtest: only {longest} trading days of history are stored. "
           "Results need at least 6 months (about 120 days), ideally 2 years or more. Try again later.")
        save_json(SITE_BT, {"updated": today_lagos(), "days": longest, "rules": []}, compact=True)
        return
    summary = backtest(hist)
    save_json(SITE_BT, {"updated": today_lagos(), "days": longest, "commission": COMMISSION, "rules": summary}, compact=True)
    L = [f"🧪 {BRAND} backtest on {longest} trading days, after NGX fees ({COMMISSION * 100:.2f}% commission), "
         f"liquid stocks only, filled at the next day's close:"]
    for r in summary:
        if r["trades"]:
            L.append(f"\n{r['rule']}: {r['trades']} trades, {r['win']}% won, average {r['avg']:+.2f}% "
                     f"(median {r['median']:+.2f}%), held {r['days']} days on average. Best {r['best']:+.1f}%, worst {r['worst']:+.1f}%.")
        else:
            L.append(f"\n{r['rule']}: no trades in the stored history.")
    L.append("\nPast results don't guarantee future ones. Small samples can mislead.")
    tg("\n".join(L))
    log("\n".join(L))


def run_check():
    hist = load_prices()
    lines = [f"🔔 {BRAND} check"]
    try:
        s = get_snapshot()
        lines.append(f"✅ NGN Market: ASI {s['asi']:,.2f} on {s['date']}")
        c = get_companies()
        sectors = len({x['sector'] for x in c})
        has_hl = sum(1 for x in c if x.get("high") and x.get("low"))
        lines.append(f"✅ Companies: {len(c)} stocks, {sectors} sectors, daily high/low for {has_hl}")
        if c:
            try:
                d, _ = ngn(f"/companies/{c[0]['symbol']}/chart", {"period": "1y", "format": "ohlcv"})
                n = len(parse_candles(d))
                lines.append(f"✅ History endpoint works ({n} days for {c[0]['symbol']}): run 'seed' once to load it"
                             if n else "⚠️ History endpoint answered but returned no prices")
            except RuntimeError as e:
                lines.append(f"ℹ️ History endpoint not available on this plan: history builds from today. ({str(e)[:90]})")
    except Exception as e:
        lines.append(f"⚠️ NGN Market: {e}")
    try:
        wl = watchlist()
        lines.append(f"✅ Watchlist: {len(wl['holdings'])} holdings, {len(wl['watch'])} watched" if WATCHLIST
                     else "ℹ️ No WATCHLIST_JSON secret (optional)")
    except Exception as e:
        lines.append(f"⚠️ {e}")
    lines.append(f"Stored history: {len(hist)} stocks, up to {max((len(v) for v in hist.values()), default=0)} days")
    lines.append(f"Break-even after fees on a round trip: about +{round_trip_pct():.2f}%")
    tg("\n".join(lines))
    log("\n".join(lines))


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "check"
    try:
        {"daily": run_daily, "report": lambda: run_daily(record=False), "seed": run_seed,
         "backtest": run_backtest, "check": run_check}[mode]()
    except Exception as e:
        msg = str(e)
        if "holiday or not updated" in msg:
            log("Skipped: " + msg)              # normal on public holidays; the later run tries again
            sys.exit(0)
        try:
            tg(f"❌ {BRAND} ({mode}) stopped: {type(e).__name__}: {msg[:300]}")
        except Exception:
            pass
        raise
