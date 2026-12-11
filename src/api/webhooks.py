import asyncio
import hashlib
import hmac
import json
import logging
from typing import Dict, Any, Optional, Set
from fastapi import APIRouter, Request, Depends, HTTPException, Header, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, joinedload
from src.core.database import get_db
from src.core.datetime_peru import now_peru
from src.core.intern_logger import log_intern
from src.models.document import Document
from src.models.despatch import Despatch
from src.models.webhook_log import WebhookLog
from src.schemas.document import DocumentOut
from src.schemas.despatch import DespatchOut
from src.services.facturador.responses import clean_file_url, map_status
from src.services.facturador.sync import reverse_applied_advances_for_document
from src.services.system_settings import get_effective_webhook_secret

logger = logging.getLogger("webhook_receiver")
WEBHOOK_PREFIX = "/webhooks"
WEBHOOK_ENDPOINT = "/haniafacs"
WEBHOOK_FULL_PATH = f"/api{WEBHOOK_PREFIX}{WEBHOOK_ENDPOINT}"

router = APIRouter(prefix=WEBHOOK_PREFIX, tags=["Webhooks"])

_sse_subscribers: Set[asyncio.Queue] = set()
_shutting_down: bool = False


def verify_webhook_signature(
    raw_body: bytes, signature_header: Optional[str], secret: str
) -> bool:
    """Verifica la firma HMAC-SHA256 enviada por Haniafacs (`X-Haniafacs-Signature: sha256=<hex>`)."""
    if not secret:
        return True
    if not signature_header:
        return False
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(signature_header.strip(), expected)


def close_all_sse_streams() -> None:
    global _shutting_down
    _shutting_down = True
    for q in list(_sse_subscribers):
        try:
            q.put_nowait(None)
        except Exception:
            pass


async def _broadcast_sse(payload: Dict[str, Any]) -> None:
    if not _sse_subscribers:
        return
    msg = f"data: {json.dumps(payload, default=str)}\n\n"
    for q in list(_sse_subscribers):
        try:
            q.put_nowait(msg)
        except Exception:
            pass


@router.get("/stream")
async def stream_webhook_updates(request: Request):
    """Stream SSE en tiempo real para notificar al frontend cambios de estado SUNAT."""
    queue: asyncio.Queue = asyncio.Queue()
    _sse_subscribers.add(queue)

    async def event_generator():
        try:
            yield "retry: 1500\n: connected\n\n"
            ticks = 0
            while not _shutting_down and ticks < 25:
                if await request.is_disconnected():
                    break
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=1.0)
                    if data is None:
                        break
                    yield data
                except asyncio.TimeoutError:
                    ticks += 1
                    if ticks % 15 == 0:
                        yield ": keep-alive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            _sse_subscribers.discard(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(WEBHOOK_ENDPOINT, status_code=status.HTTP_200_OK)
async def receive_haniafacs_webhook(
    request: Request,
    db: Session = Depends(get_db),
    x_haniafacs_event: Optional[str] = Header(None, alias="X-Haniafacs-Event"),
    x_haniafacs_signature: Optional[str] = Header(None, alias="X-Haniafacs-Signature"),
):
    """Receptor oficial de eventos asíncronos emitidos por Haniafacs API (facturador electrónico)."""
    raw_body = await request.body()

    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        if not isinstance(payload, dict):
            payload = {"raw": payload}
    except Exception as exc:
        logger.error(f"Error parseando cuerpo del webhook de Haniafacs: {exc}")
        log_intern(
            level="WARNING",
            channel="webhooks",
            event="webhook_invalid_json",
            message=f"Webhook con JSON inválido: {exc}",
            status_code=400,
        )
        raise HTTPException(status_code=400, detail="Formato JSON no válido")

    event = x_haniafacs_event or payload.get("event", "unknown")
    sig_truncated = (x_haniafacs_signature[:100] if x_haniafacs_signature else None)

    # Validar firma HMAC-SHA256 si hay secret configurado en BD o .env
    webhook_secret = get_effective_webhook_secret(db=db)
    if webhook_secret and not verify_webhook_signature(
        raw_body, x_haniafacs_signature, webhook_secret
    ):
        logger.warning("Webhook rechazado por firma inválida [%s]", event)
        invalid_log = WebhookLog(
            event_type=str(event)[:50],
            signature=sig_truncated,
            payload=payload,
            status_processed="invalid_signature",
            message="Firma HMAC-SHA256 inválida",
            created_at=now_peru(),
        )
        db.add(invalid_log)
        db.commit()
        log_intern(
            level="WARNING",
            channel="webhooks",
            event="webhook_invalid_signature",
            message=f"Firma inválida para evento {event}",
            status_code=401,
            context={"event": event, "has_signature": bool(x_haniafacs_signature)},
        )
        raise HTTPException(status_code=401, detail="Firma de webhook inválida")

    data = payload.get("data", {}) or {}
    haniafacs_id = str(data.get("id")) if data.get("id") else None
    external_id = str(data.get("external_id")) if data.get("external_id") else None
    series = data.get("series")
    correlative = data.get("correlative")
    sunat_info = data.get("sunat", {}) or {}
    links = data.get("links", {}) or {}

    document_id = None
    despatch_id = None
    company_id = None
    doc_number = (
        f"{str(series).upper()}-{str(int(correlative)).zfill(8)}"
        if series and correlative is not None
        else None
    )
    status_processed = "processed"
    process_message = "Procesado"
    sse_payload: Optional[Dict[str, Any]] = None

    try:
        # 1. Tratar eventos de Guías de Remisión
        if str(event).startswith("despatch."):
            despatch = None
            for attempt in range(2):
                if haniafacs_id:
                    despatch = (
                        db.query(Despatch)
                        .options(joinedload(Despatch.items))
                        .filter(Despatch.facturador_despatch_id == haniafacs_id)
                        .first()
                    )
                if not despatch and external_id and external_id.isdigit():
                    despatch = (
                        db.query(Despatch)
                        .options(joinedload(Despatch.items))
                        .filter(Despatch.id == int(external_id))
                        .first()
                    )
                if not despatch and series and correlative:
                    despatch = (
                        db.query(Despatch)
                        .options(joinedload(Despatch.items))
                        .filter(
                            Despatch.series == series.upper(),
                            Despatch.correlative == int(correlative),
                        )
                        .first()
                    )
                if despatch or attempt == 1:
                    break
                await asyncio.sleep(0.5)
                db.expire_all()

            if despatch:
                despatch_id = despatch.id
                company_id = despatch.company_id
                doc_number = despatch.despatch_number
                if haniafacs_id and not despatch.facturador_despatch_id:
                    despatch.facturador_despatch_id = haniafacs_id

                if event == "despatch.accepted":
                    despatch.status = "accepted"
                    despatch.sunat_code = str(sunat_info.get("code") or "0")
                    despatch.sunat_description = sunat_info.get(
                        "description", "Guía aceptada por SUNAT"
                    )
                    if links.get("pdf"):
                        despatch.pdf_url = clean_file_url(links["pdf"])
                    if links.get("xml"):
                        despatch.xml_url = clean_file_url(links["xml"])
                    if links.get("cdr"):
                        despatch.cdr_url = clean_file_url(links["cdr"])
                elif event == "despatch.rejected":
                    despatch.status = "rejected"
                    despatch.sunat_code = str(sunat_info.get("code") or "99")
                    despatch.sunat_description = sunat_info.get(
                        "description", "Guía rechazada por SUNAT"
                    )
                elif event in ["despatch.processing", "despatch.sending"]:
                    despatch.status = "sending"
                    despatch.sunat_description = sunat_info.get(
                        "description", "Enviando o en proceso con SUNAT"
                    )
                elif event in ["despatch.error", "despatch.failed", "despatch.waiting"]:
                    despatch.status = "error" if "waiting" not in event else "sending"
                    despatch.sunat_code = str(sunat_info.get("code") or "ERROR")
                    despatch.sunat_description = sunat_info.get(
                        "description", "Error de comunicación o envío con SUNAT"
                    )
                elif event == "despatch.void_pending":
                    despatch.status = "void_pending"
                elif event == "despatch.void_failed":
                    despatch.status = map_status(data.get("status") or "accepted")
                    despatch.sunat_description = (
                        data.get("void_sunat_description")
                        or sunat_info.get("description")
                        or "Anulación rechazada por SUNAT"
                    )
                    log_intern(
                        level="WARNING",
                        channel="webhooks",
                        event="despatch_void_failed",
                        message=f"Fallo de anulación para guía {despatch.despatch_number}: {despatch.sunat_description}",
                        company_id=despatch.company_id,
                        document_number=despatch.despatch_number,
                        context={
                            "despatch_id": despatch.id,
                            "status": despatch.status,
                            "void_sunat_description": despatch.sunat_description,
                        },
                    )
                elif event == "despatch.voided":
                    despatch.status = "voided"
                    if despatch.voided_at is None:
                        despatch.voided_at = now_peru()

                process_message = f"Guía ID {despatch.id} actualizada a {despatch.status}"
                try:
                    sse_payload = {
                        "type": "despatch",
                        "event": event,
                        "data": DespatchOut.model_validate(despatch).model_dump(
                            mode="json"
                        ),
                    }
                except Exception as exc:
                    logger.warning(f"No se pudo serializar DespatchOut para SSE: {exc}")
                    sse_payload = {
                        "type": "despatch",
                        "event": event,
                        "data": {
                            "id": despatch.id,
                            "series": despatch.series,
                            "correlative": despatch.correlative,
                            "despatch_number": despatch.despatch_number,
                            "status": despatch.status,
                            "sunat_code": despatch.sunat_code,
                            "sunat_description": despatch.sunat_description,
                            "pdf_url": despatch.pdf_url,
                            "xml_url": despatch.xml_url,
                            "cdr_url": despatch.cdr_url,
                        },
                    }
            else:
                status_processed = "not_found"
                process_message = f"Guía {series}-{correlative} no encontrada localmente"

        # 2. Tratar eventos de Comprobantes de Pago (01, 03, 07, 08)
        else:
            document = None
            for attempt in range(2):
                if haniafacs_id:
                    document = (
                        db.query(Document)
                        .options(joinedload(Document.items))
                        .filter(Document.facturador_document_id == haniafacs_id)
                        .first()
                    )
                if not document and external_id and external_id.isdigit():
                    document = (
                        db.query(Document)
                        .options(joinedload(Document.items))
                        .filter(Document.id == int(external_id))
                        .first()
                    )
                if not document and series and correlative:
                    document = (
                        db.query(Document)
                        .options(joinedload(Document.items))
                        .filter(
                            Document.series == series.upper(),
                            Document.correlative == int(correlative),
                        )
                        .first()
                    )
                if document or attempt == 1:
                    break
                await asyncio.sleep(0.5)
                db.expire_all()

            if document:
                document_id = document.id
                company_id = document.company_id
                doc_number = document.document_number
                if haniafacs_id and not document.facturador_document_id:
                    document.facturador_document_id = haniafacs_id

                if event == "document.accepted":
                    document.status = "accepted"
                    document.sunat_code = str(sunat_info.get("code") or "0")
                    document.sunat_description = sunat_info.get(
                        "description", "Comprobante aceptado por SUNAT"
                    )
                    if links.get("pdf"):
                        document.pdf_url = clean_file_url(links["pdf"])
                    if links.get("xml"):
                        document.xml_url = clean_file_url(links["xml"])
                    if links.get("cdr"):
                        document.cdr_url = clean_file_url(links["cdr"])
                elif event == "document.rejected":
                    document.status = "rejected"
                    document.sunat_code = str(sunat_info.get("code") or "99")
                    document.sunat_description = sunat_info.get(
                        "description", "Comprobante rechazado por SUNAT"
                    )
                elif event in ["document.processing", "document.sending"]:
                    document.status = "sending"
                    document.sunat_description = sunat_info.get(
                        "description", "Enviando o en proceso con SUNAT"
                    )
                elif event in ["document.error", "document.failed", "document.waiting"]:
                    document.status = "error" if "waiting" not in event else "sending"
                    document.sunat_code = str(sunat_info.get("code") or "ERROR")
                    document.sunat_description = sunat_info.get(
                        "description", "Error de comunicación o envío con SUNAT"
                    )
                elif event == "document.void_pending":
                    document.status = "void_pending"
                elif event == "document.void_failed":
                    document.status = map_status(data.get("status") or "accepted")
                    document.sunat_description = (
                        data.get("void_sunat_description")
                        or sunat_info.get("description")
                        or "Anulación rechazada por SUNAT"
                    )
                    log_intern(
                        level="WARNING",
                        channel="webhooks",
                        event="document_void_failed",
                        message=f"Fallo de anulación para comprobante {document.document_number}: {document.sunat_description}",
                        company_id=document.company_id,
                        document_number=document.document_number,
                        context={
                            "document_id": document.id,
                            "status": document.status,
                            "void_sunat_description": document.sunat_description,
                        },
                    )
                elif event == "document.voided":
                    document.status = "voided"
                    if document.voided_at is None:
                        document.voided_at = now_peru()
                    reverse_applied_advances_for_document(db, document.id)
                    if links.get("xml"):
                        document.void_xml_url = clean_file_url(links["xml"])
                    if links.get("cdr"):
                        document.void_cdr_url = clean_file_url(links["cdr"])

                process_message = (
                    f"Comprobante ID {document.id} actualizado a {document.status}"
                )
                try:
                    sse_payload = {
                        "type": "document",
                        "event": event,
                        "data": DocumentOut.model_validate(document).model_dump(
                            mode="json"
                        ),
                    }
                except Exception as exc:
                    logger.warning(f"No se pudo serializar DocumentOut para SSE: {exc}")
                    sse_payload = {
                        "type": "document",
                        "event": event,
                        "data": {
                            "id": document.id,
                            "series": document.series,
                            "correlative": document.correlative,
                            "document_number": document.document_number,
                            "status": document.status,
                            "sunat_code": document.sunat_code,
                            "sunat_description": document.sunat_description,
                            "pdf_url": document.pdf_url,
                            "xml_url": document.xml_url,
                            "cdr_url": document.cdr_url,
                        },
                    }
            else:
                status_processed = "not_found"
                process_message = (
                    f"Comprobante {series}-{correlative} no encontrado localmente"
                )

        # 3. Guardar log de auditoría
        webhook_log = WebhookLog(
            event_type=str(event)[:50],
            document_id=document_id,
            despatch_id=despatch_id,
            signature=sig_truncated,
            payload=payload,
            status_processed=status_processed,
            message=process_message,
            created_at=now_peru(),
        )
        db.add(webhook_log)
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception("Error procesando webhook [%s]: %s", event, exc)
        try:
            err_log = WebhookLog(
                event_type=str(event)[:50],
                document_id=document_id,
                despatch_id=despatch_id,
                signature=sig_truncated,
                payload=payload,
                status_processed="error",
                message=str(exc)[:1000],
                created_at=now_peru(),
            )
            db.add(err_log)
            db.commit()
        except Exception:
            db.rollback()
        log_intern(
            level="ERROR",
            channel="webhooks",
            event="webhook_processing_error",
            message=f"Error procesando webhook {event}: {exc}",
            company_id=company_id,
            document_number=doc_number,
            status_code=500,
            context={"event": event, "error": repr(exc)},
        )
        raise HTTPException(status_code=500, detail="Error procesando webhook")

    if sse_payload:
        await _broadcast_sse(sse_payload)

    log_intern(
        level="INFO" if status_processed == "processed" else "WARNING",
        channel="webhooks",
        event=f"webhook_{status_processed}",
        message=f"[{event}] -> {process_message}",
        company_id=company_id,
        document_number=doc_number,
        status_code=200,
        context={
            "event": event,
            "status_processed": status_processed,
            "document_id": document_id,
            "despatch_id": despatch_id,
            "facturador_id": haniafacs_id,
        },
    )
    logger.info(f"Haniafacs Webhook recibido ({status_processed}): [{event}] -> {process_message}")
    return {
        "status": "success",
        "status_processed": status_processed,
        "message": process_message,
        "event": event,
    }
