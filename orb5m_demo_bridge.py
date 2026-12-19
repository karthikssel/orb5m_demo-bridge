import hashlib
import hmac
import json
import os
import time
from urllib.parse import urlparse
from fastapi import FastAPI, HTTPException, Request
import httpx

app = FastAPI(title="orb5m_demo Bybit Bridge")

DEMO_BASE = "https://api-demo.bybit.com"
DEFAULT_WEBHOOK_SECRET = "a810db9b69ca0761a9eb77b043946e24"
SEEN_SIGNALS: set[str] = set()


def get_required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise HTTPException(status_code=500, detail=f"Missing environment variable: {name}")
    return value


def get_webhook_secret() -> str:
    env_secret = os.environ.get("ORB5M_DEMO_WEBHOOK_SECRET", "").strip()
    return env_secret or DEFAULT_WEBHOOK_SECRET


def get_proxy_url() -> str | None:
    proxy = os.environ.get("BYBIT_PROXY_URL", "").strip()
    return proxy or None


def describe_proxy(proxy_url: str | None) -> dict:
    if not proxy_url:
        return {"enabled": False}
    parsed = urlparse(proxy_url)
    return {
        "enabled": True,
        "scheme": parsed.scheme or None,
        "host": parsed.hostname or None,
        "port": parsed.port or None,
    }


def build_bybit_client() -> httpx.AsyncClient:
    proxy_url = get_proxy_url()
    if proxy_url:
        return httpx.AsyncClient(timeout=15, proxy=proxy_url)
    return httpx.AsyncClient(timeout=15)


def sign_v5(api_key: str, api_secret: str, timestamp_ms: str, recv_window: str, payload: str) -> str:
    raw = f"{timestamp_ms}{api_key}{recv_window}{payload}"
    return hmac.new(api_secret.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()


def auth_headers(payload: str) -> dict[str, str]:
    api_key = get_required_env("ORB5M_DEMO_API_KEY")
    api_secret = get_required_env("ORB5M_DEMO_API_SECRET")
    ts = str(int(time.time() * 1000))
    recv_window = "5000"
    return {
        "X-BAPI-API-KEY": api_key,
        "X-BAPI-TIMESTAMP": ts,
        "X-BAPI-RECV-WINDOW": recv_window,
        "X-BAPI-SIGN": sign_v5(api_key, api_secret, ts, recv_window, payload),
        "Content-Type": "application/json",
    }


async def safe_json(resp: httpx.Response) -> dict:
    try:
        return resp.json()
    except Exception:
        return {"status_code": resp.status_code, "raw_text": resp.text[:500]}


@app.get("/")
def health():
    return {
        "status": "ok",
        "service": "orb5m_demo",
        "proxy": describe_proxy(get_proxy_url()),
        "env_present": {
            "ORB5M_DEMO_API_KEY": bool(os.environ.get("ORB5M_DEMO_API_KEY", "").strip()),
            "ORB5M_DEMO_API_SECRET": bool(os.environ.get("ORB5M_DEMO_API_SECRET", "").strip()),
            "ORB5M_DEMO_WEBHOOK_SECRET": bool(os.environ.get("ORB5M_DEMO_WEBHOOK_SECRET", "").strip()),
            "BYBIT_PROXY_URL": bool(get_proxy_url()),
        },
    }


@app.post("/webhook/orb5m_demo")
async def webhook_orb5m_demo(req: Request):
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    incoming_secret = str(data.get("secret", "")).strip()
    expected_secret = get_webhook_secret()
    if not hmac.compare_digest(incoming_secret, expected_secret):
        raise HTTPException(status_code=401, detail="Invalid webhook secret")

    if data.get("event") != "trigger":
        return {"status": "ignored", "event": data.get("event")}

    signal_id = data.get("signal_id")
    if signal_id and signal_id in SEEN_SIGNALS:
        return {"status": "duplicate_ignored", "signal_id": signal_id}
    if signal_id:
        SEEN_SIGNALS.add(signal_id)

    symbol = str(data["symbol"]).replace(".P", "")
    default_qty = os.environ.get("ORB5M_DEMO_QTY", "0.01").strip() or "0.01"
    order_payload = {
        "category": "linear",
        "symbol": symbol,
        "side": data["side"],
        "orderType": data.get("order_type", "Limit"),
        "qty": str(data.get("qty", default_qty)),
        "price": str(data["price"]),
        "takeProfit": str(data["tp"]),
        "stopLoss": str(data["sl"]),
        "timeInForce": "GTC",
    }
    body = json.dumps(order_payload, separators=(",", ":"))

    try:
        async with build_bybit_client() as client:
            resp = await client.post(
                f"{DEMO_BASE}/v5/order/create",
                content=body,
                headers=auth_headers(body),
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Bybit proxy/network error: {type(exc).__name__}")

    return await safe_json(resp)


@app.post("/cancel-all")
async def cancel_all(symbol: str = "BTCUSDT"):
    clean_symbol = symbol.replace(".P", "")
    body = json.dumps({"category": "linear", "symbol": clean_symbol}, separators=(",", ":"))

    try:
        async with build_bybit_client() as client:
            resp = await client.post(
                f"{DEMO_BASE}/v5/order/cancel-all",
                content=body,
                headers=auth_headers(body),
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Bybit proxy/network error: {type(exc).__name__}")

    return await safe_json(resp)


@app.get("/pnl")
async def realized_pnl(symbol: str = "BTCUSDT", limit: int = 50):
    clean_symbol = symbol.replace(".P", "")
    query = f"category=linear&symbol={clean_symbol}&limit={limit}"

    try:
        async with build_bybit_client() as client:
            resp = await client.get(
                f"{DEMO_BASE}/v5/position/closed-pnl?{query}",
                headers=auth_headers(query),
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Bybit proxy/network error: {type(exc).__name__}")

    payload = await safe_json(resp)
    if payload.get("retCode") not in (0, None):
        return {"bybit_error": payload}
    if "result" not in payload:
        return payload

    records = payload.get("result", {}).get("list", [])
    total_pnl = sum(float(row.get("closedPnl", 0.0)) for row in records)
    return {
        "source": "orb5m_demo",
        "symbol": clean_symbol,
        "closed_trades": len(records),
        "total_realized_pnl": round(total_pnl, 4),
        "records": records,
    }
