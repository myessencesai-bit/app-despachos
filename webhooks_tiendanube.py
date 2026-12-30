import hashlib
import hmac
import logging
import os
from fastapi import APIRouter, Header, HTTPException, Request, status

logger = logging.getLogger("app_despachos.webhooks")
router = APIRouter(prefix="/webhooks", tags=["Tiendanube Privacy Webhooks"])

# Client Secrets de Tiendanube: app #62365 (TUU / Haulmer) y app #43857 (Despachos)
TN_CLIENT_SECRET_TUU = os.getenv("TN_CLIENT_SECRET_TUU", "").strip()
TN_CLIENT_SECRET_APP = os.getenv("TN_CLIENT_SECRET", "").strip()


def verify_tiendanube_hmac(raw_body: bytes, signature: str | None) -> bool:
    """Valida el header X-Linkedstore-Hmac-Sha256 aceptando TN_CLIENT_SECRET_TUU o TN_CLIENT_SECRET."""
    secrets = [s for s in (TN_CLIENT_SECRET_TUU, TN_CLIENT_SECRET_APP) if s]
    if not secrets:
        logger.warning(
            "Ni TN_CLIENT_SECRET_TUU ni TN_CLIENT_SECRET están configurados; omitiendo validación HMAC."
        )
        return True

    if not signature:
        return False

    sig_clean = signature.strip()
    for secret in secrets:
        computed_hmac = hmac.new(
            key=secret.encode("utf-8"),
            msg=raw_body,
            digestmod=hashlib.sha256,
        ).hexdigest()
        if hmac.compare_digest(computed_hmac, sig_clean):
            return True

    return False


@router.post("/store-redact", status_code=status.HTTP_200_OK)
async def store_redact(
    request: Request,
    x_linkedstore_hmac_sha256: str | None = Header(default=None),
):
    raw_body = await request.body()
    if not verify_tiendanube_hmac(raw_body, x_linkedstore_hmac_sha256):
        logger.warning("Firma HMAC inválida en /webhooks/store-redact")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid HMAC signature",
        )

    payload = await request.json()
    store_id = payload.get("store_id")
    logger.info("Webhook store/redact recibido para store_id=%s", store_id)

    # app-despachos es stateless respecto a datos personales de la tienda.
    # Si en el futuro persistes tokens o logs por tienda, elimínalos aquí.
    return {"status": "ok", "event": "store/redact", "store_id": store_id}


@router.post("/customers-redact", status_code=status.HTTP_200_OK)
async def customers_redact(
    request: Request,
    x_linkedstore_hmac_sha256: str | None = Header(default=None),
):
    raw_body = await request.body()
    if not verify_tiendanube_hmac(raw_body, x_linkedstore_hmac_sha256):
        logger.warning("Firma HMAC inválida en /webhooks/customers-redact")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid HMAC signature",
        )

    payload = await request.json()
    store_id = payload.get("store_id")
    customer = payload.get("customer") or {}
    logger.info(
        "Webhook customers/redact recibido para store_id=%s customer_id=%s",
        store_id,
        customer.get("id"),
    )

    return {"status": "ok", "event": "customers/redact", "store_id": store_id}


@router.post("/customers-data-request", status_code=status.HTTP_200_OK)
async def customers_data_request(
    request: Request,
    x_linkedstore_hmac_sha256: str | None = Header(default=None),
):
    raw_body = await request.body()
    if not verify_tiendanube_hmac(raw_body, x_linkedstore_hmac_sha256):
        logger.warning("Firma HMAC inválida en /webhooks/customers-data-request")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid HMAC signature",
        )

    payload = await request.json()
    store_id = payload.get("store_id")
    customer = payload.get("customer") or {}
    logger.info(
        "Webhook customers/data_request recibido para store_id=%s customer_id=%s",
        store_id,
        customer.get("id"),
    )

    return {
        "status": "ok",
        "event": "customers/data_request",
        "store_id": store_id,
    }