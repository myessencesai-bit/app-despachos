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
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tuu_pagos_log (
            tuu_tx_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            monto_bruto REAL DEFAULT 0,
            comision REAL DEFAULT 0,
            monto_liquido REAL DEFAULT 0,
            estado TEXT DEFAULT 'pending',
            tiendanube_sync_status TEXT DEFAULT 'pending',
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
        "x_url_cancel": req.url_cancel or "https://www.aromasdelpacifico.cl",
        "x_url_complete": req.url_complete or "https://www.aromasdelpacifico.cl",
        # Solo contado, débito y crédito normal (sin cuotas sin interés)
        "x_max_installments": 1,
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
        conn.execute(
            """
            INSERT OR IGNORE INTO tuu_pagos_log
            (tuu_tx_id, order_id, monto_bruto, comision, monto_liquido, estado, tiendanube_sync_status, created_at, updated_at)
            VALUES (?, ?, ?, 0, ?, 'pending', 'pending', ?, ?)
            """,
            (req.order_id, req.order_id, float(req.amount), float(req.amount), now, now),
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
    tuu_tx_id = (datos.get("x_gateway_reference") or datos.get("tuu_tx_id") or x_ref).strip()
    x_result = datos.get("x_result", "").strip().lower()
    now = datetime.now(timezone.utc).isoformat()
    client_ip = request.client.host if request.client else ""

    # Idempotencia: si tuu_tx_id ya figura paid/settled/completed en tuu_pagos_log, responder 200 sin duplicar
    conn_chk = _get_conn()
    try:
        ex_log = conn_chk.execute(
            "SELECT estado FROM tuu_pagos_log WHERE tuu_tx_id = ? LIMIT 1",
            (tuu_tx_id,),
        ).fetchone()
        if ex_log and str(ex_log["estado"] or "").lower() in ("paid", "settled", "completed"):
            return JSONResponse(status_code=200, content={"ok": True, "idempotente": True, "x_reference": x_ref, "tuu_tx_id": tuu_tx_id, "estado": ex_log["estado"]})
    finally:
        conn_chk.close()

    # Anti-spoofing: re-consulta el estado real en TUU_BASE_URL si TUU_API_KEY + TUU_BASE_URL están configurados
    if x_result in ("completed", "paid") and tuu_tx_id:
        estado_verificado = await _verificar_estado_real_tuu(tuu_tx_id)
        if estado_verificado is not None and estado_verificado not in ("completed", "paid", "settled", "approved"):
            return JSONResponse(status_code=400, content={"ok": False, "error": f"estado_no_confirmado:{estado_verificado}"})

    tn_status = "not_applicable"
    estado_log = "paid" if x_result in ("completed", "paid") else (x_result or "pending")
    if x_result in ("completed", "paid") and x_ref:
        tn_status = await _marcar_orden_pagada_tiendanube(x_ref)

    monto_bruto = float(datos.get("x_amount", 0) or 0)
    comision = float(datos.get("x_fee") or datos.get("comision") or 0)
    monto_liquido = float(datos.get("x_net_amount") or datos.get("monto_liquido") or max(0.0, monto_bruto - comision))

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
                monto_bruto,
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
        conn.execute(
            """
            INSERT INTO tuu_pagos_log (
                tuu_tx_id, order_id, monto_bruto, comision, monto_liquido,
                estado, tiendanube_sync_status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tuu_tx_id) DO UPDATE SET
                monto_bruto = excluded.monto_bruto,
                comision = excluded.comision,
                monto_liquido = excluded.monto_liquido,
                estado = excluded.estado,
                tiendanube_sync_status = excluded.tiendanube_sync_status,
                updated_at = excluded.updated_at
            """,
            (tuu_tx_id, x_ref, monto_bruto, comision, monto_liquido, estado_log, tn_status, now, now),
        )
        conn.commit()
    finally:
        conn.close()

    return JSONResponse(status_code=200, content={"ok": True, "x_reference": x_ref, "x_result": x_result})


def _check_conciliacion_bearer(authorization: Optional[str]) -> None:
    expected = os.getenv("ADP_CONCILIACION_TOKEN", "").strip()
    if not expected or not authorization:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")
    if not hmac.compare_digest(parts[1].strip(), expected):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")


async def _verificar_estado_real_tuu(tx_id: str) -> Optional[str]:
    """Anti-spoofing: re-consulta el estado real en TUU si TUU_API_KEY + TUU_BASE_URL están configurados."""
    api_key = os.getenv("TUU_API_KEY", "").strip()
    base_url = os.getenv("TUU_BASE_URL", "").strip().rstrip("/")
    if not api_key or not base_url or not tx_id:
        return None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{base_url}/payments/{tx_id}",
                headers={"Authorization": f"Bearer {api_key}", "X-API-Key": api_key, "Accept": "application/json"},
            )
        if resp.status_code == 200:
            body = resp.json()
            if isinstance(body, dict):
                return str(body.get("status") or body.get("x_result") or "").strip().lower() or None
    except Exception:
        return None
    return None


@router.get("/conciliacion")
async def conciliacion_tuu(
    fecha_desde: Optional[str] = None,
    fecha_hasta: Optional[str] = None,
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
):
    """Devuelve registros `paid` / `settled` de `tuu_pagos_log` para conciliación en AndCo. / TUU (id_cuenta=9)."""
    _check_conciliacion_bearer(authorization)
    conds = ["estado IN ('paid', 'settled', 'completed')"]
    params: List[Any] = []
    if fecha_desde:
        conds.append("SUBSTR(COALESCE(updated_at, ''), 1, 10) >= ?")
        params.append(fecha_desde.strip()[:10])
    if fecha_hasta:
        conds.append("SUBSTR(COALESCE(updated_at, ''), 1, 10) <= ?")
        params.append(fecha_hasta.strip()[:10])

    conn = _get_conn()
    try:
        rows = conn.execute(
            f"""
            SELECT order_id, tuu_tx_id, monto_bruto, comision, monto_liquido,
                   estado, tiendanube_sync_status, created_at, updated_at
            FROM tuu_pagos_log
            WHERE {' AND '.join(conds)}
            ORDER BY updated_at DESC
            LIMIT 500
            """,
            tuple(params),
        ).fetchall()
        return {"ok": True, "total": len(rows), "pagos": [dict(r) for r in rows]}
    finally:
        conn.close()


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

