import hashlib
import hmac
import os
import sqlite3
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

router = APIRouter(prefix="/tuu", tags=["TUU Pago Online"])

DB_PATH = os.getenv("TUU_DB_PATH", "tuu_sync.db")


def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tuu_pagos (
            x_reference TEXT PRIMARY KEY,
            x_account_id TEXT,
            x_amount REAL,
            x_currency TEXT,
            x_result TEXT,
            x_timestamp TEXT,
            x_message TEXT,
            tiendanube_order_id TEXT,
            tiendanube_sync_status TEXT DEFAULT 'pending',
            erp_synced INTEGER DEFAULT 0,
            raw_payload TEXT,
            source_ip TEXT,
            created_at TEXT,
            updated_at TEXT
        )
        """
    )
    conn.commit()
    return conn


def generar_firma_tuu(datos: Dict[str, Any], llave_secreta: str) -> str:
    """
    Algoritmo oficial TUU:
    1. Filtrar solo campos que comiencen con 'x_' (excluyendo 'x_signature').
    2. Ordenar claves alfabéticamente (case-sensitive, ASCII order).
    3. Concatenar clave + valor sin separadores.
    4. HMAC-SHA256 en hexadecimal minúsculas (UTF-8).
    """
    filtrados = {
        k: "" if v is None else str(v)
        for k, v in datos.items()
        if k.startswith("x_") and k != "x_signature"
    }
    cadena = "".join(f"{k}{filtrados[k]}" for k in sorted(filtrados.keys()))
    return hmac.new(
        llave_secreta.encode("utf-8"),
        cadena.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


class CrearPagoRequest(BaseModel):
    order_id: str = Field(..., description="ID único de la orden (se envía como x_reference)")
    amount: int = Field(..., gt=0, description="Monto total en CLP sin decimales")
    customer_email: str = Field(..., min_length=5, max_length=160)
    customer_first_name: str = Field(..., min_length=1, max_length=80)
    customer_last_name: str = Field(..., min_length=1, max_length=80)
    customer_phone: str = Field(default="+56900000000", max_length=30)
    description: Optional[str] = Field(default="", max_length=255)
    url_cancel: Optional[str] = None
    url_complete: Optional[str] = None


class SyncAckRequest(BaseModel):
    references: List[str]


def _check_erp_key(x_erp_sync_key: Optional[str]) -> None:
    expected = os.getenv("ERP_SYNC_API_KEY", "").strip()
    if not expected or not x_erp_sync_key or not hmac.compare_digest(x_erp_sync_key.strip(), expected):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")


async def _marcar_orden_pagada_tiendanube(order_id: str) -> str:
    store_id = os.getenv("TIENDANUBE_STORE_ID", "").strip()
    token = os.getenv("TIENDANUBE_ACCESS_TOKEN", "").strip()
    if not store_id or not token or not order_id.isdigit():
        return "skipped_no_config"

    url = f"https://api.tiendanube.com/v1/{store_id}/orders/{order_id}"
    headers = {
        "Authentication": f"bearer {token}",
        "User-Agent": "AromasDelPacifico AppDespachos (contacto@aromadelpacifico.cl)",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.put(url, headers=headers, json={"payment_status": "paid"})
        return "ok" if resp.status_code in (200, 201) else f"http_{resp.status_code}"
    except Exception as exc:
        return f"error_{type(exc).__name__}"


@router.post("/crear-pago")
async def crear_pago(req: CrearPagoRequest):
    base_url = os.getenv("TUU_API_BASE_URL", "https://frontend-api.payment.haulmer.dev/v1/payment").strip()
    account_id = os.getenv("TUU_ACCOUNT_ID", "62224230").strip()
    secret_key = os.getenv("TUU_WEBHOOK_SECRET", "").strip()
    public_url = os.getenv("PUBLIC_URL", "https://app-despachos.onrender.com").rstrip("/")

    if not secret_key:
        raise HTTPException(status_code=500, detail="Falta TUU_WEBHOOK_SECRET en Render")

    payload: Dict[str, Any] = {
        "x_account_id": account_id,
        "x_amount": req.amount,
        "x_currency": "CLP",
        "x_customer_email": req.customer_email,
        "x_customer_first_name": req.customer_first_name,
        "x_customer_last_name": req.customer_last_name,
        "x_customer_phone": req.customer_phone,
        "x_description": req.description or f"Pedido #{req.order_id} - Aromas del Pacífico",
        "x_reference": req.order_id,
        "x_shop_name": "Aromas del Pacífico",
        "x_url_callback": f"{public_url}/tuu/webhook",
        "x_url_cancel": req.url_cancel or "https://www.aromadelpacifico.cl",
        "x_url_complete": req.url_complete or f"https://www.aromadelpacifico.cl?ref={req.order_id}",
    }
    payload["x_signature"] = generar_firma_tuu(payload, secret_key)

    headers = {
        "X-REDIRECT": "false",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(base_url, headers=headers, json=payload)

    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)

    now = datetime.now(timezone.utc).isoformat()
    conn = _get_conn()
    try:
        conn.execute(
            """
            INSERT OR IGNORE INTO tuu_pagos
            (x_reference, x_account_id, x_amount, x_currency, x_result, tiendanube_order_id, raw_payload, created_at, updated_at)
            VALUES (?, ?, ?, 'CLP', 'initiated', ?, ?, ?, ?)
            """,
            (req.order_id, account_id, req.amount, req.order_id, json.dumps(payload), now, now),
        )
        conn.commit()
    finally:
        conn.close()

    try:
        return resp.json()
    except Exception:
        return {"raw": resp.text, "x_reference": req.order_id}


@router.post("/webhook")
async def tuu_webhook(request: Request):
    secret_key = os.getenv("TUU_WEBHOOK_SECRET", "").strip()
    if not secret_key:
        return JSONResponse(status_code=500, content={"ok": False, "error": "missing_secret"})

    form = await request.form()
    datos = {k: str(v) for k, v in form.items()}
    firma_recibida = datos.get("x_signature", "")

    if not firma_recibida:
        return JSONResponse(status_code=400, content={"ok": False, "error": "missing_x_signature"})

    firma_esperada = generar_firma_tuu(datos, secret_key)
    if not hmac.compare_digest(firma_recibida.lower(), firma_esperada.lower()):
        return JSONResponse(status_code=401, content={"ok": False, "error": "invalid_signature"})

    x_ref = datos.get("x_reference", "").strip()
    x_result = datos.get("x_result", "").strip().lower()
    now = datetime.now(timezone.utc).isoformat()
    client_ip = request.client.host if request.client else ""

    tn_status = "not_applicable"
    if x_result == "completed" and x_ref:
        tn_status = await _marcar_orden_pagada_tiendanube(x_ref)

    conn = _get_conn()
    try:
        conn.execute(
            """
            INSERT INTO tuu_pagos (
                x_reference, x_account_id, x_amount, x_currency, x_result,
                x_timestamp, x_message, tiendanube_order_id, tiendanube_sync_status,
                erp_synced, raw_payload, source_ip, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
            ON CONFLICT(x_reference) DO UPDATE SET
                x_result = excluded.x_result,
                x_timestamp = excluded.x_timestamp,
                x_message = excluded.x_message,
                tiendanube_sync_status = excluded.tiendanube_sync_status,
                erp_synced = CASE WHEN tuu_pagos.x_result = excluded.x_result THEN tuu_pagos.erp_synced ELSE 0 END,
                raw_payload = excluded.raw_payload,
                source_ip = excluded.source_ip,
                updated_at = excluded.updated_at
            """,
            (
                x_ref,
                datos.get("x_account_id", ""),
                float(datos.get("x_amount", 0) or 0),
                datos.get("x_currency", "CLP"),
                x_result,
                datos.get("x_timestamp", now),
                datos.get("x_message", ""),
                x_ref,
                tn_status,
                json.dumps(datos),
                client_ip,
                now,
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return JSONResponse(status_code=200, content={"ok": True, "x_reference": x_ref, "x_result": x_result})


@router.get("/sync-pendientes")
async def sync_pendientes(x_erp_sync_key: Optional[str] = Header(default=None, alias="X-ERP-Sync-Key")):
    _check_erp_key(x_erp_sync_key)
    conn = _get_conn()
    try:
        rows = conn.execute(
            """
            SELECT x_reference, x_account_id, x_amount, x_currency, x_result,
                   x_timestamp, x_message, tiendanube_order_id, tiendanube_sync_status, updated_at
            FROM tuu_pagos
            WHERE erp_synced = 0 AND x_result IN ('completed', 'failed', 'pending')
            ORDER BY updated_at ASC
            LIMIT 100
            """
        ).fetchall()
        return {"ok": True, "pendientes": [dict(r) for r in rows]}
    finally:
        conn.close()


@router.post("/sync-ack")
async def sync_ack(
    req: SyncAckRequest,
    x_erp_sync_key: Optional[str] = Header(default=None, alias="X-ERP-Sync-Key"),
):
    _check_erp_key(x_erp_sync_key)
    if not req.references:
        return {"ok": True, "updated": 0}
    conn = _get_conn()
    try:
        placeholders = ",".join("?" for _ in req.references)
        cur = conn.execute(
            f"UPDATE tuu_pagos SET erp_synced = 1 WHERE x_reference IN ({placeholders})",
            req.references,
        )
        conn.commit()
        return {"ok": True, "updated": cur.rowcount}
    finally:
        conn.close()
