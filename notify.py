"""
Runs the Chartink EMA 5/8/13 scan and sends two notifications to your phone (ntfy):
  1. a tap-to-open list (each stock opens its TradingView chart)
  2. a picture card with colours, change bars, NEW / streak tags and a summary

Needs the environment variable NTFY_TOPIC. Optional: DISPATCH_TOKEN for the
"Run scan now" button.
"""
import io
import json
import os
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
    """Buttons under the notification: Run scan now + Open Chartink."""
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
    return "; ".join(actions)


def notify(title, body, priority="default"):
    requests.post(
        NTFY_URL,
        data=body.encode("utf-8"),
        headers={"Title": title, "Priority": priority, "Markdown": "yes",
                 "Actions": action_header()},
        timeout=30,
    )


def notify_image(title, message, png_bytes, priority="high"):
    requests.put(
        NTFY_URL,
        data=png_bytes,
        headers={"Filename": "ema_scan.png", "Title": title, "Message": message,
                 "Priority": priority, "Actions": action_header()},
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


def summary_line(picks):
    avg = sum(float(r["per_chg"]) for r in picks) / len(picks)
    top = ", ".join(f"{r['nsecode']} +{float(r['per_chg']):.1f}%" for r in picks[:3])
    return f"{len(picks)} matches | avg +{avg:.1f}% | top: {top}"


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
def link_list(green, others, badges):
    def line(r, mark):
        tag = f" **{badges[r['nsecode']]}**" if r["nsecode"] in badges else ""
        return (f"- {mark} [{r['nsecode']}]({chart_link(r['nsecode'])}) "
                f"+{float(r['per_chg']):.1f}% | Rs {fmt_price(r['close'])} | "
                f"{fmt_vol(r['volume'])}{tag}")

    parts = ["Tap a stock to open its chart"]
    if green:
        parts.append(f"**\U0001F7E2 Rs {GREEN_MIN_PRICE}-{GREEN_MAX_PRICE} ({len(green)})**\n"
                     + "\n".join(line(r, "\U0001F7E2") for r in green))
    if others:
        parts.append(f"**Others ({len(others)})**\n"
                     + "\n".join(line(r, "\u26AA") for r in others))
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


def draw_card(green, others, badges, stamp, picks, total_hidden):
    W, ROW, BAND, HEAD = 1080, 66, 56, 230
    n_rows = len(green) + len(others)
    n_bands = (1 if green else 0) + (1 if others else 0)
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
    if badges:
        stats += f"   |   {n_new} new"
    d.text((30, 136), stats, font=load_font(True, 31), fill="white")
    top = "   ".join(f"{r['nsecode']} +{float(r['per_chg']):.1f}%" for r in picks[:3])
    d.text((30, 184), "Top: " + top, font=f_sub, fill=(204, 251, 241))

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

    def section(rows, label, band_color, dot_color, bar_color):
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
            badge = badges.get(r["nsecode"])
            if badge:
                bx = 72 + d.textlength(sym, font=f_sym) + 12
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

    if green:
        section(green, f"Rs {GREEN_MIN_PRICE} - {GREEN_MAX_PRICE}   ({len(green)})",
                (22, 163, 74), (34, 197, 94), (187, 247, 208))
    if others:
        section(others, f"Others   ({len(others)})",
                (100, 116, 139), (148, 163, 184), (219, 226, 235))

    if total_hidden:
        d.text((30, y + 10), f"+ {total_hidden} more not shown", font=f_sub, fill=grey)
        y += 50
    d.text((30, y + 18), "NEW = first day in scan  |  2d, 3d = days in a row",
           font=load_font(False, 22), fill=(107, 114, 128))

    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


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

    if not picks:
        notify("EMA scan: no matches",
               f"{len(rows)} stocks passed the EMA scan, none had volume > 1 lakh "
               f"and change > {MIN_PCT_CHANGE}%.")
        save_history(history, day, [])
        return

    badges = make_badges(history, picks, day)
    green = [r for r in picks if is_green(r)]
    others = [r for r in picks if not is_green(r)]
    green_shown = green[:MAX_ROWS]
    others_shown = others[:max(0, MAX_ROWS - len(green_shown))]
    hidden = len(picks) - len(green_shown) - len(others_shown)
    stamp = now.strftime("%d %b %Y, %H:%M IST")
    title = f"EMA scan: {len(picks)} stocks"

    # 1) tap-to-open list
    notify(title, link_list(green_shown, others_shown, badges))

    # 2) picture card
    try:
        png = draw_card(green_shown, others_shown, badges, stamp, picks, hidden)
        notify_image(title, summary_line(picks), png)
    except Exception as e:
        notify("Picture card failed", f"Could not send the image: {e}", "low")

    save_history(history, day, [r["nsecode"] for r in picks])


if __name__ == "__main__":
    main()
