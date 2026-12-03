import asyncio
import json
import logging
from datetime import datetime
from src.core.datetime_peru import now_peru
from typing import Dict, Any, Optional, Set
from fastapi import APIRouter, Request, Depends, HTTPException, Header, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, joinedload
from src.core.database import get_db
from src.models.document import Document
from src.models.despatch import Despatch
from src.models.webhook_log import WebhookLog
from src.schemas.document import DocumentOut
from src.schemas.despatch import DespatchOut

logger = logging.getLogger("webhook_receiver")
WEBHOOK_PREFIX = "/webhooks"
WEBHOOK_ENDPOINT = "/haniafacs"
WEBHOOK_FULL_PATH = f"/api{WEBHOOK_PREFIX}{WEBHOOK_ENDPOINT}"

router = APIRouter(prefix=WEBHOOK_PREFIX, tags=["Webhooks"])

_sse_subscribers: Set[asyncio.Queue] = set()
_shutting_down: bool = False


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
    """Receptor oficial de eventos asíncronos emitidos por Haniafacs API (facturador electrónico).

    Actualiza en tiempo real el estado ante SUNAT de Facturas, Boletas, Notas y Guías,
    almacenando los enlaces definitivos de descarga XML, CDR y PDF.
    """
    try:
        payload = await request.json()
    except Exception as exc:
        logger.error(f"Error parseando cuerpo del webhook de Haniafacs: {exc}")
        raise HTTPException(status_code=400, detail="Formato JSON no válido")

    event = x_haniafacs_event or payload.get("event", "unknown")
    data = payload.get("data", {})
    haniafacs_id = str(data.get("id")) if data.get("id") else None
    external_id = str(data.get("external_id")) if data.get("external_id") else None
    series = data.get("series")
    correlative = data.get("correlative")
    doc_type = data.get("document_type")
    doc_status = data.get("status", "pending")
    sunat_info = data.get("sunat", {}) or {}
    links = data.get("links", {}) or {}

    document_id = None
    despatch_id = None
    process_message = "Procesado"
    sse_payload: Optional[Dict[str, Any]] = None

    # 1. Tratar eventos de Guías de Remisión
    if event.startswith("despatch."):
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
            if haniafacs_id and not despatch.facturador_despatch_id:
                despatch.facturador_despatch_id = haniafacs_id

            if event == "despatch.accepted":
                despatch.status = "accepted"
                despatch.sunat_code = sunat_info.get("code", "0")
                despatch.sunat_description = sunat_info.get(
                    "description", "Guía aceptada por SUNAT"
                )
                if links.get("pdf"):
                    despatch.pdf_url = str(links["pdf"]).replace("hhttp://", "http://")
                if links.get("xml"):
                    despatch.xml_url = str(links["xml"]).replace("hhttp://", "http://")
                if links.get("cdr"):
                    despatch.cdr_url = str(links["cdr"]).replace("hhttp://", "http://")
            elif event == "despatch.rejected":
                despatch.status = "rejected"
                despatch.sunat_code = sunat_info.get("code", "99")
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
                despatch.sunat_code = sunat_info.get("code", "ERROR")
                despatch.sunat_description = sunat_info.get(
                    "description", "Error de comunicación o envío con SUNAT"
                )
            elif event == "despatch.voided":
                despatch.status = "voided"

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
            if haniafacs_id and not document.facturador_document_id:
                document.facturador_document_id = haniafacs_id

            if event == "document.accepted":
                document.status = "accepted"
                document.sunat_code = sunat_info.get("code", "0")
                document.sunat_description = sunat_info.get(
                    "description", "Comprobante aceptado por SUNAT"
                )
                if links.get("pdf"):
                    document.pdf_url = str(links["pdf"]).replace("hhttp://", "http://")
                if links.get("xml"):
                    document.xml_url = str(links["xml"]).replace("hhttp://", "http://")
                if links.get("cdr"):
                    document.cdr_url = str(links["cdr"]).replace("hhttp://", "http://")
            elif event == "document.rejected":
                document.status = "rejected"
                document.sunat_code = sunat_info.get("code", "99")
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
                document.sunat_code = sunat_info.get("code", "ERROR")
                document.sunat_description = sunat_info.get(
                    "description", "Error de comunicación o envío con SUNAT"
                )
            elif event == "document.voided":
                document.status = "voided"
                document.voided_at = now_peru()
                if links.get("xml"):
                    document.void_xml_url = str(links["xml"]).replace(
                        "hhttp://", "http://"
                    )
                if links.get("cdr"):
                    document.void_cdr_url = str(links["cdr"]).replace(
                        "hhttp://", "http://"
                    )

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
            process_message = (
                f"Comprobante {series}-{correlative} no encontrado localmente"
            )

    # 3. Guardar log de auditoría
    webhook_log = WebhookLog(
        event_type=event,
        document_id=document_id,
        despatch_id=despatch_id,
        signature=x_haniafacs_signature,
        payload=payload,
        status_processed="processed",
        message=process_message,
        created_at=now_peru(),
    )
    db.add(webhook_log)
    db.commit()

    if sse_payload:
        await _broadcast_sse(sse_payload)

    logger.info(f"Haniafacs Webhook recibido con éxito: [{event}] -> {process_message}")
    return {
        "status": "success",
        "message": process_message,
        "event": event,
    }
