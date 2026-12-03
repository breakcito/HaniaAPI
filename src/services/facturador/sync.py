"""Sincronización de estado de comprobantes desde Haniafacs API."""

import logging
from sqlalchemy.orm import Session

from src.models.document import Document
from src.services.haniafacs_client import haniafacs_client
from src.services.facturador.responses import map_status

logger = logging.getLogger("hania_api.sync")


class FacturadorSyncError(Exception):
    """Error al consultar el estado de un comprobante en Haniafacs."""


async def sync_document_status_from_facturador(
    db: Session,
    doc: Document,
    *,
    raise_on_error: bool = False,
) -> bool:
    """Consulta el estado actual de `doc` en Haniafacs y actualiza el registro local.

    Retorna True si hubo algún cambio en los datos locales del comprobante.
    """
    if not doc.facturador_document_id:
        return False

    res = await haniafacs_client.get_document(doc.facturador_document_id)
    if res.get("error"):
        message = res.get("message", "No se pudo consultar el estado en Haniafacs")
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

    before = (
        doc.status,
        doc.sunat_code,
        doc.sunat_description,
        doc.sunat_notes,
        doc.pdf_url,
        doc.xml_url,
        doc.cdr_url,
    )

    haniafacs_status = data.get("status")
    if haniafacs_status:
        doc.status = map_status(haniafacs_status)

    sunat_info = data.get("sunat") or {}
    sunat_code = data.get("sunat_code") or sunat_info.get("code")
    if sunat_code:
        doc.sunat_code = str(sunat_code)

    sunat_description = data.get("sunat_description") or sunat_info.get("description")
    if sunat_description:
        doc.sunat_description = sunat_description

    sunat_notes = data.get("sunat_notes") or sunat_info.get("notes")
    if sunat_notes:
        doc.sunat_notes = sunat_notes

    links = data.get("links") or {}
    if links.get("pdf"):
        doc.pdf_url = str(links["pdf"]).replace("hhttp://", "http://")
    if links.get("xml"):
        doc.xml_url = str(links["xml"]).replace("hhttp://", "http://")
    if links.get("cdr"):
        doc.cdr_url = str(links["cdr"]).replace("hhttp://", "http://")

    after = (
        doc.status,
        doc.sunat_code,
        doc.sunat_description,
        doc.sunat_notes,
        doc.pdf_url,
        doc.xml_url,
        doc.cdr_url,
    )

    changed = after != before
    if changed:
        db.commit()
        db.refresh(doc)

    return changed
