import hashlib
import hmac
import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field

logger = logging.getLogger("tuu_router")

router = APIRouter(prefix="/tuu", tags=["TUU Pago Online"])

# --- Configuración por variables de entorno (cero hardcoding) ---
TUU_API_KEY = os.getenv("TUU_API_KEY", "")
TUU_API_BASE_URL = os.getenv("TUU_API_BASE_URL", "https://api.tuu.cl").rstrip("/")
TUU_WEBHOOK_SECRET = os.getenv("TUU_WEBHOOK_SECRET", "")

TIENDANUBE_STORE_ID = os.getenv("TIENDANUBE_STORE_ID", "")
TIENDANUBE_ACCESS_TOKEN = os.getenv("TIENDANUBE_ACCESS_TOKEN", "")
TIENDANUBE_USER_AGENT = "AromasDelPacifico-AppDespachos (contacto@aromadelpacifico.cl)"

ERP_SYNC_API_KEY = os.getenv("ERP_SYNC_API_KEY", "")
SYNC_DB_PATH = os.getenv("TUU_SYNC_DB_PATH", "tuu_sync_queue.sqlite")

_PROCESSED_ORDERS: set[str] = set()


def _init_sync_db() -> None:
    with sqlite3.connect(SYNC_DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tuu_sync_queue (
                tuu_transaction_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                amount_clp INTEGER NOT NULL,
                payment_method TEXT,
                customer_email TEXT,
                paid_at_iso TEXT NOT NULL,
                raw_status TEXT NOT NULL,
                sync_status TEXT NOT NULL DEFAULT 'PENDIENTE',
                synced_at_iso TEXT
            )
        """)
        conn.commit()


_init_sync_db()


class CrearPagoRequest(BaseModel):
    order_id: str = Field(..., description="ID de la orden en Tiendanube")
    amount_clp: int = Field(..., gt=0, description="Monto total en CLP (entero)")
    customer_email: str = Field(..., min_length=5, max_length=160)
    customer_name: str = Field(..., min_length=2, max_length=120)
    return_url: str = Field(..., description="URL de retorno al finalizar en TUU")
    cancel_url: Optional[str] = Field(None, description="URL si el cliente cancela")
    description: Optional[str] = Field(default="Compra Aromas del Pacífico SpA")


class CrearPagoResponse(BaseModel):
    order_id: str
    payment_url: str
    tuu_transaction_id: Optional[str] = None
    status: str


class SyncAckRequest(BaseModel):
    tuu_transaction_ids: list[str]


def _verify_webhook_signature(raw_body: bytes, signature_header: Optional[str]) -> bool:
    if not TUU_WEBHOOK_SECRET or not signature_header:
        return False
    provided_sig = signature_header.split("=", 1)[-1].strip()
    expected_sig = hmac.new(
        TUU_WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected_sig, provided_sig)


def _verify_erp_key(x_erp_key: Optional[str] = Header(default=None, alias="X-ERP-Sync-Key")) -> None:
    if not ERP_SYNC_API_KEY or not x_erp_key:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Falta X-ERP-Sync-Key.")
    if not hmac.compare_digest(ERP_SYNC_API_KEY, x_erp_key):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Clave de sincronización inválida.")


async def _mark_tiendanube_order_paid(order_id: str, tuu_tx_id: str) -> None:
    if not TIENDANUBE_STORE_ID or not TIENDANUBE_ACCESS_TOKEN:
        logger.error("Faltan credenciales de Tiendanube en variables de entorno.")
        return
    url = f"https://api.tiendanube.com/v1/{TIENDANUBE_STORE_ID}/orders/{order_id}"
    headers = {
        "Authentication": f"bearer {TIENDANUBE_ACCESS_TOKEN}",
        "User-Agent": TIENDANUBE_USER_AGENT,
        "Content-Type": "application/json",
    }
    payload = {
        "payment_status": "paid",
        "note": f"Pago confirmado vía TUU Online (TX: {tuu_tx_id}) -> Cuenta AndCo. / TUU (ADP).",
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.put(url, headers=headers, json=payload)
        if resp.status_code not in (200, 201):
            logger.error("Error Tiendanube [%s]: %s", resp.status_code, resp.text)


def _enqueue_for_erp(event: dict, order_id: str, tuu_tx_id: str) -> None:
    amount_clp = int(event.get("amount") or event.get("amount_clp") or 0)
    method = str(event.get("payment_method") or event.get("card_type") or "DESCONOCIDO").upper()
    email = str(event.get("customer", {}).get("email") or "")
    now_iso = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(SYNC_DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO tuu_sync_queue
            (tuu_transaction_id, order_id, amount_clp, payment_method, customer_email, paid_at_iso, raw_status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (tuu_tx_id, order_id, amount_clp, method, email, now_iso, "PAID"),
        )
        conn.commit()


@router.post("/crear-pago", response_model=CrearPagoResponse, status_code=status.HTTP_201_CREATED)
async def crear_pago_tuu(payload: CrearPagoRequest):
    if not TUU_API_KEY:
        raise HTTPException(status_code=500, detail="TUU_API_KEY no configurada en el servidor.")
    tuu_payload: Dict[str, Any] = {
        "amount": payload.amount_clp,
        "currency": "CLP",
        "order_id": payload.order_id,
        "description": payload.description,
        "customer": {"name": payload.customer_name, "email": payload.customer_email},
        "return_url": payload.return_url,
        "cancel_url": payload.cancel_url or payload.return_url,
        "payment_methods": ["debit", "credit"],
        "installments_interest_free": False,
    }
    headers = {"Authorization": f"Bearer {TUU_API_KEY}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(f"{TUU_API_BASE_URL}/payments", headers=headers, json=tuu_payload)
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPStatusError as exc:
        logger.error("Error API TUU [%s]: %s", exc.response.status_code, exc.response.text)
        raise HTTPException(status_code=502, detail="No se pudo inicializar el pago en TUU.")
    except httpx.RequestError as exc:
        logger.error("Fallo de red hacia TUU: %s", str(exc))
        raise HTTPException(status_code=504, detail="Timeout al conectar con TUU.")

    payment_url = data.get("payment_url") or data.get("url")
    if not payment_url:
        raise HTTPException(status_code=502, detail="TUU no devolvió una URL de pago válida.")

    return CrearPagoResponse(
        order_id=payload.order_id,
        payment_url=payment_url,
        tuu_transaction_id=data.get("id") or data.get("transaction_id"),
        status="pending",
    )


@router.post("/webhook", status_code=status.HTTP_200_OK)
async def webhook_tuu(
    request: Request,
    background_tasks: BackgroundTasks,
    x_tuu_signature: Optional[str] = Header(default=None, alias="X-TUU-Signature"),
):
    raw_body = await request.body()
    if not _verify_webhook_signature(raw_body, x_tuu_signature):
        raise HTTPException(status_code=401, detail="Firma de webhook inválida.")

    event = await request.json()
    order_id = str(event.get("order_id") or event.get("metadata", {}).get("order_id") or "")
    tx_status = str(event.get("status", "")).lower()
    tuu_tx_id = str(event.get("transaction_id") or event.get("id") or "N/A")

    if not order_id:
        return {"received": True, "action": "ignored_no_order_id"}
    if order_id in _PROCESSED_ORDERS:
        return {"received": True, "action": "already_processed"}

    if tx_status in ("paid", "approved", "succeeded", "completed"):
        _PROCESSED_ORDERS.add(order_id)
        background_tasks.add_task(_mark_tiendanube_order_paid, order_id, tuu_tx_id)
        background_tasks.add_task(_enqueue_for_erp, event, order_id, tuu_tx_id)
        return {"received": True, "action": "order_marked_paid_queued"}

    return {"received": True, "action": f"status_{tx_status}"}


@router.get("/sync-pendientes", dependencies=[Depends(_verify_erp_key)])
async def listar_pendientes_erp():
    with sqlite3.connect(SYNC_DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM tuu_sync_queue WHERE sync_status = 'PENDIENTE' ORDER BY paid_at_iso ASC"
        ).fetchall()
    return {"count": len(rows), "items": [dict(r) for r in rows]}


@router.post("/sync-ack", dependencies=[Depends(_verify_erp_key)])
async def confirmar_sync_erp(payload: SyncAckRequest):
    if not payload.tuu_transaction_ids:
        return {"updated": 0}
    now_iso = datetime.now(timezone.utc).isoformat()
    placeholders = ",".join("?" for _ in payload.tuu_transaction_ids)
    with sqlite3.connect(SYNC_DB_PATH) as conn:
        cur = conn.execute(
            f"""
            UPDATE tuu_sync_queue
            SET sync_status = 'SINCRONIZADO', synced_at_iso = ?
            WHERE tuu_transaction_id IN ({placeholders})
            """,
            [now_iso, *payload.tuu_transaction_ids],
        )
        conn.commit()
    return {"updated": cur.rowcount}

