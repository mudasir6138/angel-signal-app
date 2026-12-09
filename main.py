import os
import time
import datetime
import requests
import pyotp
import pandas as pd
from SmartApi import SmartConnect
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

app = FastAPI()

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
    ("MARUTI-EQ", "NSE"), ("BAJFINANCE-EQ", "NSE"), ("NTPC-EQ", "NSE"),
    ("KOTAKBANK-EQ", "NSE"), ("HINDUNILVR-EQ", "NSE"), ("WIPRO-EQ", "NSE"),
    ("HCLTECH-EQ", "NSE"), ("ULTRACEMCO-EQ", "NSE"), ("TITAN-EQ", "NSE"),
    ("ASIANPAINT-EQ", "NSE"), ("M&M-EQ", "NSE"), ("POWERGRID-EQ", "NSE"),
    ("TATASTEEL-EQ", "NSE"), ("JSWSTEEL-EQ", "NSE"), ("ADANIENT-EQ", "NSE"),
    ("BAJAJFINSV-EQ", "NSE"), ("ONGC-EQ", "NSE"), ("COALINDIA-EQ", "NSE")
]

smart_api = None
scrip_df = None
latest_signals = []
last_scan_summary = "Not scanned yet"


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
        scrip_df = pd.DataFrame(requests.get(url, timeout=25).json())


def analyze_nifty_option():
    """Scans Nifty 50 (15-min intraday) and selects nearest-expiry ATM CE or PE."""
    nifty_row = scrip_df[(scrip_df["symbol"] == "Nifty 50") & (scrip_df["exch_seg"] == "NSE")]
    if nifty_row.empty:
        return None
    nifty_token = str(nifty_row.iloc[0]["token"])

    to_date = datetime.datetime.now()
    from_date = to_date - datetime.timedelta(days=10)
    resp = smart_api.getCandleData({
        "exchange": "NSE",
        "symboltoken": nifty_token,
        "interval": "FIFTEEN_MINUTE",
        "fromdate": from_date.strftime("%Y-%m-%d 09:15"),
        "todate": to_date.strftime("%Y-%m-%d 15:30")
    })
    if not resp.get("status") or not resp.get("data"):
        return None

    df = pd.DataFrame(resp["data"], columns=["timestamp", "open", "high", "low", "close", "volume"])
    if len(df) < 30:
        return None

    df["EMA9"] = df["close"].ewm(span=9, adjust=False).mean()
    df["EMA21"] = df["close"].ewm(span=21, adjust=False).mean()

    delta = df["close"].diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    df["RSI"] = 100 - (100 / (1 + (gain / loss.replace(0, float("nan")))))

    latest = df.iloc[-1]
    spot = float(latest["close"])
    ema9, ema21 = float(latest["EMA9"]), float(latest["EMA21"])
    rsi = round(float(latest["RSI"]), 2)

    opt_type = None
    if spot > ema9 > ema21 and 52 <= rsi <= 72:
        opt_type = "CE"
    elif spot < ema9 < ema21 and 28 <= rsi <= 48:
        opt_type = "PE"

    if not opt_type:
        return None

    # Round spot to nearest 50 strike for ATM option
    atm_strike = int(round(spot / 50.0) * 50)
    strike_val = atm_strike * 100  # Angel One Scrip Master stores strike * 100

    opts = scrip_df[
        (scrip_df["name"] == "NIFTY") &
        (scrip_df["exch_seg"] == "NFO") &
        (scrip_df["instrumenttype"] == "OPTIDX") &
        (scrip_df["symbol"].str.endswith(opt_type)) &
        (pd.to_numeric(scrip_df["strike"], errors="coerce") == strike_val)
    ].copy()

    if opts.empty:
        return None

    # Pick nearest upcoming expiry
    opts["exp_dt"] = pd.to_datetime(opts["expiry"], format="%d%b%Y", errors="coerce")
    today_date = pd.Timestamp.now().normalize()
    opts = opts[opts["exp_dt"] >= today_date].sort_values("exp_dt")
    if opts.empty:
        return None

    chosen = opts.iloc[0]
    opt_symbol = chosen["symbol"]
    opt_token = str(chosen["token"])
    lot_size = int(chosen["lotsize"])

    # Fetch live premium (LTP) of the option contract
    ltp_resp = smart_api.ltpData("NFO", opt_symbol, opt_token)
    if not ltp_resp.get("status") or not ltp_resp.get("data"):
        return None

    premium = round(float(ltp_resp["data"]["ltp"]), 2)
    if premium <= 0:
        return None

    sl = round(premium * 0.75, 2)       # 25% stop-loss on option premium
    target = round(premium * 1.50, 2)   # 50% target (1:2 Risk-Reward)

    return {
        "symbol": opt_symbol,
        "token": opt_token,
        "exchange": "NFO",
        "product": "INTRADAY",
        "side": "BUY",
        "entry": premium,
        "sl": sl,
        "target": target,
        "qty": lot_size,
        "rsi": rsi,
        "vol_ratio": f"Spot {round(spot, 1)}"
    }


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

    df["EMA20"] = df["close"].ewm(span=20, adjust=False).mean()
    df["EMA50"] = df["close"].ewm(span=50, adjust=False).mean()

    delta = df["close"].diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    rs = gain / loss.replace(0, float("nan"))
    df["RSI"] = 100 - (100 / (1 + rs))

    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - df["close"].shift()).abs(),
        (df["low"] - df["close"].shift()).abs()
    ], axis=1).max(axis=1)
    df["ATR"] = tr.ewm(alpha=1/14, adjust=False).mean()
    df["VOL_AVG"] = df["volume"].rolling(20).mean()

    latest = df.iloc[-1]
    close = round(float(latest["close"]), 2)
    ema20, ema50 = float(latest["EMA20"]), float(latest["EMA50"])
    rsi = round(float(latest["RSI"]), 2)
    atr = float(latest["ATR"])
    vol_ratio = round(float(latest["volume"] / latest["VOL_AVG"]), 2)

    side = None
    if close > ema20 > ema50 and 50 <= rsi <= 70 and vol_ratio >= 1.1:
        side = "BUY"
        sl = round(close - 1.5 * atr, 2)
        target = round(close + 3.0 * atr, 2)
    elif close < ema20 < ema50 and 30 <= rsi <= 50 and vol_ratio >= 1.1:
        side = "SELL"
        sl = round(close + 1.5 * atr, 2)
        target = round(close - 3.0 * atr, 2)

    if not side:
        return None

    qty = max(1, int(CAPITAL_PER_TRADE // close))
    return {
        "symbol": symbol,
        "token": token,
        "exchange": exchange,
        "product": "DELIVERY" if side == "BUY" else "INTRADAY",
        "side": side,
        "entry": close,
        "sl": sl,
        "target": target,
        "qty": qty,
        "rsi": rsi,
        "vol_ratio": f"{vol_ratio}x avg"
    }


@app.post("/scan")
def run_scan():
    global latest_signals, last_scan_summary
    try:
        ensure_connected()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    results = []

    # 1. Check Nifty 50 Intraday Option Setup first
    nifty_sig = analyze_nifty_option()
    if nifty_sig:
        results.append(nifty_sig)
    time.sleep(0.4)

    # 2. Check Equity Watchlist
    checked = 0
    for sym, exch in WATCHLIST:
        checked += 1
        sig = analyze_stock(sym, exch)
        if sig:
            results.append(sig)
        time.sleep(0.4)

    latest_signals = results
    ist_now = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
    last_scan_summary = f"{ist_now.strftime('%d %b %Y, %I:%M %p')} IST • Checked Nifty + {checked} stocks, found {len(results)} signals"
    return {"status": "ok", "checked": checked, "count": len(results)}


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
        "producttype": sig["product"],
        "duration": "DAY",
        "price": str(sig["entry"]),
        "quantity": str(sig["qty"])
    })
    return {"status": "Sent to Angel One", "order_id": order_id}


@app.get("/", response_class=HTMLResponse)
def home():
    cards = ""
    for s in latest_signals:
        is_opt = s["exchange"] == "NFO"
        color = "#7c3aed" if is_opt else ("#16a34a" if s["side"] == "BUY" else "#dc2626")
        badge = "NIFTY OPTION" if is_opt else s["side"]
        qty_label = f"{s['qty']} (1 Lot)" if is_opt else f"{s['qty']}"
        cards += f"""
        <div style="background:#fff; border-left:6px solid {color}; border-radius:10px; padding:14px; margin-bottom:12px; box-shadow:0 2px 6px rgba(0,0,0,0.08);">
            <div style="display:flex; justify-content:space-between; font-size:17px; font-weight:bold;">
                <span>{s['symbol'].replace('-EQ','')} <small style="color:#666;">({s['exchange']})</small></span>
                <span style="color:{color};">{badge}</span>
            </div>
            <div style="margin:10px 0; font-size:15px; line-height:1.6;">
                <b>Entry:</b> ₹{s['entry']} &nbsp;|&nbsp; <b>Qty:</b> {qty_label}<br>
                <b>Stop-Loss:</b> ₹{s['sl']} &nbsp;|&nbsp; <b>Target:</b> ₹{s['target']}<br>
                <span style="color:#555; font-size:13px;">RSI: {s['rsi']} • {s['vol_ratio']}</span>
            </div>
            <button onclick="sendOrder('{s['symbol']}')" style="width:100%; padding:11px; background:{color}; color:#fff; border:none; border-radius:8px; font-size:15px; font-weight:bold;">
                Place {s['side']} Order in Angel One
            </button>
        </div>
        """

    if not cards:
        cards = '<div style="text-align:center; padding:24px; background:#fff; border-radius:10px; color:#475569;">No Nifty option or stock setups matched right now.</div>'

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Angel One Daily Signals</title>
    </head>
    <body style="font-family:-apple-system, sans-serif; max-width:480px; margin:auto; padding:16px; background:#f1f5f9;">
        <h2 style="margin-bottom:4px;">📈 Nifty Options & Stock Signals</h2>
        <div style="color:#475569; font-size:13px; margin-bottom:14px;">{last_scan_summary}</div>
        <button id="scanBtn" onclick="scanMarket()" style="width:100%; padding:14px; background:#2563eb; color:#fff; border:none; border-radius:8px; font-size:16px; font-weight:bold; margin-bottom:16px;">
            🔍 Scan Nifty & Stocks
        </button>
        {cards}
        <script>
            async function scanMarket() {{
                const btn = document.getElementById('scanBtn');
                btn.innerText = 'Scanning Nifty + 30 stocks... (~15 sec)';
                btn.disabled = true;
                const res = await fetch('/scan', {{ method: 'POST' }});
                if (!res.ok) {{
                    const err = await res.json();
                    alert('Error: ' + err.detail);
                    btn.innerText = '🔍 Scan Nifty & Stocks';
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
