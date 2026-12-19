import hashlib
import hmac
import json
import os
import time
from fastapi import FastAPI, HTTPException, Request
import httpx

app = FastAPI(title="orb5m_demo Bybit Bridge")

DEMO_BASE = "https://api-demo.bybit.com"
API_KEY = os.environ["ORB5M_DEMO_API_KEY"]
API_SECRET = os.environ["ORB5M_DEMO_API_SECRET"]
WEBHOOK_SECRET = os.environ["ORB5M_DEMO_WEBHOOK_SECRET"]
DEFAULT_QTY = os.environ.get("ORB5M_DEMO_QTY", "0.01")

SEEN_SIGNALS: set[str] = set()

def sign_v5(timestamp_ms: str, recv_window: str, payload: str) -> str:
    raw = f"{timestamp_ms}{API_KEY}{recv_window}{payload}"
    return hmac.new(API_SECRET.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()

def auth_headers(payload: str) -> dict[str, str]:
    ts = str(int(time.time() * 1000))
    recv_window = "5000"
    return {
        "X-BAPI-API-KEY": API_KEY,
        "X-BAPI-TIMESTAMP": ts,
        "X-BAPI-RECV-WINDOW": recv_window,
        "X-BAPI-SIGN": sign_v5(ts, recv_window, payload),
        "Content-Type": "application/json",
    }

@app.post("/webhook/orb5m_demo")
async def webhook_orb5m_demo(req: Request):
    data = await req.json()
    if data.get("secret") != WEBHOOK_SECRET:
        raise HTTPException(status_code=401, detail="Invalid webhook secret")
    if data.get("event") != "trigger":
        return {"status": "ignored", "event": data.get("event")}

    signal_id = data.get("signal_id")
    if signal_id in SEEN_SIGNALS:
        return {"status": "duplicate_ignored", "signal_id": signal_id}
    SEEN_SIGNALS.add(signal_id)

    symbol = str(data["symbol"]).replace(".P", "")
    order_payload = {
        "category": "linear",
        "symbol": symbol,
        "side": data["side"],
        "orderType": data.get("order_type", "Limit"),
        "qty": str(data.get("qty", DEFAULT_QTY)),
        "price": str(data["price"]),
        "takeProfit": str(data["tp"]),
        "stopLoss": str(data["sl"]),
        "timeInForce": "GTC",
    }
    body = json.dumps(order_payload, separators=(",", ":"))

    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            f"{DEMO_BASE}/v5/order/create",
            content=body,
            headers=auth_headers(body),
        )
    return resp.json()

@app.post("/cancel-all")
async def cancel_all(symbol: str = "BTCUSDT"):
    body = json.dumps({"category": "linear", "symbol": symbol}, separators=(",", ":"))
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            f"{DEMO_BASE}/v5/order/cancel-all",
            content=body,
            headers=auth_headers(body),
        )
    return resp.json()

@app.get("/pnl")
async def realized_pnl(symbol: str = "BTCUSDT", limit: int = 50):
    query = f"category=linear&symbol={symbol}&limit={limit}"
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            f"{DEMO_BASE}/v5/position/closed-pnl?{query}",
            headers=auth_headers(query),
        )
    payload = resp.json()
    records = payload.get("result", {}).get("list", [])
    total_pnl = sum(float(row.get("closedPnl", 0.0)) for row in records)
    return {
        "source": "orb5m_demo",
        "symbol": symbol,
        "closed_trades": len(records),
        "total_realized_pnl": round(total_pnl, 4),
        "records": records,
    }
