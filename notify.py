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
EMA_PERIODS = (5, 8, 13) # lines drawn on each chart
CHART_DAYS = 60          # trading days shown on each chart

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
    base = page_url()

    def href(sym):
        return f"{base}#{quote(sym, safe='')}" if base else chart_link(sym)

    def line(r, mark):
        tag = f" **{badges[r['nsecode']]}**" if r["nsecode"] in badges else ""
        return (f"- {mark} [{r['nsecode']}]({href(r['nsecode'])}) "
                f"+{float(r['per_chg']):.1f}% | Rs {fmt_price(r['close'])} | "
                f"{fmt_vol(r['volume'])}{tag}")

    head = f"[Open charts for all stocks]({base})" if base else "Tap a stock to open its chart"
    parts = [head]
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
    r = s.get(url, params={"range": "1y", "interval": "1d"},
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


def build_site(green, others, badges, stamp, now):
    """Writes docs/index.html and docs/data.json. Returns number of stocks without chart data."""
    stocks, failed = [], 0
    for r in green + others:
        sym = r["nsecode"]
        try:
            bars = fetch_ohlcv(sym, now)
        except Exception as e:
            print(f"No chart data for {sym}: {e}")
            failed += 1
            continue
        stocks.append({
            "sym": sym, "name": r.get("name") or sym, "green": is_green(r),
            "chg": f"+{float(r['per_chg']):.1f}%", "price": fmt_price(r["close"]),
            "vol": fmt_vol(r["volume"]), "badge": badges.get(sym, ""), "bars": bars,
        })
    os.makedirs("docs", exist_ok=True)
    with open("docs/data.json", "w") as f:
        json.dump({"updated": stamp, "stocks": stocks}, f, separators=(",", ":"))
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
#price{flex:1 1 0;min-height:0}
#osc{flex:0 0 22%;min-height:70px;max-height:170px;border-top:1px solid #2a2e39}
#foot{flex:none;padding:4px 10px;font-size:11px;color:#787b86;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.new{background:#f97316;color:#fff;border-radius:5px;padding:1px 6px;font-size:11px;margin-left:6px}
.msg{padding:30px 14px;text-align:center;color:#9ca3af}
@media (orientation:landscape) and (max-height:520px){
 #info{order:0;width:auto;flex:2;min-width:0}
 select{padding:6px;font-size:15px;flex:1.2}button{padding:6px 12px}
 #foot{display:none}#osc{flex-basis:24%}
}
</style></head><body>
<div class="bar"><button id="prev">&lsaquo;</button><select id="sel"></select><button id="next">&rsaquo;</button><button id="fs" title="Fullscreen / landscape">&#x26F6;</button><div id="info"></div></div>
<div id="legend"></div>
<div id="price"></div><div id="osc"></div><div id="foot"></div>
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
function show(sym){
 const s=DATA.stocks.find(x=>x.sym===sym)||DATA.stocks[0];if(!s)return;
 if(!s.bars.length){$('info').textContent=s.sym+' - no price data';return}
 $('sel').value=s.sym;history.replaceState(null,'','#'+encodeURIComponent(s.sym));
 const t=s.bars.map(b=>b[0]),c=s.bars.map(b=>b[4]),v=s.bars.map(b=>b[5]);
 const bb=bands(c,20,2),v5=ema(v,5),v10=ema(v,10);
 const osc=v5.map((x,i)=>v10[i]?(x-v10[i])/v10[i]*100:null);
 const A={e5:ema(c,5),e9:ema(c,9),e13:ema(c,13),bbu:bb.up,bbm:bb.mid,bbl:bb.lo,vs:sma(v,9),osc};
 S.candle.setData(s.bars.map(b=>({time:b[0],open:b[1],high:b[2],low:b[3],close:b[4]})));
 S.vol.setData(s.bars.map(b=>({time:b[0],value:b[5],color:b[4]>=b[1]?'#26a69a66':'#ef535066'})));
 for(const k of Object.keys(A)){S[k].setData(ser(A[k],t));last[k]=A[k][A[k].length-1]}
 $('info').innerHTML=`${s.green?'&#128994; ':''}${s.name} (${s.sym}) &middot; <span style="color:#26a69a">${s.chg}</span> &middot; Rs ${s.price} &middot; Vol ${s.vol}`+(s.badge?`<span class="new">${s.badge}</span>`:'');
 legend(null);
 const n=t.length;pc.timeScale().setVisibleLogicalRange({from:Math.max(0,n-130),to:n+4});
}
function setupFs(){const b=$('fs'),de=document.documentElement;
 if(!de||!de.requestFullscreen){b.style.display='none';return}
 b.onclick=()=>{if(document.fullscreenElement){document.exitFullscreen();try{screen.orientation.unlock()}catch(e){}}
  else de.requestFullscreen().then(()=>{try{screen.orientation.lock('landscape').catch(()=>{})}catch(e){}}).catch(()=>{})}}
setupFs();
fetch('data.json?'+Date.now()).then(r=>r.json()).then(d=>{
 DATA=d;$('foot').textContent='Updated '+d.updated+' | Daily candles: Yahoo Finance | Scan: Chartink | Not investment advice';
 if(!d.stocks.length){$('info').innerHTML='<div class="msg">No stocks to show right now.</div>';return}
 $('sel').innerHTML=d.stocks.map(s=>`<option value="${s.sym}">${s.green?'\u{1F7E2} ':''}${s.sym}  ${s.chg}</option>`).join('');
 build();
 const idx=()=>d.stocks.findIndex(x=>x.sym===$('sel').value);
 $('sel').onchange=()=>show($('sel').value);
 $('prev').onclick=()=>{$('sel').selectedIndex=(idx()-1+d.stocks.length)%d.stocks.length;show($('sel').value)};
 $('next').onclick=()=>{$('sel').selectedIndex=(idx()+1)%d.stocks.length;show($('sel').value)};
 show(decodeURIComponent(location.hash.slice(1))||d.stocks[0].sym);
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

    if not picks:
        notify("EMA scan: no matches",
               f"{len(rows)} stocks passed the EMA scan, none had volume > 1 lakh "
               f"and change > {MIN_PCT_CHANGE}%.")
        save_history(history, day, [])
        git_publish(["state"], "Update history")
        return

    badges = make_badges(history, picks, day)
    green = [r for r in picks if is_green(r)]
    others = [r for r in picks if not is_green(r)]
    green_shown = green[:MAX_ROWS]
    others_shown = others[:max(0, MAX_ROWS - len(green_shown))]
    hidden = len(picks) - len(green_shown) - len(others_shown)
    stamp = now.strftime("%d %b %Y, %H:%M IST")
    title = f"EMA scan: {len(picks)} stocks"

    # Chart website: build it, save history, publish (before notifying)
    save_history(history, day, [r["nsecode"] for r in picks])
    failed = 0
    try:
        failed = build_site(green_shown, others_shown, badges, stamp, now)
    except Exception as e:
        print("Site build failed:", e)
    git_publish(["docs", "state"], "Update charts and history")

    # 1) tap-to-open list
    notify(title, link_list(green_shown, others_shown, badges))

    # 2) picture card
    try:
        png = draw_card(green_shown, others_shown, badges, stamp, picks, hidden)
        notify_image(title, summary_line(picks), png)
    except Exception as e:
        notify("Picture card failed", f"Could not send the image: {e}", "low")

    if failed:
        notify("Some charts unavailable",
               f"No price data for {failed} stock(s) from Yahoo Finance.", "low")


if __name__ == "__main__":
    main()
