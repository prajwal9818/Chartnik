"""
Runs the Chartink EMA 5/8/13 scan and sends two notifications to your phone (ntfy):
  1. a tap-to-open list (each stock opens its TradingView chart)
  2. a picture card with colours, change bars, NEW / streak tags and a summary

Needs the environment variable NTFY_TOPIC. Optional: DISPATCH_TOKEN for the
"Run scan now" button.
"""
import html as htmllib
import io
import json
import os
import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFont

try:
    # Makes requests look like real Chrome at the network level (helps if blocked)
    from curl_cffi import requests as cf_requests
except ImportError:
    cf_requests = None

SCREENER_URL = "https://chartink.com/screener/copy-ema-5-8-13-crossover-210"
PROCESS_URL = "https://chartink.com/screener/process"

MIN_VOLUME = 100_000
MIN_PCT_CHANGE = 2.0
GREEN_MIN_PRICE = 100    # green section: price above this ...
GREEN_MAX_PRICE = 1000   # ... and up to this (Rs)
MAX_ROWS = 25            # most stocks shown in one message
MAX_SCORED = 50          # most scan stocks checked against the playbook
MAX_WATCH = 40           # most watchlist stocks kept up to date
PLAYBOOK_FILE = "playbook.json"
WATCH_FILE = "docs/watchlist.json"
DEFAULT_WEIGHTS = {"squeeze": 12, "strong_candle": 12, "breakout": 25, "near_res": 14, "volume": 12,
                   "volume_big": 18, "rising_lows": 14, "rebound": 8, "bb_expand": 8, "atr": 8,
                   "atr_small": 4, "price_band": 5, "extended": -12}

HISTORY_FILE = "state/history.json"
IST = timezone(timedelta(hours=5, minutes=30))

# Exact clause copied from the Chartink screener.
SCAN_CLAUSE = (
    "( {cash} ( daily close > daily ema ( close,5 ) and 1 day ago close <= 1 day ago ema ( close,5 ) "
    "and daily close > daily ema ( close,8 ) and 1 day ago close <= 1 day ago ema ( close,8 ) "
    "and daily close > daily ema ( close,13 ) and 1 day ago close <= 1 day ago ema ( close,13 ) "
    "and daily volume > ( 1 day ago volume + 2 days ago volume + 3 days ago volume ) / 3 ) )"
)

TOPIC = os.environ["NTFY_TOPIC"]
NTFY_URL = f"https://ntfy.sh/{TOPIC}"


# --------------------------------------------------------------------------
# ntfy helpers
# --------------------------------------------------------------------------
def action_header():
    """Buttons under the notification: Open charts, Run scan now, Open Chartink."""
    actions = [f"view, Open Chartink, {SCREENER_URL}"]
    token = os.environ.get("DISPATCH_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if token and repo:
        url = f"https://api.github.com/repos/{repo}/actions/workflows/scan.yml/dispatches"
        actions.insert(0, (
            f"http, Run scan now, {url}, method=POST, "
            f"headers.Authorization='Bearer {token}', "
            "headers.Accept=application/vnd.github+json, "
            "body='{\"ref\":\"main\"}'"
        ))
    if page_url():
        actions.insert(0, f"view, Open charts, {page_url()}")
    return "; ".join(actions)


def click_headers():
    return {"Click": page_url()} if page_url() else {}


def notify(title, body, priority="default"):
    requests.post(
        NTFY_URL,
        data=body.encode("utf-8"),
        headers={"Title": title, "Priority": priority, "Markdown": "yes",
                 "Actions": action_header(), **click_headers()},
        timeout=30,
    )


def notify_image(title, message, png_bytes, priority="high"):
    requests.put(
        NTFY_URL,
        data=png_bytes,
        headers={"Filename": "ema_scan.png", "Title": title, "Message": message,
                 "Priority": priority, "Actions": action_header(), **click_headers()},
        timeout=60,
    )


# --------------------------------------------------------------------------
# Formatting helpers
# --------------------------------------------------------------------------
def fmt_vol(v):
    v = float(v)
    if v >= 1e7:
        return f"{v / 1e7:.1f}Cr"
    if v >= 9.95e5:
        return f"{v / 1e5:.0f}L"
    if v >= 1e5:
        return f"{v / 1e5:.1f}L"
    return f"{v / 1e3:.0f}K"


def fmt_price(p):
    p = float(p)
    if p >= 1000:
        return f"{p:.0f}"
    if p >= 100:
        return f"{p:.1f}"
    return f"{p:.2f}"


def is_green(r):
    return GREEN_MIN_PRICE < float(r["close"]) <= GREEN_MAX_PRICE


def chart_link(symbol):
    return f"https://www.tradingview.com/chart/?symbol=NSE%3A{quote(symbol, safe='')}"


def summary_line(picks, n_star=0):
    avg = sum(float(r["per_chg"]) for r in picks) / len(picks)
    top = ", ".join(f"{r['nsecode']} +{float(r['per_chg']):.1f}%" for r in picks[:3])
    star = f" | {n_star} top setups" if n_star else ""
    return f"{len(picks)} matches | avg +{avg:.1f}%{star} | top: {top}"


# --------------------------------------------------------------------------
# History: lets us tag stocks as NEW or "2d", "3d" ... (days in a row)
# --------------------------------------------------------------------------
def data_date(now):
    """Trading day the Chartink data belongs to (end-of-day data)."""
    d = now.date() if now.hour >= 18 else now.date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def prev_weekday(d):
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def load_history():
    try:
        with open(HISTORY_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_history(history, d, symbols):
    history[d.isoformat()] = sorted(symbols)
    for old in sorted(history)[:-40]:   # keep the last 40 days
        del history[old]
    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    with open(HISTORY_FILE, "w") as f:
        json.dump(history, f, indent=1)


def make_badges(history, picks, d):
    """symbol -> 'NEW' or '2d' / '3d' ... (None if we have no earlier day to compare)."""
    prev = prev_weekday(d)
    if prev.isoformat() not in history:
        return {}
    badges = {}
    for r in picks:
        sym, n, cur = r["nsecode"], 1, prev
        while sym in history.get(cur.isoformat(), []):
            n += 1
            cur = prev_weekday(cur)
        badges[sym] = "NEW" if n == 1 else f"{n}d"
    return badges


# --------------------------------------------------------------------------
# Notification 1: tap-to-open list (markdown links)
# --------------------------------------------------------------------------
def link_list(sections, badges):
    """sections = [(title, emoji, rows, total, show_reasons), ...]"""
    base = page_url()

    def href(sym):
        return f"{base}#{quote(sym, safe='')}" if base else chart_link(sym)

    def line(r, mark, reasons):
        sym = r["nsecode"]
        score, tags, _ = score_of(sym)
        tag = f" **{badges[sym]}**" if sym in badges else ""
        extra = f" | {score}: {', '.join(tags[:2])}" if reasons and tags else ""
        return (f"- {mark} [{sym}]({href(sym)}) +{float(r['per_chg']):.1f}% | "
                f"Rs {fmt_price(r['close'])} | {fmt_vol(r['volume'])}{tag}{extra}")

    head = f"[Open charts for all stocks]({base})" if base else "Tap a stock to open its chart"
    parts = [head]
    for title, mark, rows, total, reasons in sections:
        if rows:
            parts.append(f"**{mark} {title} ({total})**\n" + "\n".join(line(r, mark, reasons) for r in rows))
    return "\n\n".join(parts)


# --------------------------------------------------------------------------
# Notification 2: picture card
# --------------------------------------------------------------------------
def load_font(bold, size):
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    for path in (f"/usr/share/fonts/truetype/dejavu/{name}", name):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def draw_card(sections, badges, stamp, picks, total_hidden, n_star=0):
    """sections = [(label, rows, band_rgb, dot_rgb, bar_rgb, show_score), ...]"""
    W, ROW, BAND, HEAD = 1080, 66, 56, 230
    n_rows = sum(len(s[1]) for s in sections)
    n_bands = sum(1 for s in sections if s[1])
    H = HEAD + 50 + n_bands * BAND + n_rows * ROW + (50 if total_hidden else 0) + 70

    img = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(img)
    f_title, f_sub = load_font(True, 46), load_font(False, 27)
    f_sym, f_num = load_font(True, 33), load_font(False, 31)
    f_chg, f_small = load_font(True, 31), load_font(True, 21)
    f_band, f_hdr = load_font(True, 28), load_font(True, 22)

    def right(x, y, text, font, fill):
        d.text((x - d.textlength(text, font=font), y), text, font=font, fill=fill)

    # ---- header with summary -------------------------------------------
    d.rectangle([0, 0, W, HEAD], fill=(15, 118, 110))
    d.text((30, 26), "EMA 5/8/13 Scan", font=f_title, fill="white")
    d.text((30, 90), stamp, font=f_sub, fill=(204, 251, 241))
    avg = sum(float(r["per_chg"]) for r in picks) / len(picks)
    n_new = sum(1 for b in badges.values() if b == "NEW")
    stats = f"{len(picks)} matches   |   avg +{avg:.1f}%"
    if n_star:
        stats += f"   |   {n_star} top setups"
    elif badges:
        stats += f"   |   {n_new} new"
    d.text((30, 136), stats, font=load_font(True, 31), fill="white")
    if n_star:
        stars = [r for s in sections if s[5] for r in s[1]][:3]
        top = "Setups: " + "   ".join(f"{r['nsecode']} {score_of(r['nsecode'])[0]}" for r in stars)
    else:
        top = "Top: " + "   ".join(f"{r['nsecode']} +{float(r['per_chg']):.1f}%" for r in picks[:3])
    d.text((30, 184), top, font=f_sub, fill=(204, 251, 241))

    # ---- column headings -------------------------------------------------
    y = HEAD
    d.rectangle([0, y, W, y + 50], fill=(229, 231, 235))
    grey = (75, 85, 99)
    d.text((72, y + 13), "SYMBOL", font=f_hdr, fill=grey)
    d.text((450, y + 13), "CHG%", font=f_hdr, fill=grey)
    right(860, y + 13, "PRICE", f_hdr, grey)
    right(1050, y + 13, "VOL", f_hdr, grey)
    y += 50

    max_chg = max(float(r["per_chg"]) for r in picks)

    def section(rows, label, band_color, dot_color, bar_color, show_score):
        nonlocal y
        d.rectangle([0, y, W, y + BAND], fill=band_color)
        d.text((30, y + 12), label, font=f_band, fill="white")
        y += BAND
        for i, r in enumerate(rows):
            d.rectangle([0, y, W, y + ROW], fill=(255, 255, 255) if i % 2 == 0 else (243, 246, 248))
            cy = y + ROW // 2
            d.ellipse([30, cy - 11, 52, cy + 11], fill=dot_color)

            sym = r["nsecode"][:13]
            d.text((72, cy - 20), sym, font=f_sym, fill=(17, 24, 39))
            bx = 72 + d.textlength(sym, font=f_sym) + 12
            if show_score:
                txt = str(score_of(r["nsecode"])[0])
                bw = d.textlength(txt, font=f_small) + 20
                d.rounded_rectangle([bx, cy - 16, bx + bw, cy + 16], radius=9, fill=(217, 119, 6))
                d.text((bx + 10, cy - 12), txt, font=f_small, fill="white")
                bx += bw + 8
            badge = badges.get(r["nsecode"])
            if badge:
                bw = d.textlength(badge, font=f_small) + 20
                color = (249, 115, 22) if badge == "NEW" else (59, 130, 246)
                d.rounded_rectangle([bx, cy - 16, bx + bw, cy + 16], radius=9, fill=color)
                d.text((bx + 10, cy - 12), badge, font=f_small, fill="white")

            chg = float(r["per_chg"])
            chg_text = f"+{chg:.1f}%"
            bar_w = max(int(d.textlength(chg_text, font=f_chg)) + 20,
                        int(250 * chg / max_chg))
            d.rounded_rectangle([450, cy - 22, 450 + bar_w, cy + 22], radius=8, fill=bar_color)
            d.text((460, cy - 19), chg_text, font=f_chg, fill=(20, 83, 45))

            right(860, cy - 18, fmt_price(r["close"]), f_num, (17, 24, 39))
            right(1050, cy - 18, fmt_vol(r["volume"]), f_num, (55, 65, 81))
            y += ROW

    for label, rows, band, dot, bar, show_score in sections:
        if rows:
            section(rows, label, band, dot, bar, show_score)

    if total_hidden:
        d.text((30, y + 10), f"+ {total_hidden} more not shown", font=f_sub, fill=grey)
        y += 50
    note = "Gold number = match with your winning setups  |  " if n_star else ""
    d.text((30, y + 18), note + "NEW = first day  |  2d, 3d = days in a row",
           font=load_font(False, 22), fill=(107, 114, 128))

    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# --------------------------------------------------------------------------
# Playbook: how closely does a stock match your past winning trades?
# --------------------------------------------------------------------------
def load_playbook():
    pb = {"star_score": 55, "weights": dict(DEFAULT_WEIGHTS)}
    try:
        with open(PLAYBOOK_FILE) as f:
            j = json.load(f)
        pb["star_score"] = int(j.get("star_score", pb["star_score"]))
        pb["weights"].update({k: v for k, v in j.get("weights", {}).items() if k in DEFAULT_WEIGHTS})
    except Exception:
        pass
    return pb


def _ema(vals, n):
    k, out = 2 / (n + 1), []
    for v in vals:
        out.append(v if not out else v * k + out[-1] * (1 - k))
    return out


def analyze_setup(bars, pb):
    """Returns (score 0-100, reasons, resistance). Looks at the latest daily candle."""
    n = len(bars)
    if n < 70:
        return 0, [], None
    o = [b[1] for b in bars]
    h = [b[2] for b in bars]
    l = [b[3] for b in bars]
    c = [b[4] for b in bars]
    v = [b[5] for b in bars]
    i, px = n - 1, c[-1]
    chg = (px / c[i - 1] - 1) * 100
    W, score, tags = pb["weights"], 0, []

    def hit(key, label):
        nonlocal score
        score += W[key]
        tags.append(label)

    e5, e8, e13 = (_ema(c, p) for p in (5, 8, 13))
    prev = [e5[i - 1], e8[i - 1], e13[i - 1]]
    spread = (max(prev) - min(prev)) / c[i - 1] * 100
    if spread <= 2.0:
        hit("squeeze", f"EMAs bunched together ({spread:.1f}%)")
    rng = h[i] - l[i]
    if chg >= 3 and rng > 0 and (c[i] - o[i]) / rng >= 0.5:
        hit("strong_candle", f"Strong green candle +{chg:.1f}%")
    res = max(h[i - 30:i])
    if px > res:
        hit("breakout", "Breakout above 30-day high")
    elif px >= 0.97 * res:
        hit("near_res", f"Testing 30-day high ({(res / px - 1) * 100:.1f}% away)")
    avg20 = sum(v[i - 20:i]) / 20
    ratio = v[i] / avg20 if avg20 else 0
    if ratio >= 2.5:
        hit("volume_big", f"Volume {ratio:.1f}x average")
    elif ratio >= 1.5:
        hit("volume", f"Volume {ratio:.1f}x average")
    piv = [j for j in range(i - 60, i - 2) if l[j] < min(l[j - 3:j]) and l[j] < min(l[j + 1:j + 4])]
    if len(piv) >= 3 and l[piv[-3]] < l[piv[-2]] < l[piv[-1]] and i - piv[-1] <= 25:
        hit("rising_lows", "Rising lows (higher-low trend)")
    low60 = min(l[i - 60:i + 1])
    jlow = l.index(low60, i - 60)
    rb = (px / low60 - 1) * 100
    if i - jlow <= 25 and 4 <= rb <= 30:
        hit("rebound", f"Rebound {rb:.0f}% from 60-day low")

    def band(k):
        w = c[k - 19:k + 1]
        m = sum(w) / 20
        return (4 * (sum((x - m) ** 2 for x in w) / 20) ** 0.5 / m if m else 0), m

    wn, mid = band(i)
    w10, _ = band(i - 10)
    if w10 and wn > 1.2 * w10 and px > mid:
        hit("bb_expand", "Bollinger bands expanding")
    trs = [max(h[j] - l[j], abs(h[j] - c[j - 1]), abs(l[j] - c[j - 1])) for j in range(i - 13, i + 1)]
    atr = sum(trs) / 14 / px * 100
    if atr >= 2.5:
        hit("atr", f"Moves enough (ATR {atr:.1f}%)")
    elif atr >= 1.8:
        hit("atr_small", f"ATR {atr:.1f}%")
    if GREEN_MIN_PRICE < px <= GREEN_MAX_PRICE:
        hit("price_band", f"Price in Rs {GREEN_MIN_PRICE}-{GREEN_MAX_PRICE}")
    ext = (px / e13[i] - 1) * 100
    if ext > 20:
        hit("extended", f"Extended {ext:.0f}% above EMA 13")
    return max(0, min(100, round(score))), tags, round(res, 2)


_CANDLES, SCORES = {}, {}


def get_bars(sym, now):
    if sym not in _CANDLES:
        _CANDLES[sym] = fetch_ohlcv(sym, now)
    return _CANDLES[sym]


def score_symbol(sym, now, pb):
    try:
        SCORES[sym] = analyze_setup(get_bars(sym, now), pb)
    except Exception as e:
        print(f"No score for {sym}: {e}")
        SCORES[sym] = (0, [], None)


def score_of(sym):
    return SCORES.get(sym, (0, [], None))


def load_watchlist():
    try:
        with open(WATCH_FILE) as f:
            items = json.load(f)
        return [{"sym": str(x["sym"]).upper(), "name": x.get("name") or x["sym"]} for x in items][:MAX_WATCH]
    except Exception:
        return []


# --------------------------------------------------------------------------
# Chart website (GitHub Pages): pick any stock, see a TradingView-style chart
# --------------------------------------------------------------------------
def page_url():
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" not in repo:
        return None
    owner, name = repo.split("/", 1)
    return f"https://{owner.lower()}.github.io/{name}/"


def fetch_ohlcv(symbol, now):
    """Daily candles from Yahoo Finance: [[date, open, high, low, close, volume], ...]."""
    s = (cf_requests.Session(impersonate="chrome124") if cf_requests
         else requests.Session())
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol, safe='')}.NS"
    r = s.get(url, params={"period1": 0, "period2": int(now.timestamp()), "interval": "1d"},
              headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    bars = []
    for i, t in enumerate(res["timestamp"]):
        vals = [q[k][i] for k in ("open", "high", "low", "close", "volume")]
        if None in vals:
            continue
        day = datetime.fromtimestamp(t, IST).strftime("%Y-%m-%d")
        bars.append([day] + [round(v, 2) for v in vals[:4]] + [int(vals[4])])
    # Drop today's unfinished candle (the market is still open before ~4 PM)
    if bars and bars[-1][0] == now.strftime("%Y-%m-%d") and now.hour < 16:
        bars.pop()
    return bars


def http_get(url, **kw):
    s = (cf_requests.Session(impersonate="chrome124") if cf_requests
         else requests.Session())
    kw.setdefault("timeout", 20)
    kw.setdefault("headers", {"User-Agent": "Mozilla/5.0"})
    r = s.get(url, **kw)
    r.raise_for_status()
    return r


def short_name(name, sym):
    n = re.sub(r"\b(ltd|limited|pvt|private|inc)\b\.?", "", name or sym, flags=re.I)
    return re.sub(r"\s+", " ", n).strip(" .,-") or sym


def fetch_news(name, sym, limit=8):
    """Recent headlines from Google News (title, link, source, date only)."""
    short = short_name(name, sym)
    for query in (f"{short} share", f"{sym} NSE stock"):
        try:
            r = http_get("https://news.google.com/rss/search",
                         params={"q": f"{query} when:30d", "hl": "en-IN", "gl": "IN", "ceid": "IN:en"})
            root = ET.fromstring(r.content)
        except Exception:
            continue
        items = []
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            src = (it.findtext("source") or "").strip()
            if src and title.endswith(" - " + src):
                title = title[:-len(src) - 3]
            try:
                day = parsedate_to_datetime(it.findtext("pubDate")).astimezone(IST).strftime("%d %b %Y")
            except Exception:
                day = ""
            if title and link:
                items.append({"t": title, "u": link, "s": src, "d": day})
            if len(items) >= limit:
                break
        if items:
            return items
    return []


def fetch_videos(name, sym, limit=5):
    """Most-viewed recent YouTube videos. Needs the optional YOUTUBE_API_KEY secret."""
    key = os.environ.get("YOUTUBE_API_KEY")
    if not key:
        return []
    since = (datetime.now(timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = http_get("https://www.googleapis.com/youtube/v3/search", params={
        "part": "snippet", "q": f"{short_name(name, sym)} share analysis", "type": "video",
        "order": "viewCount", "maxResults": limit, "publishedAfter": since,
        "regionCode": "IN", "key": key})
    out = []
    for it in r.json().get("items", []):
        sn = it["snippet"]
        out.append({"id": it["id"]["videoId"], "t": htmllib.unescape(sn["title"]),
                    "ch": htmllib.unescape(sn["channelTitle"]), "d": sn["publishedAt"][:10]})
    return out


def format_fund(res):
    """Turn Yahoo's quoteSummary result into [label, text] rows."""
    def g(mod, key):
        v = (res.get(mod) or {}).get(key)
        return v.get("raw") if isinstance(v, dict) else v

    num = lambda v, d=2: None if v is None else f"{v:,.{d}f}"
    pct = lambda v: None if v is None else f"{v * 100:.1f}%"
    mcap = g("summaryDetail", "marketCap")
    de = g("financialData", "debtToEquity")
    hi, lo = g("summaryDetail", "fiftyTwoWeekHigh"), g("summaryDetail", "fiftyTwoWeekLow")
    rows = [
        ("Market cap", None if mcap is None else f"Rs {mcap / 1e7:,.0f} Cr"),
        ("P/E (trailing)", num(g("summaryDetail", "trailingPE"))),
        ("P/E (forward)", num(g("summaryDetail", "forwardPE"))),
        ("Price / Book", num(g("defaultKeyStatistics", "priceToBook"))),
        ("EPS (ttm)", num(g("defaultKeyStatistics", "trailingEps"))),
        ("Return on equity", pct(g("financialData", "returnOnEquity"))),
        ("Return on assets", pct(g("financialData", "returnOnAssets"))),
        ("Net margin", pct(g("financialData", "profitMargins"))),
        ("Operating margin", pct(g("financialData", "operatingMargins"))),
        ("Revenue growth", pct(g("financialData", "revenueGrowth"))),
        ("Earnings growth", pct(g("financialData", "earningsGrowth"))),
        ("Debt / Equity", None if de is None else f"{de:.0f}%"),
        ("Current ratio", num(g("financialData", "currentRatio"))),
        ("Dividend yield", pct(g("summaryDetail", "dividendYield"))),
        ("Beta", num(g("summaryDetail", "beta"))),
        ("52w high / low", None if hi is None or lo is None else f"{hi:,.2f} / {lo:,.2f}"),
    ]
    rows = [[k, v] for k, v in rows if v]
    if not rows:
        return None
    prof = res.get("assetProfile") or {}
    return {"rows": rows, "sector": prof.get("sector", ""), "industry": prof.get("industry", "")}


def fetch_fundamentals(sym):
    """Key ratios from Yahoo Finance (needs a cookie + crumb)."""
    s = (cf_requests.Session(impersonate="chrome124") if cf_requests
         else requests.Session())
    s.headers["User-Agent"] = "Mozilla/5.0"
    try:
        s.get("https://fc.yahoo.com", timeout=15)   # sets the cookie (the page itself returns 404)
    except Exception:
        pass
    crumb = s.get("https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=15).text.strip()
    r = s.get(f"https://query1.finance.yahoo.com/v10/finance/quoteSummary/{quote(sym, safe='')}.NS",
              params={"modules": "summaryDetail,defaultKeyStatistics,financialData,assetProfile",
                      "crumb": crumb}, timeout=20)
    r.raise_for_status()
    return format_fund(r.json()["quoteSummary"]["result"][0])


def chart_file(sym, bars):
    """Saves one stock's full candle history to docs/charts/ and returns its relative path."""
    os.makedirs("docs/charts", exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", sym) + ".json"
    with open(f"docs/charts/{name}", "w") as f:
        json.dump(bars, f, separators=(",", ":"))
    return f"charts/{name}"


def build_site(rows, badges, stamp, now, pb, watch):
    """Writes docs/index.html + docs/data.json (+ one chart file per stock).
    rows = today's scan stocks; watch = watchlist entries. Returns how many had no chart data."""
    scan_syms = {r["nsecode"] for r in rows}
    extra = []
    for w in watch:
        if w["sym"] in scan_syms:
            continue
        try:
            bars = get_bars(w["sym"], now)
            last, prev = bars[-1], bars[-2]
            extra.append({"nsecode": w["sym"], "name": w["name"], "close": last[4], "volume": last[5],
                          "per_chg": (last[4] / prev[4] - 1) * 100})
        except Exception as e:
            print(f"No data for watchlist stock {w['sym']}: {e}")

    def load(r):
        sym = r["nsecode"]
        name = r.get("name") or sym
        try:
            bars = get_bars(sym, now)
        except Exception as e:
            print(f"No chart data for {sym}: {e}")
            return None
        if sym not in SCORES:
            score_symbol(sym, now, pb)
        score, tags, res = score_of(sym)
        extra_data = {}
        for key, fn, empty in (("news", fetch_news, []), ("videos", fetch_videos, []),
                               ("fund", lambda n, y: fetch_fundamentals(y), None)):
            try:
                extra_data[key] = fn(name, sym)
            except Exception as e:
                print(f"No {key} for {sym}: {e}")
                extra_data[key] = empty
        return {
            "sym": sym, "name": name, "green": is_green(r), "scan": sym in scan_syms,
            "chg": f"{float(r['per_chg']):+.1f}%", "price": fmt_price(r["close"]),
            "vol": fmt_vol(r["volume"]), "badge": badges.get(sym, ""), "file": chart_file(sym, bars),
            "years": round(len(bars) / 250, 1), "score": score, "tags": tags, "res": res, **extra_data,
        }

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(load, rows + extra))
    stocks = [x for x in results if x]
    failed = len(results) - len(stocks)
    os.makedirs("docs", exist_ok=True)
    keep = {x["file"].split("/")[1] for x in stocks}
    for old in os.listdir("docs/charts") if os.path.isdir("docs/charts") else []:
        if old not in keep:
            os.remove(f"docs/charts/{old}")   # stocks no longer in the scan or watchlist
    with open("docs/data.json", "w") as f:
        json.dump({"updated": stamp, "star": pb["star_score"], "stocks": stocks}, f, separators=(",", ":"))
    with open("docs/index.html", "w") as f:
        f.write(SITE_HTML)
    open("docs/.nojekyll", "w").close()
    return failed


def git_publish(paths, message):
    """Commit and push the generated files so GitHub Pages updates."""
    import subprocess

    def run(*cmd):
        subprocess.run(cmd, check=True, capture_output=True, text=True)

    try:
        run("git", "config", "user.name", "github-actions[bot]")
        run("git", "config", "user.email", "github-actions[bot]@users.noreply.github.com")
        run("git", "add", *paths)
        if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
            return True
        run("git", "commit", "-m", message)
        run("git", "pull", "--rebase")
        run("git", "push")
        return True
    except Exception as e:
        print("git publish failed:", e)
        return False


SITE_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#131722">
<title>EMA Scan Charts</title>
<style>
*{box-sizing:border-box}
html{height:100%}
body{margin:0;height:100vh;height:100dvh;display:flex;flex-direction:column;overflow:hidden;background:#000;color:#d1d4dc;
 font-family:system-ui,sans-serif;padding:env(safe-area-inset-top) env(safe-area-inset-right) 0 env(safe-area-inset-left)}
.bar{flex:none;display:flex;flex-wrap:wrap;align-items:center;gap:6px;padding:6px 8px;background:#131722}
select{flex:1;min-width:0;background:#1e222d;color:#fff;border:1px solid #363a45;border-radius:8px;padding:10px;font-size:16px}
button{background:#1e222d;color:#fff;border:1px solid #363a45;border-radius:8px;padding:10px 16px;font-size:16px;touch-action:manipulation}
#info{order:5;width:100%;font-size:14px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#legend{flex:none;display:flex;gap:14px;overflow-x:auto;white-space:nowrap;padding:3px 10px;font-size:12px;scrollbar-width:none}
#legend::-webkit-scrollbar{display:none}
#rg{flex:none;display:flex;gap:6px;padding:2px 10px 4px}#rg button{padding:3px 14px;font-size:12px;border-radius:14px}#rg button.on{background:#2962ff;border-color:#2962ff}
#pw{flex:1 1 0;min-height:0;position:relative}#price{position:absolute;inset:0}
#nb{position:absolute;left:8px;top:8px;z-index:6;padding:6px 12px;font-size:13px;border-radius:16px;background:#1e222dd9}
#panel,#kpanel{position:fixed;inset:0;z-index:30;background:#0b0e14;display:none;flex-direction:column;padding:env(safe-area-inset-top) env(safe-area-inset-right) 0 env(safe-area-inset-left)}
.ph{flex:none;display:flex;align-items:center;gap:8px;padding:8px 12px;background:#131722}.ph b{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tabs{flex:none;display:flex;background:#131722;border-bottom:1px solid #2a2e39}
.tabs button{flex:1;border:0;border-radius:0;background:none;padding:12px 2px;font-size:13px;color:#9ca3af;border-bottom:3px solid transparent}
.tabs button.on{color:#fff;border-bottom-color:#2962ff}
#pbody,#kbody{flex:1;min-height:0;overflow-y:auto;padding:8px 12px 24px;-webkit-overflow-scrolling:touch}
#pbody h3,#kbody h3{margin:14px 0 4px;font-size:15px;color:#fff}
.it{display:block;padding:10px 12px;margin:8px 0;background:#131722;border-radius:10px;color:#e5e7eb;text-decoration:none;font-size:14px}
.it span{display:block;font-size:12px;color:#9ca3af;margin-top:3px}
.btn{display:inline-block;margin:6px 8px 6px 0;padding:8px 14px;background:#1e222d;border:1px solid #363a45;border-radius:8px;color:#fff;text-decoration:none;font-size:14px}
.vid{display:flex;gap:10px;margin:8px 0;padding:8px;background:#131722;border-radius:10px;color:#e5e7eb;text-decoration:none;font-size:13px}
.vid img{width:120px;height:68px;border-radius:6px;object-fit:cover;flex:none}.vid span{min-width:0}
table.t{width:100%;border-collapse:collapse;font-size:14px}table.t td{padding:8px 4px;border-bottom:1px solid #1f2430}
table.t td:last-child{text-align:right}
.bull{color:#26a69a}.bear{color:#ef5350}.neu{color:#ffb74d}.muted{color:#9ca3af;font-size:13px}
.sum{padding:12px;margin:8px 0;background:#131722;border-radius:10px;font-size:15px}
#osc{flex:0 0 22%;min-height:70px;max-height:170px;border-top:1px solid #2a2e39}
#foot{flex:none;padding:4px 10px;font-size:11px;color:#787b86;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.new{background:#f97316;color:#fff;border-radius:5px;padding:1px 6px;font-size:11px;margin-left:6px}
.msg{padding:30px 14px;text-align:center;color:#9ca3af}
#amodal{position:fixed;inset:0;z-index:40;background:#000c;display:none;align-items:center;justify-content:center;padding:12px}
.card{background:#131722;border:1px solid #2a2e39;border-radius:12px;padding:14px;width:100%;max-width:460px}
.card h3{margin:0 0 6px}.card label{font-size:12px;color:#9ca3af;display:block;margin-top:8px}
input{width:100%;background:#1e222d;color:#fff;border:1px solid #363a45;border-radius:8px;padding:10px;font-size:16px;margin:4px 0}
.row{display:flex;gap:8px;margin-top:10px}.row button{flex:1}
button.go{background:#2962ff;border-color:#2962ff}
.vidw{margin:8px 0}.vidw .vid{margin-bottom:2px}.vidw .btn{margin:2px 0 6px}
details{background:#131722;border-radius:10px;margin:8px 0;padding:10px 12px}
summary{font-weight:600;font-size:14px}details ul,#kbody ul{padding-left:18px;margin:6px 0}
#kbody li{margin:4px 0;font-size:14px}.chip{font-size:11px;padding:1px 7px;border-radius:9px;background:#1e222d;margin-left:6px}
#tags{flex:none;display:flex;gap:6px;overflow-x:auto;white-space:nowrap;padding:0 10px 3px;font-size:11px;scrollbar-width:none}
#tags::-webkit-scrollbar{display:none}
.chipt{background:#1e222d;border:1px solid #363a45;border-radius:10px;padding:1px 8px;color:#cbd5e1}
.chipt.star{background:#92400e;border-color:#f59e0b;color:#fff}
#rg .sp{flex:1}
#dbar{flex:none;display:none;align-items:center;flex-wrap:wrap;gap:6px;padding:2px 10px 6px}
#dbar button{padding:4px 10px;font-size:13px}#dbar button.on{background:#2962ff;border-color:#2962ff}
#dbar .dot{width:24px;height:24px;border-radius:50%;padding:0;border:2px solid #363a45}#dbar .dot.on{border-color:#fff}
#dst{font-size:12px;color:#9ca3af}
#toast{position:fixed;left:50%;bottom:70px;transform:translateX(-50%);background:#1e222d;border:1px solid #363a45;color:#fff;padding:8px 16px;border-radius:18px;font-size:14px;z-index:50;display:none}
.g2{display:grid;grid-template-columns:1fr 1fr;gap:8px}.calc label{font-size:12px;color:#9ca3af}
@media (orientation:landscape) and (max-height:520px){
 #info{order:0;width:auto;flex:2;min-width:0}
 select{padding:6px;font-size:15px;flex:1.2}button{padding:6px 12px}
 #foot{display:none}#osc{flex-basis:24%}
}
</style></head><body>
<div class="bar"><button id="prev">&lsaquo;</button><select id="sel"></select><button id="next">&rsaquo;</button><button id="wl" title="Watchlist">&#9734;</button><button id="fs" title="Fullscreen / landscape">&#x26F6;</button><button id="kb" title="Knowledge base">&#128218;</button><div id="info"></div></div>
<div id="legend"></div><div id="tags"></div>
<div id="rg"><button id="rg6">6M</button><button id="rg1">1Y</button><button id="rg5">5Y</button><button id="rgA">All</button><span class="sp"></span><button id="dr" title="Draw lines">&#9998; Draw</button></div>
<div id="dbar"><button id="dh">&#9472; Line</button><button id="dl">&#9585; Trend</button><button class="dot" id="dc0" style="background:#ffeb3b"></button><button class="dot" id="dc1" style="background:#00e5ff"></button><button class="dot" id="dc2" style="background:#2979ff"></button><button class="dot" id="dc3" style="background:#ff9800"></button><button class="dot" id="dc4" style="background:#66bb6a"></button><button class="dot" id="dc5" style="background:#ef5350"></button><button class="dot" id="dc6" style="background:#ffffff"></button><button id="du" title="Undo">&#8630;</button><button id="dx" title="Delete all">&#128465;</button><span id="dst"></span></div>
<div id="pw"><div id="price"></div><button id="nb">&#128240; News &amp; Analysis</button></div><div id="osc"></div><div id="foot"></div><div id="toast"></div>
<div id="panel"><div class="ph"><b id="ptitle"></b><button id="pclose">&#10005;</button></div>
<div class="tabs"><button id="t1" class="on">News &amp; Videos</button><button id="t2">Fundamental</button><button id="t3">Technical</button><button id="t4">Trade</button></div>
<div id="pbody"></div></div>
<div id="kpanel"><div class="ph"><b id="ktitle">Knowledge base</b><button id="kback" style="display:none">&lsaquo; Topics</button><button id="kclose">&#10005;</button></div><div id="kbody"></div></div>
<div id="amodal"><div class="card"><h3>&#10024; Analyze a video</h3>
<label>YouTube link</label><input id="au" placeholder="https://youtu.be/...">
<label>Save under topic</label><input id="at" list="adl" placeholder="e.g. TAC Infosec"><datalist id="adl"></datalist>
<div id="atokbox"><label>GitHub token (needed once, stays on this phone)</label><input id="atok" type="password" placeholder="github_pat_..."></div>
<div id="astat" class="muted" style="margin-top:8px"></div>
<div class="row"><button id="acancel">Close</button><button id="ago" class="go">Analyze &amp; save</button></div></div></div>
<script src="https://cdn.jsdelivr.net/npm/lightweight-charts@4.1.3/dist/lightweight-charts.standalone.production.js"></script>
<script>
const $=id=>document.getElementById(id);
const C={e5:'#2962ff',e9:'#ab47bc',e13:'#ff9800',bb:'#42a5f5',vs:'#ffeb3b'};
const f2=v=>v==null?'-':Number(v).toFixed(2);
function ema(v,n){const k=2/(n+1),o=[];v.forEach((x,i)=>o.push(i?x*k+o[i-1]*(1-k):x));return o}
function sma(v,n){return v.map((_,i)=>i<n-1?null:v.slice(i-n+1,i+1).reduce((a,b)=>a+b,0)/n)}
function bands(c,n,m){const mid=sma(c,n),up=[],lo=[];
 c.forEach((_,i)=>{if(mid[i]==null){up.push(null);lo.push(null);return}
  const w=c.slice(i-n+1,i+1),sd=Math.sqrt(w.reduce((a,x)=>a+(x-mid[i])**2,0)/n);
  up.push(mid[i]+m*sd);lo.push(mid[i]-m*sd)});return{mid,up,lo}}
const ser=(a,t)=>a.map((v,i)=>v==null?null:{time:t[i],value:v}).filter(Boolean);
const base={layout:{background:{color:'#000'},textColor:'#d1d4dc'},
 grid:{vertLines:{color:'#161a25'},horzLines:{color:'#161a25'}},
 rightPriceScale:{borderColor:'#2a2e39'},timeScale:{borderColor:'#2a2e39'}};
const mk=(el,o)=>LightweightCharts.createChart(el,Object.assign({width:el.clientWidth,height:el.clientHeight},base,o||{}));
let DATA=null,pc,oc,S={},sync=false;

function build(){
 pc=mk($('price'));oc=mk($('osc'));
 pc.priceScale('right').applyOptions({scaleMargins:{top:0.05,bottom:0.25}});
 S.candle=pc.addCandlestickSeries({upColor:'#26a69a',downColor:'#ef5350',borderVisible:false,wickUpColor:'#26a69a',wickDownColor:'#ef5350'});
 const ln=(color,w)=>pc.addLineSeries({color,lineWidth:w,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});
 S.bbu=ln(C.bb,1);S.bbm=ln('#1565c0',1);S.bbl=ln(C.bb,1);
 S.e13=ln(C.e13,2);S.e9=ln(C.e9,2);S.e5=ln(C.e5,2);
 S.vol=pc.addHistogramSeries({priceFormat:{type:'volume'},priceScaleId:'vol',priceLineVisible:false,lastValueVisible:false});
 pc.priceScale('vol').applyOptions({scaleMargins:{top:0.8,bottom:0}});
 S.vs=pc.addLineSeries({color:C.vs,lineWidth:1,priceScaleId:'vol',priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});
 S.osc=oc.addLineSeries({color:'#26c6da',lineWidth:2,priceLineVisible:false});
 S.osc.createPriceLine({price:0,color:'#787b86',lineStyle:2,lineWidth:1,axisLabelVisible:false});
 const link=(a,b)=>{const ts=a.timeScale();
  const sub=ts.subscribeVisibleLogicalRangeChange||ts.subscribeVisibleLogicalRangeChanged;
  if(sub)sub.call(ts,r=>{if(r&&!sync){sync=true;b.timeScale().setVisibleLogicalRange(r);sync=false}})};
 link(pc,oc);link(oc,pc);
 pc.subscribeClick(onChartClick);pc.timeScale().applyOptions({rightOffset:8});
 pc.subscribeCrosshairMove(p=>legend(p&&p.seriesData&&p.time?k=>{const d=p.seriesData.get(S[k]);return d&&d.value}:null));
 const ro=new ResizeObserver(()=>{pc.resize($('price').clientWidth,$('price').clientHeight);oc.resize($('osc').clientWidth,$('osc').clientHeight)});
 ro.observe($('price'));ro.observe($('osc'));
}
let last={};
function legend(get){
 const g=k=>get?get(k):last[k];
 const sp=(c,t,v)=>`<span style="color:${c}">${t} ${f2(v)}</span>`;
 $('legend').innerHTML=sp(C.e5,'EMA 5',g('e5'))+sp(C.e9,'EMA 9',g('e9'))+sp(C.e13,'EMA 13',g('e13'))+
  sp(C.bb,'BB up',g('bbu'))+sp(C.bb,'BB low',g('bbl'))+sp(C.vs,'Vol SMA 9',g('vs'))+sp('#26c6da','Vol Osc %',g('osc'));
}
const BARS={};
let RNG='All';try{RNG=localStorage.getItem('rng')||'All'}catch(e){}
function applyRange(){
 const n=cur&&cur.bars?cur.bars.length:0;if(!n)return;
 const k={'6M':126,'1Y':252,'5Y':1260}[RNG];
 if(!k||n<=k)pc.timeScale().fitContent();else pc.timeScale().setVisibleLogicalRange({from:n-k,to:n+4});
 [['rg6','6M'],['rg1','1Y'],['rg5','5Y'],['rgA','All']].forEach(([id,r])=>{$(id).className=r===RNG?'on':''})}
async function show(sym){
 const s=DATA.stocks.find(x=>x.sym===sym)||DATA.stocks[0];if(!s)return;
 $('sel').value=s.sym;history.replaceState(null,'','#'+encodeURIComponent(s.sym));
 if(!BARS[s.sym]){$('info').textContent='Loading '+s.sym+'...';
  try{const r=await fetch(s.file+'?v='+encodeURIComponent(DATA.updated));BARS[s.sym]=await r.json()}
  catch(e){$('info').textContent=s.sym+' - could not load chart data';return}}
 if($('sel').value!==s.sym)return;
 s.bars=BARS[s.sym];
 if(!s.bars.length){$('info').textContent=s.sym+' - no price data';return}
 cur=s;s.map={};s.bars.forEach((b,i)=>{s.map[b[0]]=i});
 const t=s.bars.map(b=>b[0]),c=s.bars.map(b=>b[4]),v=s.bars.map(b=>b[5]);
 const bb=bands(c,20,2),v5=ema(v,5),v10=ema(v,10);
 const osc=v5.map((x,i)=>v10[i]?(x-v10[i])/v10[i]*100:null);
 const A={e5:ema(c,5),e9:ema(c,9),e13:ema(c,13),bbu:bb.up,bbm:bb.mid,bbl:bb.lo,vs:sma(v,9),osc};
 S.candle.setData(s.bars.map(b=>({time:b[0],open:b[1],high:b[2],low:b[3],close:b[4]})));
 S.vol.setData(s.bars.map(b=>({time:b[0],value:b[5],color:b[4]>=b[1]?'#26a69a66':'#ef535066'})));
 for(const k of Object.keys(A)){S[k].setData(ser(A[k],t));last[k]=A[k][A[k].length-1]}
 $('info').innerHTML=`${s.green?'&#128994; ':''}${s.name} (${s.sym}) &middot; <span style="color:${s.chg[0]==='-'?'#ef5350':'#26a69a'}">${s.chg}</span> &middot; Rs ${s.price} &middot; Vol ${s.vol} &middot; ${t[0].slice(0,4)}-${t[t.length-1].slice(0,4)}`+(s.badge?`<span class="new">${s.badge}</span>`:'')+(s.scan?'':'<span class="new" style="background:#6b7280">not in today scan</span>');
 $('tags').innerHTML=(s.score>=DATA.star?'<span class="chipt star">&#11088; '+s.score+'</span>':(s.score?'<span class="chipt">score '+s.score+'</span>':''))+(s.tags||[]).map(x=>`<span class="chipt">${esc(x)}</span>`).join('');
 $('wl').textContent=WL.includes(s.sym)?'\u2605':'\u2606';
 legend(null);redraw();applyRange()}
[['rg6','6M'],['rg1','1Y'],['rg5','5Y'],['rgA','All']].forEach(([id,r])=>{$(id).onclick=()=>{RNG=r;try{localStorage.setItem('rng',r)}catch(e){}applyRange()}});
const esc=t=>String(t==null?'':t).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const q=encodeURIComponent;
let cur=null;
function rsi(c,n){const out=Array(c.length).fill(null);let g=0,l=0;
 for(let i=1;i<c.length;i++){const d=c[i]-c[i-1],u=Math.max(d,0),w=Math.max(-d,0);
  if(i<=n){g+=u;l+=w;if(i===n){g/=n;l/=n;out[i]=l===0?100:100-100/(1+g/l)}}
  else{g=(g*(n-1)+u)/n;l=(l*(n-1)+w)/n;out[i]=l===0?100:100-100/(1+g/l)}}
 return out}
function techRows(bars){
 const c=bars.map(b=>b[4]),h=bars.map(b=>b[2]),l=bars.map(b=>b[3]),v=bars.map(b=>b[5]),o=bars.map(b=>b[1]);
 const n=c.length,i=n-1,px=c[i],rows=[],add=(k,val,sg,kind)=>rows.push([k,val,sg,kind]);
 const E={};[5,9,13,50,200].forEach(p=>{if(n>=p)E[p]=ema(c,p)[i]});
 Object.keys(E).forEach(p=>add('Close vs EMA '+p,f2(E[p]),px>E[p]?'Above - bullish':'Below - bearish',px>E[p]?'bull':'bear'));
 if(E[5]&&E[9]&&E[13]){const up=E[5]>E[9]&&E[9]>E[13],dn=E[5]<E[9]&&E[9]<E[13];
  add('EMA 5 / 9 / 13 order',up?'5 > 9 > 13':dn?'5 < 9 < 13':'mixed',up?'Bullish':dn?'Bearish':'Neutral',up?'bull':dn?'bear':'neu')}
 const r=rsi(c,14)[i];
 if(r!=null)add('RSI (14)',f2(r),r>70?'Overbought':r<30?'Oversold':r>=50?'Bullish':'Bearish',r>70?'neu':r<30?'bull':r>=50?'bull':'bear');
 if(n>=35){const m12=ema(c,12),m26=ema(c,26),line=m12.map((x,j)=>x-m26[j]),sg=ema(line,9),hist=line[i]-sg[i];
  add('MACD (12,26,9)',f2(line[i])+' / '+f2(sg[i]),hist>0?'Above signal - bullish':'Below signal - bearish',hist>0?'bull':'bear')}
 if(n>=20){const bb=bands(c,20,2),pb=(px-bb.lo[i])/(bb.up[i]-bb.lo[i]);
  add('Bollinger %B (20,2)',f2(pb),pb>1?'Above upper band':pb<0?'Below lower band':pb>0.5?'Upper half':'Lower half',pb>1?'neu':pb<0?'neu':pb>0.5?'bull':'bear')}
 if(n>=20){const vr=v[i]/sma(v,20)[i];
  add('Volume vs 20-day avg',f2(vr)+'x',vr>1.5?(c[i]>=o[i]?'High volume - bullish':'High volume - bearish'):'Normal',vr>1.5?(c[i]>=o[i]?'bull':'bear'):'neu')}
 const hi=Math.max(...h.slice(-250)),lo=Math.min(...l.slice(-250)),fh=(px/hi-1)*100;
 add('52-week range',f2(lo)+' - '+f2(hi),fh>-5?'Near 52w high ('+f2(fh)+'%)':px<lo*1.1?'Near 52w low':f2(fh)+'% from high',fh>-5?'bull':px<lo*1.1?'bear':'neu');
 return rows}
function renderTech(s){
 const rows=techRows(s.bars),B=rows.filter(r=>r[3]==='bull').length,D=rows.filter(r=>r[3]==='bear').length;
 const net=B-D,verdict=net>=2?'Bullish':net<=-2?'Bearish':'Neutral',kind=net>=2?'bull':net<=-2?'bear':'neu';
 const last=s.bars[s.bars.length-1],P=(last[2]+last[3]+last[4])/3;
 const L=s.bars.slice(-20);
 const lv=[['Resistance 2',P+(last[2]-last[3])],['Resistance 1',2*P-last[3]],['Pivot',P],['Support 1',2*P-last[2]],['Support 2',P-(last[2]-last[3])]];
 return `<div class="sum">Overall: <b class="${kind}">${verdict}</b> <span class="muted">(${B} bullish, ${D} bearish of ${rows.length} signals)</span></div>
 <table class="t">${rows.map(r=>`<tr><td>${esc(r[0])}<br><span class="muted">${esc(r[1])}</span></td><td class="${r[3]}">${esc(r[2])}</td></tr>`).join('')}</table>
 <h3>Support &amp; resistance</h3><table class="t">${lv.map(x=>`<tr><td>${x[0]}</td><td>${f2(x[1])}</td></tr>`).join('')}
 <tr><td>20-day high</td><td>${f2(Math.max(...L.map(b=>b[2])))}</td></tr><tr><td>20-day low</td><td>${f2(Math.min(...L.map(b=>b[3])))}</td></tr></table>
 <p class="muted">Worked out automatically from daily candles. For information only, not investment advice.</p>`}
function renderFund(s){
 let h='';const f=s.fund;
 if(f&&f.rows&&f.rows.length){
  if(f.sector||f.industry)h+=`<p class="muted">${esc(f.sector)}${f.sector&&f.industry?' &middot; ':''}${esc(f.industry)}</p>`;
  h+='<table class="t">'+f.rows.map(r=>`<tr><td>${esc(r[0])}</td><td>${esc(r[1])}</td></tr>`).join('')+'</table>';
 }else h+='<p class="muted">Key ratios could not be fetched right now. Use the links below for full financials.</p>';
 h+=`<h3>Full financials</h3>
 <a class="btn" href="https://www.screener.in/company/${q(s.sym)}/" target="_blank" rel="noopener">Screener.in</a>
 <a class="btn" href="https://www.tradingview.com/symbols/NSE-${q(s.sym)}/financials-overview/" target="_blank" rel="noopener">TradingView</a>
 <a class="btn" href="https://www.nseindia.com/get-quotes/equity?symbol=${q(s.sym)}" target="_blank" rel="noopener">NSE</a>
 <a class="btn" href="https://www.google.com/search?q=${q(s.name+' share fundamental analysis')}" target="_blank" rel="noopener">Google</a>`;
 return h}
function renderNews(s){
 let h='<h3>Latest news</h3>';
 if(s.news&&s.news.length)h+=s.news.map(n=>`<a class="it" href="${esc(n.u)}" target="_blank" rel="noopener"><b>${esc(n.t)}</b><span>${esc(n.s)}${n.s&&n.d?' &middot; ':''}${esc(n.d)}</span></a>`).join('');
 else h+='<p class="muted">No recent headlines found.</p>';
 h+=`<a class="btn" href="https://news.google.com/search?q=${q(s.name+' share')}&hl=en-IN&gl=IN&ceid=IN:en" target="_blank" rel="noopener">More news on Google News</a><h3>Popular videos</h3>`;
 if(s.videos&&s.videos.length)h+=s.videos.map(v=>`<div class="vidw"><a class="vid" href="https://www.youtube.com/watch?v=${esc(v.id)}" target="_blank" rel="noopener"><img loading="lazy" src="https://i.ytimg.com/vi/${esc(v.id)}/mqdefault.jpg" alt=""><span><b>${esc(v.t)}</b><br>${esc(v.ch)} &middot; ${esc(v.d)}</span></a><button class="btn az" data-u="https://www.youtube.com/watch?v=${esc(v.id)}" data-t="${esc(s.name)}">&#10024; Analyze &amp; save</button></div>`).join('');
 else h+='<p class="muted">Video list is not set up yet. Use the searches below.</p>';
 h+=`<a class="btn" href="https://www.youtube.com/results?search_query=${q(s.name+' share analysis')}&sp=CAM%253D" target="_blank" rel="noopener">Most viewed on YouTube</a>
 <a class="btn" href="https://www.youtube.com/results?search_query=${q(s.name+' share analysis')}&sp=CAI%253D" target="_blank" rel="noopener">Latest on YouTube</a>
 <button class="btn az" data-u="" data-t="${esc(s.name)}">&#10024; Analyze any YouTube link</button>`;
 return h}
function tab(k){['t1','t2','t3','t4'].forEach((id,j)=>{$(id).className=j+1===k?'on':''});
 $('pbody').innerHTML=k===1?renderNews(cur):k===2?renderFund(cur):k===3?renderTech(cur):renderTrade(cur);$('pbody').scrollTop=0;if(k===4)calc()}
function setupPanel(){
 $('nb').onclick=()=>{if(!cur)return;$('ptitle').textContent=cur.name+' ('+cur.sym+')';$('panel').style.display='flex';tab(1)};
 $('pclose').onclick=()=>{$('panel').style.display='none'};
 $('t1').onclick=()=>tab(1);$('t2').onclick=()=>tab(2);$('t3').onclick=()=>tab(3);$('t4').onclick=()=>tab(4);
 $('pbody').oninput=e=>{if(e.target&&e.target.id&&e.target.id.startsWith('c'))calc()}}
setupPanel();
let KIDX=[];
const tok=()=>{try{return localStorage.getItem('ghtok')||''}catch(e){return ''}};
function loadIdx(){return fetch('knowledge/index.json?'+Date.now()).then(r=>r.ok?r.json():[]).then(j=>{KIDX=j;return j}).catch(()=>[])}
function openAnalyze(url,topic){
 $('au').value=url||'';$('at').value=topic||'';$('astat').textContent='';
 $('atokbox').style.display=tok()?'none':'block';
 $('adl').innerHTML=KIDX.map(k=>`<option value="${esc(k.name)}">`).join('');
 $('amodal').style.display='flex'}
async function runAnalyze(){
 const url=$('au').value.trim(),topic=$('at').value.trim()||'General',st=$('astat');
 if(!/youtu\.?be/.test(url)){st.textContent='Paste a YouTube link first.';return}
 let t=tok();const nt=$('atok').value.trim();
 if(nt){t=nt;try{localStorage.setItem('ghtok',t)}catch(e){}}
 if(!t){st.textContent='Paste your GitHub token once (it stays on this phone).';$('atokbox').style.display='block';return}
 st.textContent='Starting...';
 const o=location.hostname.split('.')[0],r=location.pathname.split('/')[1];
 try{
  const res=await fetch(`https://api.github.com/repos/${o}/${r}/actions/workflows/analyze.yml/dispatches`,{method:'POST',
   headers:{Authorization:'Bearer '+t,Accept:'application/vnd.github+json','Content-Type':'application/json'},
   body:JSON.stringify({ref:'main',inputs:{url,topic}})});
  if(res.status===204)st.textContent='Started! You will get a notification in 1-3 minutes. Then open the \u{1F4DA} button.';
  else if(res.status===401||res.status===403){try{localStorage.removeItem('ghtok')}catch(e){}$('atokbox').style.display='block';st.textContent='GitHub rejected the token. Paste a new one (needs Actions: read and write).'}
  else if(res.status===404)st.textContent='Workflow not found. Check that analyze.yml is in .github/workflows.';
  else st.textContent='GitHub answered '+res.status+'.';
 }catch(e){st.textContent='Network error: '+e}}
const list=(t,a)=>a&&a.length?`<h3>${t}</h3><ul>${a.map(x=>`<li>${esc(typeof x==='string'?x:JSON.stringify(x))}</li>`).join('')}</ul>`:'';
function renderTopic(kb){
 const sy=kb.synthesis||{};
 let h=`<p class="muted">${kb.videos.length} video(s) &middot; updated ${esc(kb.updated||'')}</p>
 <button class="btn az go" data-u="" data-t="${esc(kb.name)}">&#10024; Add another video</button>
 <div class="sum"><b>${esc(sy.headline||'')}</b><br><span class="muted">${esc(sy.overview||'')}</span></div>`;
 if(sy.themes&&sy.themes.length)h+=`<h3>Main themes</h3><ul>${sy.themes.map(t=>`<li><b>${esc(t.title)}</b> - ${esc(t.detail)}</li>`).join('')}</ul>`;
 h+=list('Videos agree on',sy.agreements)+list('Videos disagree on',sy.disagreements)+list('What to do / watch',sy.actionable)+list('Risks &amp; cautions',sy.risks)+list('Open questions',sy.open_questions);
 h+='<h3>Videos</h3>'+kb.videos.slice().reverse().map((v,i)=>`<details><summary>${esc(v.title)}<span class="chip">${esc(v.sentiment||'')}</span></summary>
  <p class="muted">${esc(v.channel)} &middot; added ${esc(v.added)} &middot; read from ${v.source==='transcript'?'transcript':'video'}</p>
  <p>${esc(v.summary)}</p>${list('Key points',v.key_points)}${list('Insights',v.insights)}${list('Claims to verify',v.claims_to_verify)}${list('Actionable',v.actionable)}
  ${v.stocks&&v.stocks.length?`<h3>Stocks mentioned</h3><ul>${v.stocks.map(x=>`<li>${esc(x.name)} (${esc(x.stance)}) - ${esc(x.note)}</li>`).join('')}</ul>`:''}
  <p class="muted">${esc(v.quality||'')}</p>
  <a class="btn" href="${esc(v.url)}" target="_blank" rel="noopener">Watch</a>${v.source==='transcript'?`<a class="btn" href="knowledge/transcripts/${esc(v.id)}.txt" target="_blank" rel="noopener">Transcript</a>`:''}</details>`).join('');
 return h}
function kList(){
 $('ktitle').textContent='Knowledge base';$('kback').style.display='none';
 return loadIdx().then(ix=>{$('kbody').innerHTML=ix.length?
  ix.map(k=>`<a class="it kt" href="#k=${q(k.slug)}" data-s="${esc(k.slug)}"><b>${esc(k.name)}</b><span>${k.videos} video(s) &middot; ${esc(k.updated)}</span><span>${esc(k.headline)}</span></a>`).join('')+
  '<button class="btn az" data-u="" data-t="">&#10024; Analyze a new video</button>':
  '<p class="muted">Nothing saved yet. Open a stock, tap News &amp; Analysis, then tap Analyze &amp; save under any video.</p><button class="btn az" data-u="" data-t="">&#10024; Analyze a video</button>'})}
function openK(slug){
 $('kpanel').style.display='flex';
 if(!slug)return kList();
 $('kbody').innerHTML='<p class="muted">Loading...</p>';
 return fetch(`knowledge/${q(slug)}.json?`+Date.now()).then(r=>r.json()).then(kb=>{
  $('ktitle').textContent=kb.name;$('kback').style.display='inline-block';$('kbody').innerHTML=renderTopic(kb);$('kbody').scrollTop=0
 }).catch(()=>{$('kbody').innerHTML='<p class="muted">Could not load this topic yet. It can take a minute after the notification.</p>'})}
function setupK(){
 $('kb').onclick=()=>openK('');$('kclose').onclick=()=>{$('kpanel').style.display='none'};$('kback').onclick=()=>kList();
 const az=e=>{const b=e.target.closest&&e.target.closest('.az');if(b)openAnalyze(b.dataset.u,b.dataset.t)};
 $('pbody').onclick=az;
 $('kbody').onclick=e=>{az(e);const t=e.target.closest&&e.target.closest('.kt');if(t){e.preventDefault();openK(t.dataset.s)}};
 $('acancel').onclick=()=>{$('amodal').style.display='none'};$('ago').onclick=runAnalyze;
 loadIdx()}
setupK();
// ---------- watchlist ----------
let REPO=[],WL=[],WLN={},PEND={add:[],del:[]},ORDER=[];
const lsGet=(k,d)=>{try{return JSON.parse(localStorage.getItem(k))||d}catch(e){return d}};
const lsSet=(k,v)=>{try{localStorage.setItem(k,JSON.stringify(v))}catch(e){}};
function toast(m){const t=$('toast');t.textContent=m;t.style.display='block';clearTimeout(toast.h);toast.h=setTimeout(()=>{t.style.display='none'},2800)}
function wlEffective(){
 PEND=lsGet('wlp',{add:[],del:[]});const rs=REPO.map(x=>x.sym);
 PEND.add=PEND.add.filter(x=>!rs.includes(x.sym));PEND.del=PEND.del.filter(x=>rs.includes(x));lsSet('wlp',PEND);
 const m={};REPO.forEach(x=>{m[x.sym]=x.name});PEND.add.forEach(x=>{m[x.sym]=x.name});PEND.del.forEach(x=>{delete m[x]});
 WLN=m;WL=Object.keys(m)}
async function loadWl(){
 REPO=await fetch('watchlist.json?'+Date.now()).then(r=>r.ok?r.json():[]).catch(()=>[]);
 if(!Array.isArray(REPO))REPO=[];wlEffective()}
const grp=s=>s.score>=DATA.star?0:WL.includes(s.sym)?1:s.green?2:3;
function buildSel(keep){
 const L=[[],[],[],[]];DATA.stocks.forEach(s=>L[grp(s)].push(s));
 L[0].sort((a,b)=>b.score-a.score);L[1].sort((a,b)=>b.score-a.score);
 const T=['\u2B50 Top setups','\u2605 Watchlist','\u{1F7E2} Rs 100-1000','Others'],M=['\u2B50 ','\u2605 ','\u{1F7E2} ',''];
 ORDER=[];
 $('sel').innerHTML=L.map((a,g)=>a.length?`<optgroup label="${T[g]}">`+a.map(s=>{ORDER.push(s.sym);
  return `<option value="${esc(s.sym)}">${M[g]}${esc(s.sym)}  ${s.chg}${s.score?' \u00b7 '+s.score:''}${s.scan?'':' (watch)'}</option>`}).join('')+'</optgroup>':'').join('');
 if(keep)$('sel').value=keep}
async function syncWl(){
 let t=tok();
 if(!t){t=((typeof prompt==='function'?prompt('Paste your GitHub token to save the watchlist (it stays on this phone):'):'')||'').trim();
  if(t){try{localStorage.setItem('ghtok',t)}catch(e){}}}
 if(!t){toast('Saved on this phone only');return}
 const o=location.hostname.split('.')[0],r=location.pathname.split('/')[1];
 try{
  const res=await fetch(`https://api.github.com/repos/${o}/${r}/actions/workflows/watchlist.yml/dispatches`,{method:'POST',
   headers:{Authorization:'Bearer '+t,Accept:'application/vnd.github+json','Content-Type':'application/json'},
   body:JSON.stringify({ref:'main',inputs:{list:JSON.stringify(WL.map(x=>({s:x,n:WLN[x]||x})))}})});
  if(res.status===204)toast('Watchlist saved');
  else if(res.status===401||res.status===403){try{localStorage.removeItem('ghtok')}catch(e){}toast('GitHub rejected the token')}
  else toast('GitHub answered '+res.status)
 }catch(e){toast('Could not reach GitHub')}}
async function toggleWl(s){
 const on=WL.includes(s.sym);
 if(on){if(PEND.add.some(x=>x.sym===s.sym))PEND.add=PEND.add.filter(x=>x.sym!==s.sym);else PEND.del.push(s.sym)}
 else{if(PEND.del.includes(s.sym))PEND.del=PEND.del.filter(x=>x!==s.sym);else PEND.add.push({sym:s.sym,name:s.name})}
 lsSet('wlp',PEND);wlEffective();buildSel(s.sym);
 $('wl').textContent=WL.includes(s.sym)?'\u2605':'\u2606';
 toast(WL.includes(s.sym)?'Added to watchlist':'Removed from watchlist');
 await syncWl()}
// ---------- lines you draw (saved on this phone) ----------
const PAL=['#ffeb3b','#00e5ff','#2979ff','#ff9800','#66bb6a','#ef5350','#ffffff'];
let DR=lsGet('draw',{}),dMode=null,dCol=PAL[0],dPend=null,dSer=[],dLn=[];
const wd=d=>{const w=d.getUTCDay();return w!==0&&w!==6};
function idxToDate(i){const b=cur.bars,n=b.length;if(i<=0)return b[0][0];if(i<n)return b[i][0];
 const d=new Date(b[n-1][0]+'T00:00:00Z');let k=i-(n-1);while(k>0){d.setUTCDate(d.getUTCDate()+1);if(wd(d))k--}return d.toISOString().slice(0,10)}
function dateToIdx(s){const b=cur.bars,n=b.length,m=cur.map[s];if(m!==undefined)return m;
 if(s>b[n-1][0]){const d=new Date(b[n-1][0]+'T00:00:00Z');let k=0;while(d.toISOString().slice(0,10)<s){d.setUTCDate(d.getUTCDate()+1);if(wd(d))k++}return n-1+k}
 let lo=0,hi=n-1;while(lo<hi){const mid=(lo+hi+1)>>1;if(b[mid][0]<=s)lo=mid;else hi=mid-1}return lo}
function clearDrawn(){dSer.forEach(x=>{try{pc.removeSeries(x)}catch(e){}});dLn.forEach(x=>{try{S.candle.removePriceLine(x)}catch(e){}});dSer=[];dLn=[]}
function redraw(){
 clearDrawn();if(!cur)return;
 if(cur.res)dLn.push(S.candle.createPriceLine({price:cur.res,color:'#78909c',lineWidth:1,lineStyle:2,axisLabelVisible:true,title:'30d high'}));
 (DR[cur.sym]||[]).forEach(d=>{
  if(d.t==='h'){dLn.push(S.candle.createPriceLine({price:d.p,color:d.c,lineWidth:2,lineStyle:0,axisLabelVisible:true,title:''}));return}
  const i1=dateToIdx(d.d1),i2=dateToIdx(d.d2);if(i1===i2)return;
  const a=i1<i2?[i1,d.p1]:[i2,d.p2],b=i1<i2?[i2,d.p2]:[i1,d.p1];
  const sl=(b[1]-a[1])/(b[0]-a[0]),end=Math.max(b[0],cur.bars.length-1)+25,pts=[];
  for(let k=a[0];k<=end;k++)pts.push({time:idxToDate(k),value:a[1]+sl*(k-a[0])});
  const sr=pc.addLineSeries({color:d.c,lineWidth:2,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});
  sr.setData(pts);dSer.push(sr)})}
function addDraw(o){const L=DR[cur.sym]||(DR[cur.sym]=[]);L.push(o);if(L.length>30)L.shift();lsSet('draw',DR);redraw()}
function setMode(m){dMode=(m&&dMode!==m)?m:null;dPend=null;
 $('dh').className=dMode==='h'?'on':'';$('dl').className=dMode==='l'?'on':'';
 $('dst').textContent=dMode==='h'?'Tap where the line should go':dMode==='l'?'Tap the first point':''}
function onChartClick(p){
 if(!dMode||!cur||!p||!p.point)return;
 const price=S.candle.coordinateToPrice(p.point.y),lg=pc.timeScale().coordinateToLogical(p.point.x);
 if(price==null||lg==null)return;
 const idx=Math.round(lg);
 if(dMode==='h'){addDraw({t:'h',p:+price.toFixed(2),c:dCol});return}
 if(!dPend){dPend={i:idx,p:price};$('dst').textContent='Tap the second point';return}
 if(idx===dPend.i){$('dst').textContent='Pick a different second point';return}
 addDraw({t:'l',d1:idxToDate(dPend.i),p1:+dPend.p.toFixed(2),d2:idxToDate(idx),p2:+price.toFixed(2),c:dCol});
 dPend=null;$('dst').textContent='Tap the first point of another line'}
function setupDraw(){
 PAL.forEach((c,i)=>{$('dc'+i).onclick=()=>{dCol=c;PAL.forEach((_,j)=>{$('dc'+j).className='dot'+(j===i?' on':'')})}});
 $('dc0').className='dot on';
 $('dh').onclick=()=>setMode('h');$('dl').onclick=()=>setMode('l');
 $('dr').onclick=()=>{const on=$('dbar').style.display!=='flex';$('dbar').style.display=on?'flex':'none';if(!on)setMode(null)};
 $('du').onclick=()=>{if(!cur)return;(DR[cur.sym]||[]).pop();lsSet('draw',DR);redraw()};
 $('dx').onclick=()=>{if(!cur||!(DR[cur.sym]||[]).length)return;if(confirm('Delete all your lines on '+cur.sym+'?')){DR[cur.sym]=[];lsSet('draw',DR);redraw()}}}
setupDraw();
// ---------- trade tab: setup score + profit calculator ----------
let CAL=lsGet('cal',{inv:15000,chg:50,sl:2});
function atrPct(b){const i=b.length-1;let s=0;for(let j=i-13;j<=i;j++)s+=Math.max(b[j][2]-b[j][3],Math.abs(b[j][2]-b[j-1][4]),Math.abs(b[j][3]-b[j-1][4]));return s/14/b[i][4]*100}
function renderTrade(s){
 const sc=s.score||0,star=sc>=DATA.star;
 return `<div class="sum">Setup score: <b class="${star?'bull':sc>=40?'neu':'bear'}">${sc}/100</b>${star?' &#11088; Top setup':''}<br>
 <span class="muted">How closely today's candle matches the winning trades saved in your playbook.</span></div>
 ${s.tags&&s.tags.length?`<ul>${s.tags.map(t=>`<li>${esc(t)}</li>`).join('')}</ul>`:'<p class="muted">No playbook patterns matched.</p>'}
 <h3>Profit calculator</h3><div class="calc"><div class="g2">
 <div><label>Investment (Rs)</label><input id="ci" type="number" value="${CAL.inv}"></div>
 <div><label>Buy price</label><input id="cp" type="number" step="0.05" value="${parseFloat(s.price)}"></div>
 <div><label>Charges per trade (Rs)</label><input id="cc" type="number" value="${CAL.chg}"></div>
 <div><label>Stop-loss %</label><input id="cs" type="number" step="0.1" value="${CAL.sl}"></div></div>
 <p class="muted">Charges are an estimate: about 50 for a delivery trade and 30 for intraday. Check your broker's contract note.</p>
 <div id="cr"></div></div>`}
function calc(){
 const inv=+$('ci').value,p=+$('cp').value,ch=+$('cc').value,sl=+$('cs').value;
 CAL={inv,chg:ch,sl};lsSet('cal',CAL);
 if(!(inv>0&&p>0)){$('cr').innerHTML='';return}
 const q=Math.floor(inv/p);if(q<1){$('cr').innerHTML='<p class="muted">The price is higher than your investment.</p>';return}
 const rows=[300,400,500].map(N=>{const tp=p+(N+ch)/q;return `<tr><td>Net Rs ${N}</td><td>${f2(tp)}</td><td>+${((tp/p-1)*100).toFixed(2)}%</td></tr>`}).join('');
 const slp=p*(1-sl/100),loss=q*(p-slp)+ch,a=cur&&cur.bars&&cur.bars.length>20?atrPct(cur.bars):null;
 $('cr').innerHTML=`<p>Quantity: <b>${q}</b> shares &middot; Invested: <b>Rs ${(q*p).toFixed(0)}</b></p>
 <table class="t"><tr><td class="muted">Goal</td><td class="muted">Sell at</td><td class="muted">Price must rise</td></tr>${rows}</table>
 <p>Stop-loss at <b>${f2(slp)}</b>: you would lose about <b>Rs ${loss.toFixed(0)}</b> including charges. Reward to risk for a Rs 400 goal: <b>${(400/loss).toFixed(2)} : 1</b></p>
 ${a?`<p class="muted">Average daily range (ATR 14): ${a.toFixed(1)}%. A Rs 400 goal needs roughly ${((((p+(400+ch)/q)/p-1)*100)/a).toFixed(1)} days of average movement (a rough guide only).</p>`:''}`}
function setupFs(){const b=$('fs'),de=document.documentElement;
 if(!de||!de.requestFullscreen){b.style.display='none';return}
 b.onclick=()=>{if(document.fullscreenElement){document.exitFullscreen();try{screen.orientation.unlock()}catch(e){}}
  else de.requestFullscreen().then(()=>{try{screen.orientation.lock('landscape').catch(()=>{})}catch(e){}}).catch(()=>{})}}
setupFs();
fetch('data.json?'+Date.now()).then(r=>r.json()).then(async d=>{
 DATA=d;$('foot').textContent='Updated '+d.updated+' | Daily candles: Yahoo Finance | Scan: Chartink | Not investment advice';
 const hk=decodeURIComponent(location.hash.slice(1));if(hk.startsWith('k='))openK(hk.slice(2));
 if(!d.stocks.length){$('info').innerHTML='<div class="msg">No stocks to show right now.</div>';return}
 await loadWl();
 buildSel();
 build();
 $('sel').onchange=()=>show($('sel').value);
 const step=k=>{const i=ORDER.indexOf($('sel').value);show(ORDER[(i+k+ORDER.length)%ORDER.length])};
 $('prev').onclick=()=>step(-1);$('next').onclick=()=>step(1);
 $('wl').onclick=()=>{if(cur)toggleWl(cur)};
 const hh=decodeURIComponent(location.hash.slice(1));
 show(hh.startsWith('k=')?ORDER[0]:(hh||ORDER[0]));
}).catch(e=>{$('info').innerHTML='<div class="msg">Could not load data: '+e+'</div>'});
</script></body></html>
"""


# --------------------------------------------------------------------------
# Chartink
# --------------------------------------------------------------------------
def run_scan():
    s = (cf_requests.Session(impersonate="chrome124") if cf_requests
         else requests.Session())
    s.headers["User-Agent"] = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
    page = s.get(SCREENER_URL, timeout=30)
    page.raise_for_status()
    token = BeautifulSoup(page.text, "html.parser").find(
        "meta", {"name": "csrf-token"})["content"]
    resp = s.post(
        PROCESS_URL,
        headers={"X-CSRF-TOKEN": token, "Referer": SCREENER_URL},
        data={"scan_clause": SCAN_CLAUSE},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json().get("data", [])


def main():
    try:
        rows = run_scan()
    except Exception as e:
        notify("Scanner failed", f"Could not run the Chartink scan: {e}", "high")
        raise

    picks = [
        r for r in rows
        if float(r.get("volume", 0)) > MIN_VOLUME
        and float(r.get("per_chg", 0)) > MIN_PCT_CHANGE
    ]
    picks.sort(key=lambda r: float(r["per_chg"]), reverse=True)

    now = datetime.now(IST)
    day = data_date(now)
    history = load_history()
    pb = load_playbook()
    watch = load_watchlist()
    stamp = now.strftime("%d %b %Y, %H:%M IST")

    if not picks:
        notify("EMA scan: no matches",
               f"{len(rows)} stocks passed the EMA scan, none had volume > 1 lakh "
               f"and change > {MIN_PCT_CHANGE}%.")
        save_history(history, day, [])
        if watch:    # still refresh the watchlist charts
            try:
                build_site([], {}, stamp, now, pb, watch)
            except Exception as e:
                print("Site build failed:", e)
        git_publish(["docs", "state"], "Update history")
        return

    # Check every stock against your playbook of winning setups
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda r: score_symbol(r["nsecode"], now, pb), picks[:MAX_SCORED]))
    star = [r for r in picks if score_of(r["nsecode"])[0] >= pb["star_score"]]
    star.sort(key=lambda r: score_of(r["nsecode"])[0], reverse=True)
    rest = [r for r in picks if r not in star]
    green = [r for r in rest if is_green(r)]
    others = [r for r in rest if not is_green(r)]

    star_shown = star[:MAX_ROWS]
    green_shown = green[:max(0, MAX_ROWS - len(star_shown))]
    others_shown = others[:max(0, MAX_ROWS - len(star_shown) - len(green_shown))]
    shown = star_shown + green_shown + others_shown
    hidden = len(picks) - len(shown)
    badges = make_badges(history, picks, day)
    title = f"EMA scan: {len(picks)} stocks" + (f", {len(star)} top setups" if star else "")

    # Chart website: build it, save history, publish (before notifying)
    save_history(history, day, [r["nsecode"] for r in picks])
    failed = 0
    try:
        failed = build_site(shown, badges, stamp, now, pb, watch)
    except Exception as e:
        print("Site build failed:", e)
    git_publish(["docs", "state"], "Update charts and history")

    # 1) tap-to-open list
    notify(title, link_list([
        ("Top setups", "\u2B50", star_shown, len(star), True),
        (f"Rs {GREEN_MIN_PRICE}-{GREEN_MAX_PRICE}", "\U0001F7E2", green_shown, len(green), False),
        ("Others", "\u26AA", others_shown, len(others), False)], badges))

    # 2) picture card
    try:
        png = draw_card([
            (f"Top setups   ({len(star)})", star_shown, (217, 119, 6), (245, 158, 11), (254, 243, 199), True),
            (f"Rs {GREEN_MIN_PRICE} - {GREEN_MAX_PRICE}   ({len(green)})", green_shown,
             (22, 163, 74), (34, 197, 94), (187, 247, 208), False),
            (f"Others   ({len(others)})", others_shown,
             (100, 116, 139), (148, 163, 184), (219, 226, 235), False)],
            badges, stamp, picks, hidden, len(star))
        notify_image(title, summary_line(picks, len(star)), png)
    except Exception as e:
        notify("Picture card failed", f"Could not send the image: {e}", "low")

    if failed:
        notify("Some charts unavailable",
               f"No price data for {failed} stock(s) from Yahoo Finance.", "low")


if __name__ == "__main__":
    main()
