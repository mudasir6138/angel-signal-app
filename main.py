import os
import time
import datetime
import requests
import pyotp
import pandas as pd
import pandas_ta as ta
from SmartApi import SmartConnect
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

app = FastAPI()

# Credentials are safely loaded from Render Environment Variables
API_KEY = os.getenv("ANGEL_API_KEY", "")
CLIENT_CODE = os.getenv("ANGEL_CLIENT_CODE", "")
PIN = os.getenv("ANGEL_PIN", "")
TOTP_SECRET = os.getenv("ANGEL_TOTP_SECRET", "")
CAPITAL_PER_TRADE = float(os.getenv("CAPITAL_PER_TRADE", "25000"))

WATCHLIST = [
    ("RELIANCE-EQ", "NSE"), ("TCS-EQ", "NSE"), ("HDFCBANK-EQ", "NSE"),
    ("INFY-EQ", "NSE"), ("ICICIBANK-EQ", "NSE"), ("SBIN-EQ", "NSE"),
    ("BHARTIARTL-EQ", "NSE"), ("ITC-EQ", "NSE"), ("LT-EQ", "NSE"),
    ("AXISBANK-EQ", "NSE"), ("TATAMOTORS-EQ", "NSE"), ("SUNPHARMA-EQ", "NSE"),
    ("MARUTI-EQ", "NSE"), ("BAJFINANCE-EQ", "NSE"), ("NTPC-EQ", "NSE")
]

smart_api = None
scrip_df = None
latest_signals = []
last_scan_time = "Not scanned yet"


def ensure_connected():
    global smart_api, scrip_df
    if smart_api is None:
        smart_api = SmartConnect(api_key=API_KEY)
        totp = pyotp.TOTP(TOTP_SECRET).now()
        session = smart_api.generateSession(CLIENT_CODE, PIN, totp)
        if not session.get("status"):
            smart_api = None
            raise RuntimeError(f"Login failed: {session.get('message')}")
    if scrip_df is None:
        url = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
        scrip_df = pd.DataFrame(requests.get(url, timeout=20).json())


def analyze_stock(symbol: str, exchange: str):
    row = scrip_df[(scrip_df["symbol"] == symbol) & (scrip_df["exch_seg"] == exchange)]
    if row.empty:
        return None
    token = str(row.iloc[0]["token"])

    to_date = datetime.datetime.now()
    from_date = to_date - datetime.timedelta(days=150)
    resp = smart_api.getCandleData({
        "exchange": exchange,
        "symboltoken": token,
        "interval": "ONE_DAY",
        "fromdate": from_date.strftime("%Y-%m-%d 09:15"),
        "todate": to_date.strftime("%Y-%m-%d 15:30")
    })
    if not resp.get("status") or not resp.get("data"):
        return None

    df = pd.DataFrame(resp["data"], columns=["timestamp", "open", "high", "low", "close", "volume"])
    if len(df) < 55:
        return None

    df["EMA20"] = ta.ema(df["close"], length=20)
    df["EMA50"] = ta.ema(df["close"], length=50)
    df["RSI"] = ta.rsi(df["close"], length=14)
    df["ATR"] = ta.atr(df["high"], df["low"], df["close"], length=14)
    df["VOL_AVG"] = df["volume"].rolling(20).mean()

    latest = df.iloc[-1]
    close = round(float(latest["close"]), 2)
    ema20, ema50 = float(latest["EMA20"]), float(latest["EMA50"])
    rsi = round(float(latest["RSI"]), 2)
    atr = float(latest["ATR"])
    vol_ratio = round(float(latest["volume"] / latest["VOL_AVG"]), 2)

    side = None
    if close > ema20 > ema50 and 52 <= rsi <= 68 and vol_ratio >= 1.3:
        side = "BUY"
        sl = round(close - 1.5 * atr, 2)
        target = round(close + 3.0 * atr, 2)
    elif close < ema20 < ema50 and 32 <= rsi <= 48 and vol_ratio >= 1.3:
        side = "SELL"
        sl = round(close + 1.5 * atr, 2)
        target = round(close - 3.0 * atr, 2)

    if not side:
        return None

    qty = max(1, int(CAPITAL_PER_TRADE // close))
    return {
        "symbol": symbol, "token": token, "exchange": exchange,
        "side": side, "entry": close, "sl": sl, "target": target,
        "qty": qty, "rsi": rsi, "vol_ratio": vol_ratio
    }


@app.post("/scan")
def run_scan():
    global latest_signals, last_scan_time
    try:
        ensure_connected()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    results = []
    for sym, exch in WATCHLIST:
        sig = analyze_stock(sym, exch)
        if sig:
            results.append(sig)
        time.sleep(0.4)

    latest_signals = results
    last_scan_time = datetime.datetime.now().strftime("%d %b %Y, %I:%M %p")
    return {"status": "ok", "count": len(results)}


@app.post("/execute/{symbol}")
def place_angel_order(symbol: str):
    ensure_connected()
    sig = next((s for s in latest_signals if s["symbol"] == symbol), None)
    if not sig:
        raise HTTPException(status_code=404, detail="Signal expired. Please scan again.")

    order_id = smart_api.placeOrder({
        "variety": "NORMAL",
        "tradingsymbol": sig["symbol"],
        "symboltoken": sig["token"],
        "transactiontype": sig["side"],
        "exchange": sig["exchange"],
        "ordertype": "LIMIT",
        "producttype": "DELIVERY" if sig["side"] == "BUY" else "INTRADAY",
        "duration": "DAY",
        "price": str(sig["entry"]),
        "quantity": str(sig["qty"])
    })
    return {"status": "Sent to Angel One", "order_id": order_id}


@app.get("/", response_class=HTMLResponse)
def home():
    cards = ""
    for s in latest_signals:
        color = "#16a34a" if s["side"] == "BUY" else "#dc2626"
        cards += f"""
        <div style="background:#fff; border-left:6px solid {color}; border-radius:10px; padding:14px; margin-bottom:12px; box-shadow:0 2px 6px rgba(0,0,0,0.08);">
            <div style="display:flex; justify-content:space-between; font-size:18px; font-weight:bold;">
                <span>{s['symbol'].replace('-EQ','')} <small style="color:#666;">({s['exchange']})</small></span>
                <span style="color:{color};">{s['side']}</span>
            </div>
            <div style="margin:10px 0; font-size:15px; line-height:1.6;">
                <b>Entry:</b> ₹{s['entry']} &nbsp;|&nbsp; <b>Qty:</b> {s['qty']}<br>
                <b>Stop-Loss:</b> ₹{s['sl']} &nbsp;|&nbsp; <b>Target:</b> ₹{s['target']}<br>
                <span style="color:#555; font-size:13px;">RSI: {s['rsi']} • Volume: {s['vol_ratio']}x avg</span>
            </div>
            <button onclick="sendOrder('{s['symbol']}')" style="width:100%; padding:11px; background:{color}; color:#fff; border:none; border-radius:8px; font-size:15px; font-weight:bold;">
                Place {s['side']} Order in Angel One
            </button>
        </div>
        """

    if not cards:
        cards = '<div style="text-align:center; padding:30px; color:#666;">Tap <b>Scan NSE/BSE Market</b> below to fetch today\'s setups.</div>'

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Angel One Daily Signals</title>
    </head>
    <body style="font-family:-apple-system, sans-serif; max-width:480px; margin:auto; padding:16px; background:#f1f5f9;">
        <h2 style="margin-bottom:4px;">📈 NSE/BSE Daily Signals</h2>
        <div style="color:#64748b; font-size:13px; margin-bottom:14px;">Last Scan: {last_scan_time}</div>
        <button id="scanBtn" onclick="scanMarket()" style="width:100%; padding:14px; background:#2563eb; color:#fff; border:none; border-radius:8px; font-size:16px; font-weight:bold; margin-bottom:16px;">
            🔍 Scan NSE/BSE Market
        </button>
        {cards}
        <script>
            async function scanMarket() {{
                const btn = document.getElementById('scanBtn');
                btn.innerText = 'Scanning via Angel One... (~10 sec)';
                btn.disabled = true;
                const res = await fetch('/scan', {{ method: 'POST' }});
                if (!res.ok) {{
                    const err = await res.json();
                    alert('Error: ' + err.detail);
                    btn.innerText = '🔍 Scan NSE/BSE Market';
                    btn.disabled = false;
                    return;
                }}
                location.reload();
            }}
            async function sendOrder(sym) {{
                if (!confirm('Send live order for ' + sym + ' to your Angel One app?')) return;
                const res = await fetch('/execute/' + sym, {{ method: 'POST' }});
                const data = await res.json();
                alert(JSON.stringify(data));
            }}
        </script>
    </body>
    </html>
    """
