"""
NGX Radar: on-demand deep analysis of any stock you name.

Send your NGX Radar Telegram bot a message such as
    /analyse ZENITHBANK          or      /analyse dangote cement, mtn
or run the workflow with mode "analyse" and the stock symbols.

Technical side: stored price history plus NGX's 52-week range.
Fundamental side, in order of preference:
  1. the NGN Market company profile (paid Hobby plan and above), if your key allows it;
  2. otherwise the company's latest results PDF from its NGX filings (free), read by Gemini (free key),
     then cross-checked against the PDF text and against market cap / share count before anything is used.

Education and research only. Not investment advice.
"""

import base64, io, json, math, os, re, sys, time
from datetime import datetime, timedelta
import requests
import radar as R

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
INFLATION_PCT = 13.92                # Nigeria headline inflation (NBS, November 2026); update when the NBS publishes
GEMINI_MODELS = ["gemini-flash-latest", "gemini-flash-lite-latest"]
GEMINI_BUDGET_SECONDS = 240           # per stock
FUND_CACHE = "data/fundamentals.json"
MAX_PDF_MB = 18
LISTEN_STATE = "data/listen.json"
FUND_STATE = "data/fund_state.json"      # when each stock's filings were last checked
FUND_RESULTS = "data/fund_results.json"  # last good fundamentals per stock (shown on the website)
DEEP_SITE = "docs/deep.json"
BATCH_STOCKS = 25                        # filings checked per night (keeps NGN Market under 3,000 calls a month)
BATCH_READS = 12                         # new results PDFs read by Gemini per night (free allowance)
BATCH_MINUTES = 14                       # time limit for the nightly batch
_READS_LEFT = None                       # None = unlimited (Telegram requests); set by the batch
_PROFILE_OK = None                       # learned once per run: does the key allow the paid company profile?


class Deferred(Exception):
    pass
RESULTS_WORDS = re.compile(r"financial statement|results|unaudited|audited|interim|quarter|half[- ]year|full[- ]year|"
                           r"\bq[1-4]\b|\bh1\b|9 months|nine months|six months|three months|annual report", re.I)
NOT_RESULTS = re.compile(r"forecast|notice|board meeting|closed period|closure|invitation|agm|egm|change of|appointment|"
                         r"resignation|transfer of shares|insider|director.?s? dealing", re.I)
BANK_SECTORS = re.compile(r"bank|financial services|insurance", re.I)


def log(*a):
    print(*a, flush=True)


# ------------------------------------------------------------------ helpers
def find_symbol(text, info):
    """Match 'zenith', 'ZENITHBANK' or 'Dangote Cement' to a listed symbol."""
    t = text.strip().upper().replace("PLC", "").strip(" .,")
    if not t:
        return None
    if t in info:
        return t
    starts = [s for s in info if s.startswith(t)]
    if len(starts) == 1:
        return starts[0]
    names = [s for s, v in info.items() if t.lower() in str(v.get("name", "")).lower()]
    if len(names) == 1:
        return names[0]
    pool = starts or names
    return sorted(pool, key=len)[0] if pool else None


def pct(x, d=1):
    return "—" if x is None else f"{x:+.{d}f}%"


def ratio(x, d=1):
    return "—" if x is None else f"{x:.{d}f}x"


def money(x):
    return R.money(x)


def big(x):
    if x is None:
        return "—"
    sign = "-" if x < 0 else ""
    return sign + R.big(abs(x))


def ret(closes, days):
    return (closes[-1] / closes[-1 - days] - 1) * 100 if len(closes) > days and closes[-1 - days] else None


# ------------------------------------------------------------------ technical deep dive
def swing_levels(rows, lookback=120, width=5):
    """Support/resistance from recent swing lows and highs, clustered within 3%."""
    rows = rows[-lookback:]
    lows, highs = [], []
    for i in range(width, len(rows) - width):
        c = rows[i]["close"]
        seg = [r["close"] for r in rows[i - width:i + width + 1]]
        if c == min(seg):
            lows.append(c)
        if c == max(seg):
            highs.append(c)

    def cluster(xs):
        out = []
        for x in sorted(xs):
            if out and x <= out[-1][-1] * 1.03:
                out[-1].append(x)
            else:
                out.append([x])
        return [(sum(g) / len(g), len(g)) for g in out]
    return cluster(lows), cluster(highs)


def technical(sym, rows, a, asi):
    closes = [r["close"] for r in rows]
    n, p = len(rows), closes[-1]
    t = {"days": n}
    t["ret"] = {k: ret(closes, d) for k, d in (("1 week", 5), ("1 month", 21), ("3 months", 63), ("6 months", 126),
                                                ("1 year", 252))}
    # relative strength vs the All-Share Index over 3 months (or what is stored)
    asi_d = list(asi.items())
    t["rs"] = None
    if len(asi_d) > 20 and n > 20:
        span = min(63, len(asi_d) - 1, n - 1)
        a_ret = (asi_d[-1][1] / asi_d[-1 - span][1] - 1) * 100
        s_ret = (closes[-1] / closes[-1 - span] - 1) * 100
        t["rs"] = (s_ret - a_ret, span)
    # volatility and Bollinger position
    if n >= 21:
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(max(1, n - 60), n)]
        mu = sum(rets) / len(rets)
        t["vol"] = math.sqrt(sum((x - mu) ** 2 for x in rets) / max(1, len(rets) - 1)) * math.sqrt(252) * 100
        w = closes[-20:]
        m = sum(w) / 20
        sd = math.sqrt(sum((x - m) ** 2 for x in w) / 19)
        t["boll"] = ((p - (m - 2 * sd)) / (4 * sd) * 100) if sd else 50
    # max drawdown over stored history (up to a year)
    peak, dd = closes[max(0, n - 252)], 0
    for c in closes[max(0, n - 252):]:
        peak = max(peak, c)
        dd = min(dd, (c / peak - 1) * 100)
    t["mdd"] = dd if n > 20 else None
    # volume trend: last 20 days vs the 20 before
    if n >= 40:
        v1 = sum(r.get("volume") or 0 for r in rows[-20:]) / 20
        v0 = sum(r.get("volume") or 0 for r in rows[-40:-20]) / 20
        t["vol_trend"] = (v1 / v0 - 1) * 100 if v0 else None
    sup, res = swing_levels(rows) if n >= 30 else ([], [])
    t["supports"] = sorted([lv for lv in sup if lv[0] < p], key=lambda x: -x[0])[:2]
    t["resists"] = sorted([lv for lv in res if lv[0] > p], key=lambda x: x[0])[:2]

    # score: each check is one point, only checks with enough data count
    checks = []
    def chk(name, ok, why):
        if ok is not None:
            checks.append((name, bool(ok), why))
    chk("Trend", a["trend"] == "Uptrend" if a["trend"] != "Building history" else None, f"trend is {a['trend'].lower()}")
    chk("Above 200-day average", p > a["m200"] if a.get("m200") else None,
        f"price {money(p)} vs 200-day {money(a.get('m200'))}")
    chk("50-day above 200-day", a["m50"] > a["m200"] if a.get("m50") and a.get("m200") else None, "long-term averages aligned")
    chk("Above 50-day average", p > a["m50"] if a.get("m50") else None, f"50-day {money(a.get('m50'))}")
    chk("Healthy RSI (40–70)", 40 <= a["rsi"] <= 70 if a.get("rsi") is not None else None, f"RSI {a['rsi']:.0f}" if a.get("rsi") is not None else "")
    chk("MACD above signal", a["macd"] > a["macds"] if a.get("macd") is not None and a.get("macds") is not None else None, "short-term momentum")
    chk("3-month return positive", t["ret"]["3 months"] > 0 if t["ret"]["3 months"] is not None else None, pct(t["ret"]["3 months"]))
    chk("Beating the ASI", t["rs"][0] > 0 if t["rs"] else None, f"{pct(t['rs'][0])} vs the index over {t['rs'][1]} days" if t["rs"] else "")
    chk("Not near its 52-week high", a["from_hi"] < -5 if a.get("from_hi") is not None else None,
        f"{abs(a['from_hi']):.1f}% below the high" if a.get("from_hi") is not None else "")
    chk("Liquid enough to trade", a["liquid"], f"{big(a['adv'])} a day on average")
    t["checks"] = checks
    t["score"] = round(sum(1 for c in checks if c[1]) / len(checks) * 10, 1) if len(checks) >= 3 else None
    return t


# ------------------------------------------------------------------ fundamentals
def gemini_json(parts, deadline):
    last = None
    for model in GEMINI_MODELS:
        for attempt in range(3):
            left = deadline - time.time()
            if left < 20:
                raise RuntimeError(f"AI busy (last: {last})")
            try:
                r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                  headers={"x-goog-api-key": GEMINI_KEY}, timeout=min(120, left),
                                  json={"contents": [{"role": "user", "parts": parts}],
                                        "generationConfig": {"responseMimeType": "application/json", "temperature": 0}})
            except requests.RequestException as e:
                last = f"{model}: {type(e).__name__}"
                continue
            if r.status_code == 200:
                try:
                    txt = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
                    return json.loads(re.sub(r"^```(?:json)?|```$", "", txt.strip()).strip()), model
                except Exception as e:
                    last = f"{model}: unusable answer ({type(e).__name__})"
                    continue
            last = f"{model}: HTTP {r.status_code} {r.text[:120]}"
            if r.status_code == 429 and "quota" in r.text.lower():
                break
            if r.status_code in (429, 500, 503):
                time.sleep(min(10 * (attempt + 1), max(0, deadline - time.time() - 20)))
                continue
            break
    raise RuntimeError(f"AI failed ({last})")


EXTRACT = """You are a careful financial analyst. This PDF is a Nigerian listed company's financial statements (IFRS).
Use the CONSOLIDATED (Group) columns if both Group and Company columns exist; otherwise the Company figures.
Use the CURRENT-PERIOD column for "current" fields and the same period of the PRIOR year for "_prior" fields
(for a 9-month report: 9 months this year vs 9 months last year, not the 3-month quarter columns).
Numbers exactly as printed, without commas. A number in brackets, e.g. (1,234), is NEGATIVE: return -1234.
Use null for anything not in the document. Do not calculate anything.
Return JSON only:
{
 "company": "...", "period_label": "e.g. 9 months to 30 September 2026", "period_end": "YYYY-MM-DD",
 "months": 3|6|9|12, "audited": true|false, "basis": "group"|"company",
 "unit": "naira"|"thousands"|"millions"|"billions"   (the unit printed with the statements: N'000 = thousands, N'm = millions),
 "industry": "bank"|"insurance"|"other",
 "revenue": revenue (banks: gross earnings; insurers: insurance revenue or gross premium written), "revenue_prior": ...,
 "profit_before_tax": ..., "profit_before_tax_prior": ..., "income_tax": tax expense (positive number if a charge),
 "profit_after_tax": profit for the period (total), "profit_after_tax_prior": ...,
 "profit_owners": profit attributable to owners/equity holders of the parent, "profit_owners_prior": ...,
 "fx_gain_loss": net foreign exchange gain (+) or loss (-) included in profit, if shown,
 "one_off_items": other exceptional / non-recurring items included in profit (e.g. fair value or revaluation gains, impairment write-backs), if shown,
 "eps": basic EPS for the period as printed, "eps_unit": "kobo"|"naira",
 "total_assets": ..., "total_equity": total equity (incl. non-controlling interests), "total_liabilities": ...,
 "equity_owners": equity attributable to owners of the parent,
 "borrowings": loans, borrowings and debt securities issued (banks: debt securities and borrowings only, NOT deposits),
 "cash": ..., "current_assets": ..., "current_liabilities": ..., "operating_cash_flow": ...,
 "interest_income": ..., "interest_expense": ..., "net_interest_income": ..., "net_interest_income_prior": ...,
 "operating_income": banks: total operating income, "operating_expenses": total operating expenses (positive),
 "loans_to_customers": ..., "customer_deposits": ...,
 "capital_adequacy_pct": capital adequacy ratio in % if stated, "npl_pct": non-performing loan ratio in % if stated,
 "dividend_per_share": dividend declared per share for the period if stated, "dividend_unit": "kobo"|"naira",
 "evidence": {"revenue": {"page": n, "line": "the printed line, copied exactly"}, "profit_after_tax": {...},
              "total_equity": {...}, "total_assets": {...}, "total_liabilities": {...}},
 "notes": "one short sentence on anything unusual (restated, loss-making, going concern, big FX or one-off items)"
}"""

STALE_DAYS = 150                      # results older than this get an "old results" warning


def unit_mult(u):
    return {"naira": 1, "thousands": 1e3, "millions": 1e6, "billions": 1e9}.get(str(u or "").lower(), None)


def pdf_pages(data):
    try:
        from pypdf import PdfReader
        rd = PdfReader(io.BytesIO(data))
        return [(pg.extract_text() or "") for pg in rd.pages[:80]]
    except Exception:
        return []


def number_forms(v):
    v = abs(v)
    forms = {f"{v:,.0f}", f"{v:.0f}"}
    if v != int(v):
        forms |= {f"{v:,.2f}", f"{v:,.1f}", f"{v:.2f}"}
    return {f for f in forms if len(f) >= 3}


def appears(value, text):
    """Is this printed figure in the text (commas, brackets and spacing allowed for)?"""
    if value is None or not text:
        return None
    flat = re.sub(r"\s+", "", text)
    return any(f in flat for f in number_forms(value))


def sign_ok(value, line):
    """A negative figure should be printed in brackets or with a minus sign on its evidence line, and vice versa."""
    if value is None or not line:
        return None
    for f in number_forms(value):
        i = line.replace(" ", "").find(f)
        if i >= 0:
            s = line.replace(" ", "")
            neg = (i > 0 and s[i - 1] in "(-–")
            return neg == (value < 0)
    return None


def sha(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()[:16]


LEDGER = "data/ledger.json"


def ledger_set(url, **kw):
    lg = R.load_json(LEDGER, {})
    e = lg.get(url, {})
    e.update(kw, updated=R.today_lagos())
    lg[url] = e
    R.save_json(LEDGER, lg)
    return e


def from_filing(sym, filing, cache):
    global _READS_LEFT
    if filing["url"] in cache:
        return cache[filing["url"]]
    lg = R.load_json(LEDGER, {}).get(filing["url"], {})
    if lg.get("status") == "needs_review":
        raise RuntimeError("this filing failed to read 3 times and is waiting for manual review")
    if lg.get("next_try") and lg["next_try"] > R.today_lagos():
        raise Deferred(f"retrying after {lg['next_try']}")
    if _READS_LEFT is not None:
        if _READS_LEFT <= 0:
            raise Deferred("tonight's reading allowance is used up")
        _READS_LEFT -= 1
    if not GEMINI_KEY:
        raise RuntimeError("GEMINI_API_KEY secret missing, so the results PDF can't be read")
    try:
        r = requests.get(filing["url"], timeout=90, headers=R.UA)
        if r.status_code != 200 or not r.content[:5].startswith(b"%PDF"):
            raise RuntimeError(f"couldn't download the results PDF (HTTP {r.status_code})")
        if len(r.content) > MAX_PDF_MB * 1e6:
            raise RuntimeError(f"results PDF is too large to read ({len(r.content) / 1e6:.0f} MB)")
        pages = pdf_pages(r.content)
        data, model = gemini_json([{"inline_data": {"mime_type": "application/pdf",
                                                    "data": base64.b64encode(r.content).decode()}},
                                   {"text": EXTRACT}], time.time() + GEMINI_BUDGET_SECONDS)
    except Deferred:
        raise
    except Exception as e:
        tries = lg.get("tries", 0) + 1
        nxt = (datetime.strptime(R.today_lagos(), "%Y-%m-%d") + timedelta(days=2 ** (tries - 1))).strftime("%Y-%m-%d")
        ledger_set(filing["url"], sym=sym, title=filing["title"], tries=tries, error=str(e)[:150],
                   status="needs_review" if tries >= 3 else "failed_retry", next_try=nxt)
        raise
    data["_model"], data["_title"], data["_date"], data["_url"], data["_sym"] = model, filing["title"], filing["date"], filing["url"], sym
    data["_sha"] = sha(r.content)
    text = " ".join(pages)
    data["_has_text"] = bool(text.strip())
    # text-layer check of the key figures, and of each evidence line
    keys = ["revenue", "profit_after_tax", "total_equity", "total_assets", "total_liabilities"]
    data["_textcheck"] = {k: appears(R.num(data.get(k)), text) for k in keys if data.get(k) is not None} if data["_has_text"] else None
    ev = data.get("evidence") if isinstance(data.get("evidence"), dict) else {}
    evc = {}
    for k, e in ev.items():
        if not isinstance(e, dict) or R.num(data.get(k)) is None:
            continue
        line, page = str(e.get("line") or ""), e.get("page")
        in_line = appears(R.num(data.get(k)), line)
        on_page = None
        if data["_has_text"] and isinstance(page, int) and 0 < page <= len(pages):
            on_page = appears(R.num(data.get(k)), pages[page - 1])
        evc[k] = {"page": page, "line": line[:160], "in_line": in_line, "on_page": on_page,
                  "sign": sign_ok(R.num(data.get(k)), line)}
    data["_evidence"] = evc
    cache[filing["url"]] = data
    return data


def accounting_checks(x, m, mcap):
    """Checks the AI can't talk its way past. Returns (problems that block use, softer flags)."""
    g = lambda k: (R.num(x.get(k)) * m) if (m and R.num(x.get(k)) is not None) else None
    block, flags = [], []
    assets, eq, liab = g("total_assets"), g("total_equity"), g("total_liabilities")
    if assets and eq is not None and liab is not None:
        gap = abs(assets - (eq + liab)) / assets
        if gap > 0.02:
            block.append(f"balance sheet doesn't add up: assets ≠ equity + liabilities (off by {gap * 100:.1f}%)")
    pbt, pat, tax = g("profit_before_tax"), g("profit_after_tax"), g("income_tax")
    if pbt is not None and pat is not None:
        if pbt > 0 and pat > pbt * 1.02 and not (tax is not None and tax < 0):
            flags.append("profit after tax is higher than profit before tax (tax credit?)")
        if (pbt > 0 > pat or pbt < 0 < pat) and tax is not None and abs(tax) < abs(pbt - pat) * 0.5:
            block.append("profit before and after tax have opposite signs without a matching tax figure (sign misread?)")
    rev = g("revenue")
    if mcap and eq and eq > 0:
        pb = mcap / eq
        if pb < 0.03 or pb > 150:
            block.append(f"price-to-book of {pb:.3f}x is implausible: the unit (₦/₦'000/₦m) was probably misread")
    if mcap and rev and rev > 0 and not (0.003 <= mcap / rev <= 300):
        block.append("market value vs revenue is implausible: the unit was probably misread")
    for k, e in (x.get("_evidence") or {}).items():
        if e.get("sign") is False:
            block.append(f"{k.replace('_', ' ')}: sign doesn't match the printed line (bracket = negative)")
        if e.get("in_line") is False:
            flags.append(f"{k.replace('_', ' ')}: figure not found on its evidence line")
    return block, flags


def fundamentals(sym, a, info):
    cache = R.load_json(FUND_CACHE, {})
    f = {"source": None, "warnings": [], "filings": [], "flags": []}
    price, mcap = a["p"], info.get("mcap") or a.get("mcap")
    shares = mcap / price if mcap and price else None
    f["mcap"], f["shares"] = mcap, shares
    bank = bool(re.search(r"bank", str(info.get("sector", "")), re.I)) or "bank" in str(info.get("name", "")).lower()
    insurer = bool(re.search(r"insur", str(info.get("sector", "")) + " " + str(info.get("name", "")), re.I))

    prof = from_profile(sym)
    filing, others = None, []
    try:
        filing, others = latest_results_filing(sym, info.get("name", sym))
    except Exception as e:
        f["warnings"].append(f"filings unavailable: {str(e)[:80]}")
    f["filings"] = others

    if prof and (prof.get("eps_ttm") or prof.get("pb")):
        f["source"] = prof["source"]
        eps = prof.get("eps_ttm")
        f["pe"] = price / eps if eps and eps > 0 else None
        f["eps"] = eps
        f["pb"] = prof.get("pb") or (mcap / prof["equity"] if mcap and prof.get("equity") else None)
        f["roe"] = (eps * shares / prof["equity"] * 100) if eps and shares and prof.get("equity") and prof["equity"] > 0 else None
        f["de"], f["cr"] = prof.get("de"), prof.get("cr")
        f["dy"] = prof.get("dy") if prof.get("dy") is not None else (prof["div_ttm"] / price * 100 if prof.get("div_ttm") else None)
        f["period"], f["status"] = "trailing 12 months", "verified"
    x = None
    if filing:
        try:
            x = from_filing(sym, filing, cache)
            R.save_json(FUND_CACHE, cache)
        except Deferred:
            raise
        except Exception as e:
            f["warnings"].append(f"couldn't read the latest results ({str(e)[:120]})")
    if x and x.get("company") and not belongs(sym, info.get("name", sym), x.get("company")):
        f["warnings"].append(f"the results PDF appears to be for '{x.get('company')}', not {sym}, so it wasn't used")
        ledger_set(x["_url"], sym=sym, title=x["_title"], status="rejected_mismatch", sha=x.get("_sha"))
        x = None
    if x:
        m = unit_mult(x.get("unit"))
        months = x.get("months") if x.get("months") in (3, 6, 9, 12) else None
        g = lambda k: (R.num(x.get(k)) * m) if (m and R.num(x.get(k)) is not None) else None
        bank = bank or x.get("industry") == "bank"
        insurer = insurer or x.get("industry") == "insurance"
        rev, rev0 = g("revenue"), g("revenue_prior")
        pat_total, pat0_total = g("profit_after_tax"), g("profit_after_tax_prior")
        pat = g("profit_owners") if g("profit_owners") is not None else pat_total       # owners of the parent first
        pat0 = g("profit_owners_prior") if g("profit_owners_prior") is not None else pat0_total
        pbt, fx, oneoff = g("profit_before_tax"), g("fx_gain_loss"), g("one_off_items")
        eq = g("equity_owners") if g("equity_owners") is not None else g("total_equity")
        assets, debt, cash = g("total_assets"), g("borrowings"), g("cash")
        ca, cl, ocf = g("current_assets"), g("current_liabilities"), g("operating_cash_flow")
        block, soft = accounting_checks(x, m, mcap)
        if not m:
            block.append("the statement's unit (₦, ₦'000, ₦m) wasn't clear")
        tc = x.get("_textcheck")
        if tc is None:
            text_note = "scanned PDF (no text layer): figures matched only by the accounting checks"
        else:
            miss = [k.replace("_", " ") for k, ok in tc.items() if ok is False]
            text_note = "key figures found in the PDF text ✓" if not miss else f"not found in the PDF text: {', '.join(miss)}"
            if len(miss) >= 2:
                block.append("several figures couldn't be matched to the PDF text")
        balance_tested = bool(assets and x.get("total_equity") is not None and x.get("total_liabilities") is not None)
        if block:
            status = "rejected"
        elif tc is None and not balance_tested:
            status = "unverified"
        elif tc is None or soft or any(ok is False for ok in (tc or {}).values()):
            status = "partly verified"
        else:
            status = "verified"
        eps_raw = R.num(x.get("eps"))
        eps_n = (eps_raw / 100 if str(x.get("eps_unit", "kobo")).lower() == "kobo" else eps_raw) if eps_raw is not None else None
        check_eps = None
        if eps_n and pat and shares:
            check_eps = abs((pat / shares) / eps_n - 1) < 0.2
            if not check_eps and not block:
                soft.append(f"reported EPS ₦{eps_n:.2f} differs from profit ÷ shares (₦{pat / shares:.2f}): "
                            "the share count may have changed (bonus/rights)")
        period_end = str(x.get("period_end") or "")[:10]
        age = None
        try:
            age = (datetime.strptime(R.today_lagos(), "%Y-%m-%d") - datetime.strptime(period_end, "%Y-%m-%d")).days
        except Exception:
            pass
        f["results"] = {"title": x["_title"], "date": x["_date"], "label": x.get("period_label"), "months": months,
                        "period_end": period_end, "age_days": age, "audited": x.get("audited"),
                        "basis": x.get("basis") or x.get("group_or_company"), "notes": x.get("notes"), "url": x["_url"],
                        "rev": rev, "rev0": rev0, "pat": pat, "pat0": pat0, "pat_total": pat_total, "pbt": pbt,
                        "fx": fx, "oneoff": oneoff, "eq": eq, "assets": assets, "debt": debt, "cash": cash, "ocf": ocf,
                        "evidence": {k: {"page": e.get("page"), "line": e.get("line")} for k, e in (x.get("_evidence") or {}).items()}}
        f["status"], f["check_text"], f["check_eps"] = (f.get("status") or status) if f.get("source") else status, text_note, check_eps
        f["flags"] += [] if block else soft
        ledger_set(x["_url"], sym=sym, title=x["_title"], period=x.get("period_label"), sha=x.get("_sha"),
                   status=status, problems=block[:3], tries=0, next_try=None)
        if block:
            f["warnings"].append("figures not used: " + "; ".join(block[:3]))
        if age is not None and age > STALE_DAYS:
            f["flags"].append(f"these results are {age // 30} months old: newer ones may not be filed yet")
        usable = status in ("verified", "partly verified")
        if usable and months and pat is not None and not f.get("source"):
            ann = 12 / months
            f["source"] = f"results: {x.get('period_label') or x['_title']}"
            f["period"] = (f"annualised from {months} months" if months != 12 else "full year")
            f["eps"] = pat * ann / shares if shares else None
            f["pe"] = mcap / (pat * ann) if mcap and pat > 0 else None
            f["pb"] = mcap / eq if mcap and eq and eq > 0 else None
            f["roe"] = pat * ann / eq * 100 if eq and eq > 0 else None
            f["de"] = debt / eq if debt is not None and eq and eq > 0 else None
            f["cr"] = ca / cl if ca and cl else None
            dps_raw = R.num(x.get("dividend_per_share"))
            if dps_raw:
                dps = dps_raw / 100 if str(x.get("dividend_unit", "kobo")).lower() == "kobo" else dps_raw
                f["dy"] = dps / price * 100
        if usable:
            f["margin"] = pat / rev * 100 if rev and pat is not None else None
            f["rev_g"] = (rev / rev0 - 1) * 100 if rev and rev0 and rev0 > 0 else None
            f["pat_g"] = (pat / pat0 - 1) * 100 if pat is not None and pat0 and pat0 > 0 else None
            f["cash_q"] = ocf / pat if ocf is not None and pat and pat > 0 else None
            f["eq_assets"] = eq / assets * 100 if eq and assets else None
            if eq is not None and eq <= 0:
                f["flags"].append("⚠️ negative equity: liabilities exceed assets, so P/B, ROE and debt/equity don't apply")
            if pat is not None and pat < 0:
                f["flags"].append("⚠️ loss-making in this period")
            if pbt and pbt > 0 and fx is not None and abs(fx) / pbt > 0.3:
                f["flags"].append(f"FX {'gains' if fx > 0 else 'losses'} are {abs(fx) / pbt * 100:.0f}% of profit before tax: "
                                  "profit depends heavily on the naira's moves")
            if pbt is not None:
                f["underlying_pbt"] = pbt - (fx or 0) - (oneoff or 0)
            if bank:
                oi, opex = g("operating_income"), g("operating_expenses")
                f["cti"] = abs(opex) / oi * 100 if opex and oi and oi > 0 else None
                loans, dep = g("loans_to_customers"), g("customer_deposits")
                f["ldr"] = loans / dep * 100 if loans and dep else None
                nii, nii0 = g("net_interest_income"), g("net_interest_income_prior")
                if nii is None and g("interest_income") is not None and g("interest_expense") is not None:
                    nii = g("interest_income") - abs(g("interest_expense"))
                f["nii_g"] = (nii / nii0 - 1) * 100 if nii and nii0 and nii0 > 0 else None
                f["car"], f["npl"] = R.num(x.get("capital_adequacy_pct")), R.num(x.get("npl_pct"))
    elif not f.get("source") and not f["warnings"]:
        f["warnings"].append("no recent results filing found for this stock")

    # checklist (sector-aware)
    checks = []
    def chk(name, ok, why):
        if ok is not None:
            checks.append((name, bool(ok), why))
    if f.get("source"):
        chk("Profitable", (f.get("pe") or 0) > 0 or (f.get("roe") or 0) > 0, "positive earnings")
        chk("P/E under 10", f["pe"] < 10 if f.get("pe") else None, f"P/E {ratio(f.get('pe'))}")
        chk("P/B under 1.5", f["pb"] < 1.5 if f.get("pb") else None, f"P/B {ratio(f.get('pb'))}")
        chk("ROE above 15%", f["roe"] > 15 if f.get("roe") is not None else None, f"ROE {f['roe']:.1f}%" if f.get("roe") is not None else "")
        chk(f"Profit growing faster than inflation ({INFLATION_PCT:.1f}%)", f["pat_g"] > INFLATION_PCT if f.get("pat_g") is not None else None,
            f"profit {pct(f.get('pat_g'))} y/y")
        chk("Revenue growing", f["rev_g"] > 0 if f.get("rev_g") is not None else None, f"revenue {pct(f.get('rev_g'))} y/y")
        if bank:
            chk("Cost-to-income under 55%", f["cti"] < 55 if f.get("cti") is not None else None, f"cost-to-income {f['cti']:.0f}%" if f.get("cti") is not None else "")
            chk("Net interest income growing", f["nii_g"] > 0 if f.get("nii_g") is not None else None, f"net interest income {pct(f.get('nii_g'))} y/y")
            chk("Bad loans (NPL) under 5% (CBN limit)", f["npl"] < 5 if f.get("npl") is not None else None, f"NPL {f['npl']:.1f}%" if f.get("npl") is not None else "")
            chk("Capital adequacy 15%+", f["car"] >= 15 if f.get("car") is not None else None, f"CAR {f['car']:.1f}%" if f.get("car") is not None else "")
            chk("Equity above 8% of assets", f["eq_assets"] > 8 if f.get("eq_assets") else None, f"equity/assets {f['eq_assets']:.1f}%" if f.get("eq_assets") else "")
        elif insurer:
            chk("Equity above 20% of assets", f["eq_assets"] > 20 if f.get("eq_assets") else None, f"equity/assets {f['eq_assets']:.1f}%" if f.get("eq_assets") else "")
            chk("Cash backs profit", f["cash_q"] > 0.8 if f.get("cash_q") is not None else None,
                f"operating cash flow {f['cash_q']:.1f}x profit" if f.get("cash_q") is not None else "")
        else:
            chk("Debt under 1x equity", f["de"] < 1 if f.get("de") is not None else None, f"debt/equity {ratio(f.get('de'), 2)}")
            chk("Current ratio above 1", f["cr"] > 1 if f.get("cr") else None, f"current ratio {ratio(f.get('cr'), 2)}")
            chk("Cash backs profit", f["cash_q"] > 0.8 if f.get("cash_q") is not None else None,
                f"operating cash flow {f['cash_q']:.1f}x profit" if f.get("cash_q") is not None else "")
        chk("Dividend yield above 5%", f["dy"] > 5 if f.get("dy") is not None else None, f"yield {f['dy']:.1f}%" if f.get("dy") is not None else "")
        if f.get("underlying_pbt") is not None and f["results"].get("pbt") and (f["results"].get("fx") or f["results"].get("oneoff")):
            chk("Profit not reliant on FX or one-offs", f["underlying_pbt"] >= 0.7 * f["results"]["pbt"],
                f"underlying profit before tax {big(f['underlying_pbt'])} vs reported {big(f['results']['pbt'])}")
    f["checks"] = checks
    f["score"] = round(sum(1 for c in checks if c[1]) / len(checks) * 10, 1) if len(checks) >= 4 else None
    f["bank"], f["insurer"] = bank, insurer
    return f


STOP = {"plc", "nigeria", "nig", "limited", "ltd", "group", "holdings", "holding", "the", "and", "of", "company", "co", "&"}


def name_words(name):
    return {w for w in re.findall(r"[a-z0-9]+", str(name).lower()) if w not in STOP and len(w) > 2}


def belongs(sym, name, *texts):
    """Does this filing / extracted statement belong to this stock? Matches the symbol or a distinctive name word."""
    blob = " ".join(str(t) for t in texts).lower()
    return sym.lower() in blob.replace(" ", "") or bool(name_words(name) & set(re.findall(r"[a-z0-9]+", blob)))


def latest_results_filing(sym, name=""):
    d, _ = R.ngn("/disclosures", {"symbol": sym, "limit": 50})
    rows = R.find_list(d)
    rows = [x for x in rows if not x.get("symbol") or str(x.get("symbol")).upper() == sym]
    rows = [x for x in rows if x.get("symbol") or belongs(sym, name, x.get("title"), x.get("company"), x.get("company_name"))]
    out = []
    for x in rows:
        title = f"{x.get('title', '')} {x.get('submission_type', '')}"
        url = x.get("document_url") or x.get("url") or x.get("pdf_url")
        if url and RESULTS_WORDS.search(title) and not NOT_RESULTS.search(x.get("title", "")):
            out.append({"title": x.get("title", "").strip(), "date": str(x.get("disclosed_at") or x.get("date") or "")[:10],
                        "url": url, "type": x.get("submission_type")})
    others = [{"title": x.get("title", "").strip(), "date": str(x.get("disclosed_at") or "")[:10]} for x in rows[:8]]
    out.sort(key=lambda r: r["date"], reverse=True)
    return (out[0] if out else None), others


def from_profile(sym):
    """Paid plans only: NGN Market's company profile. Returns None on a free key."""
    global _PROFILE_OK
    if _PROFILE_OK is False:
        return None
    try:
        d, _ = R.ngn(f"/companies/{sym}")
        _PROFILE_OK = True
    except RuntimeError as e:
        if " 401" in str(e) or " 403" in str(e) or "plan" in str(e).lower():
            _PROFILE_OK = False
            return None
        raise
    if not isinstance(d, dict):
        return None
    g = lambda *ks: next((R.num(d.get(k)) for k in ks if d.get(k) is not None), None)
    return {"source": "NGN Market company profile", "eps_ttm": g("ttm_eps"), "equity": g("shareholders_equity"),
            "div_ttm": g("ttm_dividends"), "pb": g("pb_ratio"), "de": g("de_ratio"), "cr": g("current_ratio"),
            "dy": g("dividend_yield"), "mcap": g("market_cap"), "price": g("current_price", "price")}


# ------------------------------------------------------------------ chart image
def chart_png(sym, rows, a):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.dates import DateFormatter
    except Exception:
        return None
    rows = rows[-260:]
    if len(rows) < 5:
        return None
    d = [datetime.strptime(r["date"], "%Y-%m-%d") for r in rows]
    c = [r["close"] for r in rows]
    full = [r["close"] for r in R.load_prices().get(sym, rows)]
    off = len(full) - len(c)
    def tail(xs):
        return xs[off:] if off >= 0 else xs
    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(9, 5.6), dpi=130, sharex=True, gridspec_kw={"height_ratios": [3.2, 1]})
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False); ax2.spines[spine].set_visible(False)
    ax.plot(d, c, color="#1E3A2F", lw=2, label="Close")
    for n_, col in ((20, "#B8873B"), (50, "#2F6FA3"), (200, "#C2553D")):
        mv = tail(R.sma(full, n_))
        if any(v is not None for v in mv):
            ax.plot(d, [v if v is not None else float("nan") for v in mv], color=col, lw=1.6, label=f"{n_}-day avg")
    for lv, lab in ((a["hi"], "52-week high"), (a["lo"], "52-week low")):
        ax.axhline(lv, color="#999", lw=1, ls="--")
        ax.text(d[0], lv, f" {lab} ₦{lv:,.2f}", va="bottom", fontsize=8, color="#555")
    ax.set_title(f"{sym}  ₦{a['p']:,.2f}  ({a['n']})", loc="left", fontsize=12, color="#1E3A2F", fontweight="bold")
    ax.legend(loc="upper left", fontsize=8, frameon=False, ncol=4, bbox_to_anchor=(0, -0.02))
    ax.grid(axis="y", color="#EEE8DC")
    r14 = tail(R.rsi(full))
    ax2.plot(d, [v if v is not None else float("nan") for v in r14], color="#2F6FA3", lw=1.4)
    for lv in (30, 70):
        ax2.axhline(lv, color="#ccc", lw=0.8, ls="--")
    ax2.set_ylim(0, 100); ax2.set_ylabel("RSI", fontsize=8)
    ax2.xaxis.set_major_formatter(DateFormatter("%b %y"))
    fig.text(0.99, 0.01, "NGX Radar · education only, not advice", ha="right", fontsize=7, color="#888")
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return buf.getvalue()


# ------------------------------------------------------------------ report
def report(sym, hist, asi, info_all):
    rows = hist.get(sym, [])
    info = info_all.get(sym, {})
    if not rows:
        return f"❓ {sym}: no prices stored yet.", None
    a = R.analyse_stock(sym, rows, info)
    t = technical(sym, rows, a, asi)
    try:
        f = fundamentals(sym, a, info)
    except Exception as e:                      # never lose the technical report because of the fundamentals
        f = {"warnings": [f"fundamentals unavailable this time ({type(e).__name__}: {str(e)[:100]})"], "checks": [],
             "filings": [], "source": None}
    L = [f"🔬 {sym} — {a['n']}", f"{a['sec']} · {money(a['p'])} ({pct(a.get('chg'), 2)}) on {a['d']}"
         + (f" · market cap {big(f['mcap'])}" if f.get("mcap") else "")]
    if a.get("ca"):
        L.append(f"⚠️ Price gap on {a['ca']} beyond the ±10% daily limit: likely a bonus, split or rights issue. "
                 "Older prices aren't comparable, so read the technicals with care.")
    # technical
    L.append("\n📈 TECHNICAL" + (f"  (score {t['score']}/10)" if t["score"] is not None else ""))
    L.append(f"52-week range ({a['src52']}): {money(a['lo'])} – {money(a['hi'])}. Price is {a['from_lo']:.1f}% above the low "
             f"and {abs(a['from_hi']):.1f}% below the high ({a['pos']:.0f}% of the way up the range).")
    rr = [f"{k} {pct(v)}" for k, v in t["ret"].items() if v is not None]
    if rr:
        L.append("Returns: " + ", ".join(rr))
    if a["trend"] == "Building history":
        L.append(f"Trend, averages and RSI need more stored history ({t['days']} days so far; 50+ for the trend).")
    else:
        L.append(f"Trend: {a['trend']}. 20/50/200-day averages {money(a['m20'])} / {money(a['m50'])} / {money(a.get('m200'))}.")
    if a.get("rsi") is not None:
        state = "oversold" if a["rsi"] < 30 else "overbought" if a["rsi"] > 70 else "neutral"
        L.append(f"RSI {a['rsi']:.0f} ({state}). MACD {'above' if (a.get('macd') or 0) > (a.get('macds') or 0) else 'below'} its signal line.")
    if t.get("vol") is not None:
        L.append(f"Volatility {t['vol']:.0f}% a year; biggest fall from a peak in the period {t['mdd']:.1f}%. "
                 f"Normal daily swing (ATR) {money(a.get('atr'))}.")
    if t.get("rs"):
        L.append(f"Vs the All-Share Index over {t['rs'][1]} days: {pct(t['rs'][0])} {'(outperforming)' if t['rs'][0] > 0 else '(underperforming)'}.")
    if t.get("vol_trend") is not None:
        L.append(f"Volume, last 20 days vs the 20 before: {pct(t['vol_trend'], 0)}.")
    if t["supports"] or t["resists"]:
        L.append("Levels from recent turning points: support " + (", ".join(money(x[0]) for x in t["supports"]) or "none below")
                 + "; resistance " + (", ".join(money(x[0]) for x in t["resists"]) or "none above"))
    L.append(f"Liquidity: {big(a['adv'])} traded a day on average" + ("" if a["liquid"] else " ⚠️ thin: hard to buy or sell in size"))
    for name, ok, why in t["checks"]:
        L.append(f"  {'✅' if ok else '❌'} {name}" + (f": {why}" if why else ""))
    # fundamental
    L.append("\n📊 FUNDAMENTAL" + (f"  (score {f['score']}/10)" if f.get("score") is not None else ""))
    res = f.get("results")
    if res:
        badge = {"verified": "✅ verified", "partly verified": "🟡 partly verified", "unverified": "⚠️ unverified",
                 "rejected": "❌ rejected"}.get(f.get("status"), f.get("status") or "")
        L.append(f"Filing: {res.get('label') or res['title']} ({'audited' if res.get('audited') else 'unaudited'}, "
                 f"{res.get('basis') or 'group'} figures), filed {res.get('date')}. Data check: {badge}.")
    if f.get("source"):
        L.append(f"Ratios from: {f['source']}" + (f", {f['period']}" if f.get("period") else ""))
        if res and res.get("rev") is not None and f.get("status") in ("verified", "partly verified"):
            L.append(f"Revenue {big(res['rev'])} ({pct(f.get('rev_g'))} y/y); profit to shareholders {big(res['pat'])} "
                     f"({pct(f.get('pat_g'))} y/y)" + (f"; margin {f['margin']:.1f}%" if f.get("margin") is not None else "") + ".")
            if f.get("underlying_pbt") is not None and (res.get("fx") or res.get("oneoff")):
                L.append(f"Profit before tax {big(res.get('pbt'))}, of which FX {big(res.get('fx'))} and one-offs {big(res.get('oneoff'))}: "
                         f"underlying {big(f['underlying_pbt'])}.")
            L.append(f"Balance sheet: equity {big(res.get('eq'))}, total assets {big(res.get('assets'))}"
                     + (f", borrowings {big(res.get('debt'))}" if res.get("debt") is not None else "")
                     + (f", cash {big(res.get('cash'))}" if res.get("cash") is not None else "") + ".")
        vals = [("P/E", ratio(f.get("pe"))), ("P/B", ratio(f.get("pb"))), ("ROE", f"{f['roe']:.1f}%" if f.get("roe") is not None else "—"),
                ("EPS", money(f.get("eps"))), ("Dividend yield", f"{f['dy']:.1f}%" if f.get("dy") is not None else "—")]
        if f.get("bank"):
            vals += [("Cost-to-income", f"{f['cti']:.0f}%" if f.get("cti") is not None else "—"),
                     ("Loan-to-deposit", f"{f['ldr']:.0f}%" if f.get("ldr") is not None else "—"),
                     ("CAR", f"{f['car']:.1f}%" if f.get("car") is not None else "—"), ("NPL", f"{f['npl']:.1f}%" if f.get("npl") is not None else "—")]
        elif not f.get("insurer"):
            vals += [("Debt/equity", ratio(f.get("de"), 2)), ("Current ratio", ratio(f.get("cr"), 2))]
        L.append(" · ".join(f"{k} {v}" for k, v in vals))
        if f.get("pe") and f["pe"] > 0:
            L.append(f"Earnings yield {100 / f['pe']:.1f}% (compare with what a Treasury bill pays risk-free).")
        if f.get("check_text"):
            L.append(f"🧪 {f['check_text']}" + ("; EPS matches profit ÷ shares ✓" if f.get("check_eps") else ""))
        ev = (res or {}).get("evidence") or {}
        if ev:
            L.append("Evidence: " + "; ".join(f"{k.replace('_', ' ')} p.{e.get('page')}: “{str(e.get('line'))[:70]}”"
                                             for k, e in list(ev.items())[:3]))
        for name, ok, why in f["checks"]:
            L.append(f"  {'✅' if ok else '❌'} {name}" + (f": {why}" if why else ""))
        if f.get("bank"):
            L.append("  (Bank: debt and current-ratio tests don't apply; cost, lending and capital tests are used instead.)")
        if res and res.get("notes"):
            L.append(f"Note from the statements: {res['notes']}")
    else:
        L.append("No usable fundamentals this time.")
    for w in f.get("flags", []) + f["warnings"]:
        L.append(w if w.startswith("⚠️") else f"⚠️ {w}")
    if f.get("filings"):
        L.append("Recent filings: " + "; ".join(f"{x['date']} {x['title'][:60]}" for x in f["filings"][:4]))
    # summary
    L.append("\n🧭 WHAT THE NUMBERS SAY")
    L += summary(a, t, f)
    L.append(f"\nRound-trip fees ≈ {R.round_trip_pct():.1f}%, so break-even is about {money(a['p'] * (1 + R.round_trip_pct() / 100))}."
             "\nEducation and research only, not investment advice. Check the filings and talk to a licensed adviser before acting.")
    return "\n".join(L), chart_png(sym, rows, a)


def summary(a, t, f):
    out = []
    ts, fs = t.get("score"), f.get("score")
    if ts is not None:
        out.append(f"• Chart picture: {'strong' if ts >= 7 else 'mixed' if ts >= 4 else 'weak'} ({ts}/10).")
    if fs is not None:
        out.append(f"• Business picture: {'strong' if fs >= 7 else 'mixed' if fs >= 4 else 'weak'} ({fs}/10).")
    if ts is not None and fs is not None:
        if fs >= 7 and ts < 4:
            out.append("• Solid numbers but a weak chart: the market hasn't agreed yet. Value investors watch for the trend to turn.")
        elif fs < 4 and ts >= 7:
            out.append("• Strong chart but weak numbers: the move may be running ahead of the business. Higher risk.")
        elif fs >= 7 and ts >= 7:
            out.append("• Both pictures are strong. The risk is paying too much: check how far it is from the 52-week high.")
        elif fs < 4 and ts < 4:
            out.append("• Both pictures are weak: a low price alone doesn't make it cheap.")
    if a.get("from_lo") is not None and a["from_lo"] < 5:
        out.append("• Close to its 52-week low: could be value or a falling knife; the trend line tells you which way it's still moving.")
    if not a["liquid"]:
        out.append("• Thinly traded: prices can jump on small orders and exits can be slow.")
    if f.get("pat_g") is not None and f["pat_g"] < INFLATION_PCT:
        out.append(f"• Profit is growing slower than inflation ({INFLATION_PCT:.1f}%), so it is shrinking in real terms.")
    return out or ["• Not enough data yet for a summary."]


# ------------------------------------------------------------------ nightly batch for the website
def slim_tech(t):
    """Public data: no score out of 10, only the checklist."""
    return {"ret": t["ret"], "rs": t.get("rs"), "vol": t.get("vol"), "mdd": t.get("mdd"), "vol_trend": t.get("vol_trend"),
            "boll": t.get("boll"), "sup": [round(x[0], 4) for x in t.get("supports", [])],
            "res": [round(x[0], 4) for x in t.get("resists", [])], "checks": t["checks"]}


def slim_fund(f):
    """What is kept per stock between nights (private, in data/). The public copy drops the score."""
    keep = ("source", "period", "status", "pe", "pb", "roe", "eps", "dy", "de", "cr", "margin", "rev_g", "pat_g", "cash_q",
            "eq_assets", "underlying_pbt", "cti", "ldr", "nii_g", "car", "npl", "bank", "insurer", "check_text",
            "check_eps", "checks", "score", "warnings", "flags", "mcap")
    out = {k: f.get(k) for k in keep if f.get(k) is not None}
    if f.get("results"):
        out["results"] = {k: f["results"].get(k) for k in ("title", "date", "label", "months", "period_end", "age_days",
                                                          "audited", "basis", "url", "rev", "rev0", "pat", "pat0", "pbt",
                                                          "fx", "oneoff", "eq", "assets", "debt", "cash", "notes", "evidence")}
    out["filings"] = (f.get("filings") or [])[:4]
    return out


def public_fund(f):
    out = {k: v for k, v in f.items() if k != "score"}
    if out.get("results", {}).get("period_end"):                 # recompute age for tonight
        try:
            out["results"] = dict(out["results"], age_days=(datetime.strptime(R.today_lagos(), "%Y-%m-%d")
                                  - datetime.strptime(out["results"]["period_end"], "%Y-%m-%d")).days)
        except Exception:
            pass
    return out


def site_wording(lines, t, f):
    """Public page: show 'x of y checks' instead of a score out of 10, so it reads as a checklist, not a rating."""
    def count(checks):
        return f"{sum(1 for c in checks if c[1])} of {len(checks)} checks"
    out = []
    for ln in lines:
        if ln.startswith("• Chart picture"):
            ln = re.sub(r"\([\d.]+/10\)", f"({count(t['checks'])})", ln)
        elif ln.startswith("• Business picture"):
            ln = re.sub(r"\([\d.]+/10\)", f"({count(f.get('checks', []))})", ln)
        out.append(ln)
    return out


EVENTS = "data/events.json"
EVENT_WORDS = re.compile(r"dividend|qualification date|closure of register|register of members|bonus|rights issue|"
                         r"share reconstruction|consolidation|scrip", re.I)


def scan_market_filings(info, cache, today):
    """One call: the newest filings across the whole market. Returns symbols with unread results, and records
    dividend / bonus / rights events (used to label price drops)."""
    try:
        frm = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=14)).strftime("%Y-%m-%d")
        d, _ = R.ngn("/disclosures", {"limit": 100, "from": frm})
        rows = R.find_list(d)
    except Exception as e:
        log(f"  market-wide filings unavailable: {e}")
        return set(), 1
    by_name = {s: name_words(v.get("name", "")) for s, v in info.items()}
    def who(x):
        sym = str(x.get("symbol") or "").upper()
        if sym in info:
            return sym
        words = set(re.findall(r"[a-z0-9]+", f"{x.get('company', '')} {x.get('company_name', '')} {x.get('title', '')}".lower()))
        hits = [s for s, w in by_name.items() if w and w <= words] or [s for s, w in by_name.items() if w & words and len(w & words) >= 2]
        return hits[0] if len(hits) == 1 else None
    events = R.load_json(EVENTS, {})
    fresh = set()
    for x in rows:
        sym = who(x)
        if not sym:
            continue
        title, url = str(x.get("title", "")), x.get("document_url") or x.get("url")
        date = str(x.get("disclosed_at") or x.get("date") or "")[:10]
        if RESULTS_WORDS.search(f"{title} {x.get('submission_type', '')}") and not NOT_RESULTS.search(title) and url and url not in cache:
            fresh.add(sym)
        if EVENT_WORDS.search(title):
            lst = events.setdefault(sym, [])
            if not any(e["title"] == title for e in lst):
                lst.append({"date": date, "title": title[:120]})
    cutoff = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=120)).strftime("%Y-%m-%d")
    events = {s: [e for e in v if e["date"] >= cutoff][-5:] for s, v in events.items()}
    R.save_json(EVENTS, {s: v for s, v in events.items() if v})
    return fresh, 1


def finite(obj):
    """Replace NaN/inf with None so the published JSON is always valid."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: finite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [finite(v) for v in obj]
    return obj


def batch():
    """Every night: technical deep dive for all stocks; fundamentals for a priority group (new filings first)."""
    global _READS_LEFT
    _READS_LEFT = BATCH_READS
    stop_at = time.time() + BATCH_MINUTES * 60
    hist, asi, info = R.load_prices(), R.load_asi(), R.companies_info()
    fstate, fres = R.load_json(FUND_STATE, {}), R.load_json(FUND_RESULTS, {})
    cache = R.load_json(FUND_CACHE, {})
    today = R.today_lagos()
    if fstate.get("_batch") == today and os.environ.get("FORCE") != "1":
        log(f"Batch already done for {today}.")
        return
    analysed = {}
    for sym, rows in hist.items():
        if rows:
            try:
                analysed[sym] = R.analyse_stock(sym, rows, info.get(sym, {}))
            except Exception as e:
                log(f"  {sym}: {e}")
    fresh, calls = scan_market_filings(info, cache, today)
    try:
        watched = {str(h.get("symbol", "")).upper() for h in R.watchlist()["holdings"]} | set(R.watchlist()["watch"])
    except Exception:
        watched = set()
    def last(s):
        return fstate.get(s, {}).get("checked", "")
    def days_since(s):
        try:
            return (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(last(s), "%Y-%m-%d")).days
        except Exception:
            return 9999
    def priority(s):
        a = analysed[s]
        if s in fresh:
            return (0, -a["adv"])                                   # just published results
        if s in watched and days_since(s) >= 3:
            return (1, -a["adv"])                                   # your watchlist
        if not last(s):
            return (2 if a["liquid"] else 3, -a["adv"])             # never checked: most traded first
        return (4, last(s), not a["liquid"], -a["adv"])             # then whoever was checked longest ago
    order = sorted(analysed, key=priority)
    checked, reads0, waiting, problems = 0, _READS_LEFT, 0, []
    old = {s: dict(v) for s, v in fres.items()}
    for sym in order:
        if checked + calls >= BATCH_STOCKS or time.time() > stop_at:
            break
        if priority(sym)[0] == 4 and days_since(sym) < 5:
            break                                                    # everyone is up to date
        try:
            f = fundamentals(sym, analysed[sym], info.get(sym, {}))
            checked += 1
            failed_read = any(w.startswith("couldn't read the latest results") for w in f.get("warnings", []))
            if f.get("source") or not fres.get(sym, {}).get("source"):
                fres[sym] = slim_fund(f) | {"as_of": today}        # never replace good figures with a failed read
            if failed_read:
                waiting += 1
                problems.append(sym)
            else:
                fstate[sym] = {"checked": today}
        except Deferred:
            waiting += 1
        except Exception as e:
            log(f"  {sym}: fundamentals failed: {e}")
            fstate[sym] = {"checked": today, "error": str(e)[:120]}
            checked += 1
    fstate["_batch"] = today

    # publish gate: build, validate, then write; otherwise keep yesterday's file
    deep = {"updated": today, "inflation": INFLATION_PCT, "stocks": {}}
    for sym, a in analysed.items():
        try:
            t = technical(sym, hist[sym], a, asi)
            fr = fres.get(sym)
            f = public_fund(fr) if fr else {"checks": [], "warnings": ["not checked yet: fundamentals are being added a few stocks a night"]}
            deep["stocks"][sym] = {"t": slim_tech(t), "f": f, "sum": site_wording(summary(a, t, fr or {}), t, f)}
        except Exception as e:
            log(f"  {sym}: deep report failed: {e}")
    deep = finite(deep)
    prev = R.load_json(DEEP_SITE, {}).get("stocks", {})
    ok = len(deep["stocks"]) >= max(1, min(30, len(analysed)), int(0.8 * len(prev)))
    try:
        json.dumps(deep, allow_nan=False)
        assert not any("score" in v["f"] or "score" in v["t"] for v in deep["stocks"].values())
    except Exception:
        ok = False
    notes = []
    if ok:
        R.save_json(DEEP_SITE, deep, compact=True)
        R.save_json(FUND_STATE, fstate)
        R.save_json(FUND_RESULTS, fres)
    else:
        notes.append(f"the website's full reports were NOT updated tonight (only {len(deep['stocks'])} of {len(analysed)} "
                     "stocks built); yesterday's version stays up")
    if problems:
        notes.append(f"AI busy: results for {', '.join(problems[:6])} will be retried tomorrow")

    # what changed tonight (private digest)
    ch = []
    for sym, new in fres.items():
        o = old.get(sym, {})
        nr, orr = new.get("results", {}) or {}, o.get("results", {}) or {}
        nchk = sum(1 for c in new.get("checks", []) if c[1]), len(new.get("checks", []))
        ochk = sum(1 for c in o.get("checks", []) if c[1]), len(o.get("checks", []))
        if nr.get("url") and nr.get("url") != orr.get("url"):
            ch.append(f"🆕 {sym}: new results read ({nr.get('label') or nr.get('title')}), data check {new.get('status')}, "
                      f"business checks {ochk[0]}/{ochk[1]} → {nchk[0]}/{nchk[1]}" if ochk[1] else
                      f"🆕 {sym}: results read ({nr.get('label') or nr.get('title')}), data check {new.get('status')}, "
                      f"business checks {nchk[0]}/{nchk[1]}")
        elif ochk[1] and nchk[1] and abs(nchk[0] - ochk[0]) >= 2:
            ch.append(f"🔁 {sym}: business checks {ochk[0]}/{ochk[1]} → {nchk[0]}/{nchk[1]}")
        if o.get("status") in ("verified", "partly verified") and new.get("status") in ("rejected", "unverified"):
            ch.append(f"⚠️ {sym}: data check changed to {new.get('status')}")
        for fl in new.get("flags", []):
            if fl.startswith("⚠️") and fl not in o.get("flags", []):
                ch.append(f"{fl.split(':')[0]} — {sym}")
    review = []
    if datetime.strptime(today, "%Y-%m-%d").weekday() == 4:          # Fridays: filings needing a human look
        for url, e in R.load_json(LEDGER, {}).items():
            if e.get("status") in ("needs_review", "rejected", "unverified") and e.get("updated", "") >= (
                    datetime.strptime(today, "%Y-%m-%d") - timedelta(days=30)).strftime("%Y-%m-%d"):
                review.append(f"• {e.get('sym')}: {e.get('status')} — {e.get('title', '')[:60]}"
                              + (f" ({'; '.join(e.get('problems') or [])[:90]})" if e.get("problems") else "") + f"\n  {url}")
    msg = []
    if ch:
        msg.append("📊 NGX Radar — results updates tonight\n" + "\n".join(ch[:15]))
    if notes:
        msg.append("🟡 " + "\n🟡 ".join(notes))
    if review:
        msg.append(f"🧐 Filings needing a manual look ({len(review)}):\n" + "\n".join(review[:10]))
    if msg:
        try:
            send("\n\n".join(msg))
        except Exception as e:
            log(f"  Telegram: {e}")
    covered = sum(1 for s in analysed if fres.get(s, {}).get("source"))
    log(f"Batch: {len(deep['stocks'])} technical reports; {len(fresh)} stocks with new filings; filings checked for "
        f"{checked} stocks; {reads0 - _READS_LEFT} PDFs read; {waiting} waiting; fundamentals for {covered} stocks; "
        f"published={'yes' if ok else 'NO'}")


# ------------------------------------------------------------------ Telegram
def tg_api(method, **params):
    files = params.pop("_files", None)
    url = f"https://api.telegram.org/bot{R.TG_TOKEN}/{method}"
    r = requests.post(url, data=params, files=files, timeout=60) if files else requests.post(url, json=params, timeout=60)
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if not body.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {r.status_code} {r.text[:150]}")
    return body["result"]


def send(text, png=None):
    if not (R.TG_TOKEN and R.TG_CHAT):
        log(text)
        return
    if png:
        tg_api("sendPhoto", chat_id=R.TG_CHAT, caption=text.split("\n")[0][:1000], _files={"photo": ("chart.png", png, "image/png")})
    for chunk in [text[i:i + 3900] for i in range(0, len(text), 3900)]:
        tg_api("sendMessage", chat_id=R.TG_CHAT, text=chunk, disable_web_page_preview=True)


HELP = ("🔬 NGX Radar commands:\n"
        "/analyse ZENITHBANK – full technical + fundamental analysis (several: /analyse mtnn, gtco)\n"
        "You can also just send a symbol or company name, e.g. 'dangote cement'.\n"
        "/help – this message\n"
        "Requests are picked up within about 15 minutes (daytime).")


def analyse_many(words):
    hist, asi, info = R.load_prices(), R.load_asi(), R.companies_info()
    done = []
    for w in [x.strip() for x in re.split(r"[,;\n]+", words) if x.strip()][:5]:
        sym = find_symbol(w, info)
        if not sym:
            send(f"❓ I couldn't find a listed stock matching '{w}'. Try the NGX symbol, e.g. ZENITHBANK.")
            continue
        try:
            text, png = report(sym, hist, asi, info)
        except Exception as e:
            text, png = f"⚠️ {sym}: analysis failed ({type(e).__name__}: {str(e)[:200]})", None
        send(text, png)
        done.append(sym)
    return done


def listen():
    """Check Telegram for /analyse requests (from your chat only)."""
    st = R.load_json(LISTEN_STATE, {})
    ups = tg_api("getUpdates", offset=st.get("offset", 0), timeout=0, allowed_updates=["message"])
    asks = []
    for u in ups:
        st["offset"] = u["update_id"] + 1
        m = u.get("message") or {}
        if str((m.get("chat") or {}).get("id")) != str(R.TG_CHAT):
            continue                                  # ignore anyone else who finds the bot
        text = (m.get("text") or "").strip()
        if not text:
            continue
        low = text.lower()
        if low.startswith(("/start", "/help")):
            send(HELP)
        elif low.startswith(("/analyse", "/analyze", "/a ")):
            arg = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
            asks.append(arg) if arg else send("Which stock? e.g. /analyse ZENITHBANK")
        elif not text.startswith("/") and len(text) <= 60:
            asks.append(text)
    R.save_json(LISTEN_STATE, st)
    if asks:
        send("⏳ Analysing " + ", ".join(asks) + "… (about a minute each)")
        analyse_many(", ".join(asks))
    log(f"Listen: {len(ups)} updates, {len(asks)} requests")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "listen"
    try:
        if mode == "listen":
            listen()
        elif mode == "batch":
            batch()
        else:
            analyse_many(" ".join(sys.argv[2:]) or os.environ.get("SYMBOLS", ""))
    except Exception as e:
        try:
            send(f"❌ NGX Radar analysis stopped: {type(e).__name__}: {str(e)[:300]}")
        except Exception:
            pass
        raise
