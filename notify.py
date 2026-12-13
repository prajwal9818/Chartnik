"""
Runs the Chartink EMA 5/8/13 scan, keeps stocks with volume > 1 lakh and
change > 2%, and sends the list to your phone through ntfy.sh.

Needs the environment variable NTFY_TOPIC (your private topic name).
"""
import os
from datetime import datetime, timedelta, timezone
import requests
from bs4 import BeautifulSoup

try:
    # Makes requests look like real Chrome at the network level (helps if blocked)
    from curl_cffi import requests as cf_requests
except ImportError:
    cf_requests = None

SCREENER_URL = "https://chartink.com/screener/copy-ema-5-8-13-crossover-210"
PROCESS_URL = "https://chartink.com/screener/process"

MIN_VOLUME = 100_000
MIN_PCT_CHANGE = 2.0
GREEN_BELOW_VOLUME = 1_000_000   # 1000K = 10 lakh

# Exact clause copied from the Chartink screener.
SCAN_CLAUSE = (
    "( {cash} ( daily close > daily ema ( close,5 ) and 1 day ago close <= 1 day ago ema ( close,5 ) "
    "and daily close > daily ema ( close,8 ) and 1 day ago close <= 1 day ago ema ( close,8 ) "
    "and daily close > daily ema ( close,13 ) and 1 day ago close <= 1 day ago ema ( close,13 ) "
    "and daily volume > ( 1 day ago volume + 2 days ago volume + 3 days ago volume ) / 3 ) )"
)

TOPIC = os.environ["NTFY_TOPIC"]


def notify(title, body, priority="default"):
    headers = {"Title": title, "Priority": priority, "Markdown": "yes"}

    # "Run scan now" button: tapping it in the ntfy app starts this workflow.
    token = os.environ.get("DISPATCH_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if token and repo:
        url = (f"https://api.github.com/repos/{repo}"
               "/actions/workflows/scan.yml/dispatches")
        headers["Actions"] = (
            f"http, Run scan now, {url}, method=POST, "
            f"headers.Authorization='Bearer {token}', "
            "headers.Accept=application/vnd.github+json, "
            "body='{\"ref\":\"main\"}'"
        )

    requests.post(
        f"https://ntfy.sh/{TOPIC}",
        data=body.encode("utf-8"),
        headers=headers,
        timeout=30,
    )


def fmt_vol(v):
    v = float(v)
    if v >= 1e7:
        return f"{v / 1e7:.1f}Cr"
    if v >= 1e5:
        return f"{v / 1e5:.1f}L"
    return f"{v / 1e3:.0f}K"


def make_table(rows):
    header = f"   {'SYMBOL':<11} {'CHG%':>6} {'CLOSE':>8} {'VOL':>6}"
    lines = [header, "-" * len(header)]
    for r in rows:
        mark = "\U0001F7E2" if float(r["volume"]) < GREEN_BELOW_VOLUME else "\u26AA"
        lines.append(
            f"{mark} {r['nsecode'][:11]:<11} {float(r['per_chg']):>+6.2f} "
            f"{float(r['close']):>8.2f} {fmt_vol(r['volume']):>6}"
        )
    return "\n".join(lines)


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

    if not picks:
        notify("EMA scan: no matches",
               f"{len(rows)} stocks passed the EMA scan, none had volume > 1 lakh "
               f"and change > {MIN_PCT_CHANGE}%.")
        return

    table = make_table(picks[:25])
    stamp = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d %b %H:%M IST")
    body = (f"{len(picks)} matches - {stamp}\n"
            f"\U0001F7E2 = volume below 10 lakh (1000K)\n\n```\n{table}\n```")
    notify(f"EMA scan: {len(picks)} stocks", body, "high")


if __name__ == "__main__":
    main()
