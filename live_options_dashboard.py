
import os
import re
import time
import threading
import requests
from datetime import datetime, date
from flask import Flask, jsonify, request, Response

# =====================================================
# CONFIGURATION
# =====================================================

BASE = "https://api.india.delta.exchange"
APP_URL = "http://localhost:8000"
BOT_TOKEN = "9258905091:AAEzqrNGl7kExchEPCmWnB3t7qX3tgFdhkc"
CHAT_ID = "1736302587"

ASSETS = ["BTC", "ETH"]
TIMEFRAME = "5m"
POLL_SECONDS = 5
HISTORY_HOURS = 24
RR = 2.0
ATR_MULTIPLIER = 1.5

HEADERS = {
    "Accept": "application/json",
    "User-Agent": "Python-Live-Options-Dashboard/1.0"
}

http = requests.Session()
http.headers.update(HEADERS)

app = Flask(__name__)
lock = threading.RLock()

# Four actual option charts
STATE = {
    f"{asset}_{side}": {
        "asset": asset,
        "side": side,
        "symbol": None,
        "candles": [],
        "price": None,
        "signal": "WAIT",
        "entry": None,
        "sl": None,
        "tp": None,
        "rsi": None,
        "ema9": None,
        "ema21": None,
        "updated": None,
        "error": "Connecting..."
    }
    for asset in ASSETS
    for side in ("CALL", "PUT")
}

SPOT = {}
LAST_BUCKET = {}
SELECTED = {}


# =====================================================
# DELTA API
# =====================================================

def api_get(path, params=None):
    r = http.get(
        BASE + path,
        params=params,
        timeout=15
    )
    r.raise_for_status()

    data = r.json()

    if data.get("success") is False:
        raise RuntimeError(str(data))

    return data.get("result")


def get_ticker(symbol):
    result = api_get(f"/v2/tickers/{symbol}")

    if isinstance(result, list):
        return result[0] if result else {}

    return result or {}


def get_option_chain(asset):
    return api_get(
        "/v2/tickers",
        {
            "contract_types": "call_options,put_options",
            "underlying_asset_symbols": asset
        }
    ) or []


def get_history(symbol):
    end = int(time.time())
    start = end - HISTORY_HOURS * 3600

    result = api_get(
        "/v2/history/candles",
        {
            "resolution": TIMEFRAME,
            "symbol": symbol,
            "start": start,
            "end": end
        }
    ) or []

    candles = []

    for c in result:
        candles.append({
            "time": int(c["time"]),
            "open": float(c["open"]),
            "high": float(c["high"]),
            "low": float(c["low"]),
            "close": float(c["close"]),
            "volume": float(c.get("volume", 0))
        })

    candles.sort(key=lambda x: x["time"])
    return candles[-300:]


# =====================================================
# OPTION CONTRACT SELECTION
# =====================================================

def parse_option(symbol):

    match = re.match(
        r"^([CP])-([A-Z]+)-([\d.]+)-(\d{6})$",
        symbol or ""
    )

    if not match:
        return None

    side, asset, strike, expiry = match.groups()

    try:
        expiry_date = datetime.strptime(
            expiry, "%d%m%y"
        ).date()
    except ValueError:
        return None

    return {
        "side": "CALL" if side == "C" else "PUT",
        "asset": asset,
        "strike": float(strike),
        "expiry": expiry_date
    }


def choose_contracts(asset):

    spot_ticker = get_ticker(asset + "USD")

    spot = float(
        spot_ticker.get("spot_price")
        or spot_ticker.get("close")
        or spot_ticker.get("mark_price")
        or 0
    )

    if spot <= 0:
        raise ValueError(f"{asset} spot price unavailable")

    chain = get_option_chain(asset)

    contracts = []

    for item in chain:

        symbol = item.get("symbol", "")
        parsed = parse_option(symbol)

        if not parsed:
            continue

        if parsed["expiry"] < date.today():
            continue

        if parsed["asset"] != asset:
            continue

        contracts.append({
            **parsed,
            "symbol": symbol
        })

    if not contracts:
        raise ValueError(
            f"No live {asset} option contracts returned by Delta"
        )

    nearest_expiry = min(
        x["expiry"] for x in contracts
    )

    contracts = [
        x for x in contracts
        if x["expiry"] == nearest_expiry
    ]

    selected = {}

    for side in ("CALL", "PUT"):

        choices = [
            x for x in contracts
            if x["side"] == side
        ]

        if not choices:
            raise ValueError(
                f"No {side} contracts for {asset}"
            )

        selected[side] = min(
            choices,
            key=lambda x: abs(x["strike"] - spot)
        )

    return selected, spot


# =====================================================
# CANDLE AGGREGATION
# =====================================================

def update_live_candle(candles, price):

    bucket = int(time.time() // 300) * 300

    if not candles or candles[-1]["time"] < bucket:

        candles.append({
            "time": bucket,
            "open": price,
            "high": price,
            "low": price,
            "close": price,
            "volume": 0
        })

    elif candles[-1]["time"] == bucket:

        c = candles[-1]

        c["high"] = max(c["high"], price)
        c["low"] = min(c["low"], price)
        c["close"] = price

    return candles[-300:]


# =====================================================
# TECHNICAL INDICATORS
# =====================================================

def calculate_ema(values, period):

    if len(values) < period:
        return None

    result = sum(values[:period]) / period
    multiplier = 2 / (period + 1)

    for value in values[period:]:
        result = (
            value * multiplier
            + result * (1 - multiplier)
        )

    return result


def calculate_rsi(values, period=14):

    if len(values) <= period:
        return 50.0

    changes = [
        values[i] - values[i - 1]
        for i in range(1, len(values))
    ]

    gains = [max(x, 0) for x in changes]
    losses = [max(-x, 0) for x in changes]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):

        avg_gain = (
            avg_gain * (period - 1) + gains[i]
        ) / period

        avg_loss = (
            avg_loss * (period - 1) + losses[i]
        ) / period

    if avg_loss == 0:
        return 100.0 if avg_gain else 50.0

    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def calculate_atr(candles, period=14):

    if len(candles) <= period:
        return 0

    trs = []

    for i in range(1, len(candles)):

        c = candles[i]
        p = candles[i - 1]

        trs.append(max(
            c["high"] - c["low"],
            abs(c["high"] - p["close"]),
            abs(c["low"] - p["close"])
        ))

    return sum(trs[-period:]) / period


def analyze(key):

    data = STATE[key]
    asset = data["asset"]
    side = data["side"]

    spot_candles = SPOT.get(asset, [])
    option_candles = data["candles"]

    spot_closes = [
        c["close"] for c in spot_candles
    ]

    option_closes = [
        c["close"] for c in option_candles
    ]

    if len(spot_closes) < 25 or len(option_closes) < 20:
        data["signal"] = "WAIT"
        return

    ema9 = calculate_ema(spot_closes, 9)
    ema21 = calculate_ema(spot_closes, 21)
    rsi = calculate_rsi(spot_closes)
    atr = calculate_atr(option_candles)

    if ema9 is None or ema21 is None or atr <= 0:
        return

    if ema9 > ema21 and rsi >= 50:
        signal = "CALL BUY"
    elif ema9 < ema21 and rsi < 50:
        signal = "PUT BUY"
    else:
        signal = "WAIT"

    # Levels are based on actual option premium.
    price = data["price"]

    data["ema9"] = round(ema9, 4)
    data["ema21"] = round(ema21, 4)
    data["rsi"] = round(rsi, 2)

    data["signal"] = (
        signal if
        (side == "CALL" and signal == "CALL BUY")
        or (side == "PUT" and signal == "PUT BUY")
        else "WAIT"
    )

    if data["signal"] != "WAIT":

        risk = atr * ATR_MULTIPLIER

        data["entry"] = round(price, 6)
        data["sl"] = round(max(0.000001, price - risk), 6)
        data["tp"] = round(price + risk * RR, 6)

    else:
        data["entry"] = None
        data["sl"] = None
        data["tp"] = None


# =====================================================
# MARKET INITIALIZATION
# =====================================================

def initialize_asset(asset):

    selected, spot = choose_contracts(asset)

    SPOT[asset] = get_history(asset + "USD")

    SELECTED[asset] = selected

    for side in ("CALL", "PUT"):

        key = f"{asset}_{side}"
        contract = selected[side]
        symbol = contract["symbol"]

        candles = get_history(symbol)

        with lock:

            STATE[key]["symbol"] = symbol
            STATE[key]["candles"] = candles
            STATE[key]["error"] = None

            LAST_BUCKET[key] = (
                candles[-1]["time"] if candles else None
            )

        print(
            f"{key}: {symbol} | "
            f"Strike: {contract['strike']} | "
            f"Expiry: {contract['expiry']}"
        )


# =====================================================
# LIVE DATA LOOP
# =====================================================

def market_loop():

    while True:

        for asset in ASSETS:

            try:

                if asset not in SELECTED:
                    initialize_asset(asset)

                spot_ticker = get_ticker(asset + "USD")

                spot_price = float(
                    spot_ticker.get("spot_price")
                    or spot_ticker.get("close")
                    or spot_ticker.get("mark_price")
                    or 0
                )

                if spot_price <= 0:
                    raise ValueError("Invalid underlying price")

                SPOT[asset] = update_live_candle(
                    SPOT[asset], spot_price
                )

                for side in ("CALL", "PUT"):

                    key = f"{asset}_{side}"
                    symbol = STATE[key]["symbol"]

                    ticker = get_ticker(symbol)

                    price = float(
                        ticker.get("close")
                        or ticker.get("mark_price")
                        or 0
                    )

                    if price <= 0:
                        continue

                    with lock:

                        candles = update_live_candle(
                            STATE[key]["candles"], price
                        )

                        STATE[key]["candles"] = candles
                        STATE[key]["price"] = price
                        STATE[key]["updated"] = time.time()
                        STATE[key]["error"] = None

                        bucket = candles[-1]["time"]

                        # Only calculate new signal once per
                        # completed 5-minute candle.
                        if LAST_BUCKET.get(key) != bucket:

                            LAST_BUCKET[key] = bucket

                            # The first observation of a new
                            # bucket also refreshes analysis.
                            analyze(key)

                        print(
                            f"{key}: {price} | "
                            f"{STATE[key]['signal']}"
                        )

            except Exception as error:

                print(f"{asset} ERROR:", error)

                with lock:
                    for side in ("CALL", "PUT"):
                        STATE[f"{asset}_{side}"]["error"] = str(error)

        time.sleep(POLL_SECONDS)


# =====================================================
# TELEGRAM WEB APP BUTTON
# =====================================================

def send_telegram_button():

    if not all([BOT_TOKEN, CHAT_ID, APP_URL]):
        print("Telegram button skipped: configure credentials and APP_URL")
        return

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"

    payload = {
        "chat_id": CHAT_ID,
        "text": (
            "📊 <b>LIVE OPTIONS DASHBOARD</b>\n\n"
            "BTC and ETH CALL/PUT charts are ready.\n"
            "Tap below to open the live chart."
        ),
        "parse_mode": "HTML",
        "reply_markup": {
            "inline_keyboard": [[
                {
                    "text": "📈 OPEN LIVE CHART",
                    "web_app": {"url": APP_URL}
                }
            ]]
        }
    }

    try:
        r = requests.post(url, json=payload, timeout=15)
        print("Telegram:", r.json())

    except Exception as error:
        print("Telegram error:", error)


# =====================================================
# WEB DASHBOARD
# =====================================================

HTML = r"""
<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Live Options Chart</title>
<script src="https://unpkg.com/lightweight-charts@4.2.2/dist/lightweight-charts.standalone.production.js"></script>
<style>
body{margin:0;background:#101820;color:white;font-family:Arial}
header{padding:14px;background:#18232e;font-size:19px;font-weight:bold}
.controls{display:flex;gap:8px;padding:12px;flex-wrap:wrap}
button{background:#263746;color:white;border:0;padding:12px;border-radius:7px}
button.active{background:#087f5b}
#chart{height:420px;width:100%}
.info{padding:14px;display:grid;grid-template-columns:1fr 1fr;gap:12px}
.card{background:#18232e;padding:12px;border-radius:8px}
.value{font-size:18px;font-weight:bold;margin-top:8px}
.green{color:#00d084}.red{color:#ff5263}
.small{color:#9baab7;font-size:12px}
</style>
</head>
<body>

<header>📊 LIVE OPTIONS TRADING</header>

<div class="controls">
<button onclick="selectAsset('BTC')" id="BTC">BTC</button>
<button onclick="selectAsset('ETH')" id="ETH">ETH</button>
</div>

<div class="controls">
<button onclick="selectSide('CALL')" id="CALL">CALL</button>
<button onclick="selectSide('PUT')" id="PUT">PUT</button>
</div>

<div style="padding:10px" id="contract">Connecting...</div>
<div id="chart"></div>

<div class="info">
<div class="card"><div class="small">LIVE PREMIUM</div><div id="price" class="value">--</div></div>
<div class="card"><div class="small">SIGNAL</div><div id="signal" class="value">WAIT</div></div>
<div class="card"><div class="small">ENTRY</div><div id="entry" class="value">--</div></div>
<div class="card"><div class="small">STOP LOSS</div><div id="sl" class="value red">--</div></div>
<div class="card"><div class="small">TAKE PROFIT</div><div id="tp" class="value green">--</div></div>
<div class="card"><div class="small">RSI (14)</div><div id="rsi" class="value">--</div></div>
<div class="card"><div class="small">EMA 9</div><div id="ema9" class="value">--</div></div>
<div class="card"><div class="small">EMA 21</div><div id="ema21" class="value">--</div></div>
</div>

<div style="padding:12px" class="small" id="status">
Live data loading...
</div>

<script>
let asset="BTC",side="CALL";
let chart,candles,entryLine,slLine,tpLine;

function setupChart(){
 chart=LightweightCharts.createChart(
 document.getElementById("chart"),{
  layout:{background:{color:"#101820"},textColor:"#d1d4dc"},
  grid:{vertLines:{color:"#25313d"},horzLines:{color:"#25313d"}},
  timeScale:{timeVisible:true,secondsVisible:false},
  rightPriceScale:{borderColor:"#485563"},
  crosshair:{mode:0}
 });
 candles=chart.addCandlestickSeries({
  upColor:"#00c087",
  downColor:"#f6465d",
  borderUpColor:"#00c087",
  borderDownColor:"#f6465d",
  wickUpColor:"#00c087",
  wickDownColor:"#f6465d"
 });
 window.addEventListener("resize",()=>{
  chart.applyOptions({width:document.getElementById("chart").clientWidth});
 });
}

function selectAsset(a){asset=a;refresh();}
function selectSide(s){side=s;refresh();}

function line(old,price,color,title){
 if(old)candles.removePriceLine(old);
 if(price===null||price===undefined)return null;
 return candles.createPriceLine({
  price:price,color:color,lineWidth:2,
  lineStyle:2,axisLabelVisible:true,title:title
 });
}

async function refresh(){
 try{
  const key=asset+"_"+side;
  const r=await fetch("/api/data?key="+key);
  const d=await r.json();

  if(d.error){
   document.getElementById("status").textContent=d.error;
   return;
  }

  document.getElementById("BTC").className=asset==="BTC"?"active":"";
  document.getElementById("ETH").className=asset==="ETH"?"active":"";
  document.getElementById("CALL").className=side==="CALL"?"active":"";
  document.getElementById("PUT").className=side==="PUT"?"active":"";

  document.getElementById("contract").textContent=
    d.symbol || "Option contract loading";

  document.getElementById("price").textContent=d.price??"--";
  document.getElementById("signal").textContent=d.signal??"WAIT";
  document.getElementById("entry").textContent=d.entry??"--";
  document.getElementById("sl").textContent=d.sl??"--";
  document.getElementById("tp").textContent=d.tp??"--";
  document.getElementById("rsi").textContent=d.rsi??"--";
  document.getElementById("ema9").textContent=d.ema9??"--";
  document.getElementById("ema21").textContent=d.ema21??"--";

  if(d.candles && d.candles.length){
   candles.setData(d.candles);
   chart.timeScale().fitContent();
  }

  entryLine=line(entryLine,d.entry,"#f0b90b","ENTRY");
  slLine=line(slLine,d.sl,"#f6465d","STOP LOSS");
  tpLine=line(tpLine,d.tp,"#00c087","TARGET");

  document.getElementById("status").textContent=
   "Updated: "+new Date(d.updated*1000).toLocaleTimeString()
   +" | Refresh: 2 seconds | Candle: 5 minutes";

 }catch(e){
  document.getElementById("status").textContent="Connection error: "+e;
 }
}

setupChart();
refresh();
setInterval(refresh,2000);
</script>
</body>
</html>
"""


@app.route("/")
def home():
    return Response(HTML, mimetype="text/html")


@app.route("/api/data")
def api_data():

    key = request.args.get("key", "BTC_CALL")

    if key not in STATE:
        return jsonify({"error": "Invalid chart selection"}), 400

    with lock:
        data = dict(STATE[key])
        data["candles"] = list(data["candles"])

    if data["error"]:
        return jsonify({"error": data["error"]})

    return jsonify(data)


@app.route("/health")
def health():
    return jsonify({"status": "running"})


# =====================================================
# START
# =====================================================

if __name__ == "__main__":

    print("Starting Delta live options dashboard...")

    threading.Thread(
        target=market_loop,
        daemon=True
    ).start()

    if APP_URL:
        threading.Thread(
            target=send_telegram_button,
            daemon=True
        ).start()

    app.run(
        host="0.0.0.0",
        port=8000,
        debug=False,
        threaded=True
    )

