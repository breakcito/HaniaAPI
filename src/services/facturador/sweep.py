"""Barrido automático de comprobantes estancados en Hania."""

import logging
import os
from datetime import timedelta

from src.core.database import SessionLocal
from src.core.datetime_peru import now_peru
from src.models.document import Document
from src.services.facturador.sync import sync_document_status_from_facturador

logger = logging.getLogger("hania_api.sweep")

STUCK_STATUSES = ("pending", "sending", "processing")


async def sweep_stuck_documents(stuck_minutes: int | None = None) -> int:
    """Sincroniza desde Haniafacs los comprobantes estancados y retorna cuántos cambiaron."""
    if stuck_minutes is None:
        stuck_minutes = max(0, int(os.getenv("SYNC_STUCK_MINUTES", "3")))

    cutoff = now_peru() - timedelta(minutes=stuck_minutes)
    db = SessionLocal()
    try:
        docs = (
            db.query(Document)
            .filter(
                Document.is_active == True,  # noqa: E712
                Document.facturador_document_id.isnot(None),
                Document.status.in_(STUCK_STATUSES),
                Document.created_at <= cutoff,
            )
            .order_by(Document.created_at.asc())
            .all()
        )

        if not docs:
            logger.debug(
                "Barrido sin comprobantes estancados (> %d min en %s).",
                stuck_minutes,
                ", ".join(STUCK_STATUSES),
            )
            return 0

        updated_count = 0
        for doc in docs:
            prev_status = doc.status
            changed = await sync_document_status_from_facturador(db, doc)
            if changed:
                updated_count += 1
                logger.info(
                    "Comprobante %s (id=%s): %s -> %s",
                    doc.document_number,
                    doc.id,
                    prev_status,
                    doc.status,
                )

        logger.info(
            "Barrido finalizado: %d/%d comprobantes actualizados.",
            updated_count,
            len(docs),
        )
        return updated_count
    finally:
        db.close()
