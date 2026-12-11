"""Sincronización de estado de comprobantes y guías desde Haniafacs API."""

import logging
from typing import Any, Dict, Tuple
from sqlalchemy.orm import Session

from src.core.datetime_peru import now_peru
from src.core.intern_logger import log_intern
from src.models.applied_advance import AppliedAdvance
from src.models.despatch import Despatch
from src.models.document import Document
from src.services.facturador.responses import clean_file_url, map_status
from src.services.haniafacs_client import haniafacs_client

logger = logging.getLogger("hania_api.sync")


class FacturadorSyncError(Exception):
    """Error al consultar el estado de un comprobante o guía en Haniafacs."""


def reverse_applied_advances_for_document(db: Session, document_id: int) -> int:
    """Revierte de forma idempotente los anticipos aplicados a un comprobante anulado."""
    prior_advances = (
        db.query(AppliedAdvance)
        .filter(
            AppliedAdvance.document_id == document_id,
            AppliedAdvance.is_reversed == False,  # noqa: E712
        )
        .all()
    )
    reversed_count = 0
    for adv in prior_advances:
        if adv.advance_document_id:
            orig_adv = (
                db.query(Document)
                .filter(Document.id == adv.advance_document_id)
                .first()
            )
            if orig_adv:
                orig_adv.advance_balance = orig_adv.advance_balance + adv.amount
        adv.is_reversed = True
        reversed_count += 1
    return reversed_count


def _snapshot_fields(record: Document | Despatch) -> Tuple[Any, ...]:
    return (
        record.status,
        record.sunat_code,
        record.sunat_description,
        record.sunat_notes,
        record.pdf_url,
        record.xml_url,
        record.cdr_url,
    )


def _apply_remote_data(
    record: Document | Despatch,
    data: Dict[str, Any],
    *,
    prev_status: str | None = None,
) -> None:
    haniafacs_status = data.get("status")
    if haniafacs_status:
        record.status = map_status(haniafacs_status)

    sunat_info = data.get("sunat") or {}
    sunat_code = data.get("sunat_code")
    if sunat_code is None:
        sunat_code = sunat_info.get("code")
    if sunat_code is not None and str(sunat_code).strip() != "":
        record.sunat_code = str(sunat_code)

    sunat_description = data.get("sunat_description") or sunat_info.get("description")
    # Si estaba en void_pending y Haniafacs lo revirtió a accepted, priorizar motivo de rechazo de baja
    if prev_status == "void_pending" and record.status == "accepted":
        void_desc = data.get("void_sunat_description")
        if void_desc:
            sunat_description = void_desc
        elif not sunat_description:
            sunat_description = "Anulación rechazada por SUNAT"
    if sunat_description:
        record.sunat_description = sunat_description

    sunat_notes = data.get("sunat_notes") or sunat_info.get("notes")
    if sunat_notes:
        record.sunat_notes = sunat_notes

    links = data.get("links") or {}
    if links.get("pdf"):
        record.pdf_url = clean_file_url(links["pdf"])
    if links.get("xml"):
        record.xml_url = clean_file_url(links["xml"])
    if links.get("cdr"):
        record.cdr_url = clean_file_url(links["cdr"])
    if isinstance(record, Document) and record.status == "voided":
        if links.get("void_xml"):
            record.void_xml_url = clean_file_url(links["void_xml"])
        if links.get("void_cdr"):
            record.void_cdr_url = clean_file_url(links["void_cdr"])

    if record.status == "voided" and record.voided_at is None:
        record.voided_at = now_peru()


async def sync_document_status_from_facturador(
    db: Session,
    doc: Document,
    *,
    raise_on_error: bool = False,
) -> bool:
    """Consulta el estado actual de `doc` en Haniafacs y actualiza el registro local."""
    if not doc.facturador_document_id:
        return False

    res = await haniafacs_client.get_document(doc.facturador_document_id)
    if res.get("error"):
        message = res.get("message", "No se pudo consultar el estado en Haniafacs")
        log_intern(
            level="WARNING",
            channel="sync",
            event="sync_document_error",
            message=f"Error sincronizando comprobante {doc.document_number}: {message}",
            company_id=doc.company_id,
            document_number=doc.document_number,
            status_code=res.get("status_code"),
            context={"document_id": doc.id, "facturador_id": doc.facturador_document_id},
        )
        if raise_on_error:
            raise FacturadorSyncError(message)
        logger.warning(
            "Error sincronizando comprobante %s (id=%s): %s",
            doc.document_number,
            doc.id,
            message,
        )
        return False

    data = res.get("data") or {}
    if not data:
        return False

    prev_status = doc.status
    before = _snapshot_fields(doc)
    _apply_remote_data(doc, data, prev_status=prev_status)
    if doc.status == "voided" and prev_status != "voided":
        reverse_applied_advances_for_document(db, doc.id)

    after = _snapshot_fields(doc)
    changed = after != before
    if changed:
        db.commit()
        db.refresh(doc)
        log_intern(
            level="INFO",
            channel="sync",
            event="sync_document_updated",
            message=f"Comprobante {doc.document_number}: {prev_status} -> {doc.status}",
            company_id=doc.company_id,
            document_number=doc.document_number,
            context={
                "document_id": doc.id,
                "prev_status": prev_status,
                "new_status": doc.status,
                "sunat_code": doc.sunat_code,
            },
        )

    return changed


async def sync_despatch_status_from_facturador(
    db: Session,
    gre: Despatch,
    *,
    raise_on_error: bool = False,
) -> bool:
    """Consulta el estado actual de `gre` en Haniafacs y actualiza el registro local."""
    if not gre.facturador_despatch_id:
        return False

    res = await haniafacs_client.get_despatch(gre.facturador_despatch_id)
    if res.get("error"):
        message = res.get("message", "No se pudo consultar el estado en Haniafacs")
        log_intern(
            level="WARNING",
            channel="sync",
            event="sync_despatch_error",
            message=f"Error sincronizando guía {gre.despatch_number}: {message}",
            company_id=gre.company_id,
            document_number=gre.despatch_number,
            status_code=res.get("status_code"),
            context={"despatch_id": gre.id, "facturador_id": gre.facturador_despatch_id},
        )
        if raise_on_error:
            raise FacturadorSyncError(message)
        logger.warning(
            "Error sincronizando guía %s (id=%s): %s",
            gre.despatch_number,
            gre.id,
            message,
        )
        return False

    data = res.get("data") or {}
    if not data:
        return False

    prev_status = gre.status
    before = _snapshot_fields(gre)
    _apply_remote_data(gre, data, prev_status=prev_status)

    after = _snapshot_fields(gre)
    changed = after != before
    if changed:
        db.commit()
        db.refresh(gre)
        log_intern(
            level="INFO",
            channel="sync",
            event="sync_despatch_updated",
            message=f"Guía {gre.despatch_number}: {prev_status} -> {gre.status}",
            company_id=gre.company_id,
            document_number=gre.despatch_number,
            context={
                "despatch_id": gre.id,
                "prev_status": prev_status,
                "new_status": gre.status,
                "sunat_code": gre.sunat_code,
            },
        )

    return changed
