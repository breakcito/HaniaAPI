"""Barrido automático de comprobantes y guías estancadas en Hania."""

import logging
import os
from datetime import timedelta

from src.core.database import SessionLocal
from src.core.datetime_peru import now_peru
from src.core.intern_logger import log_intern
from src.models.despatch import Despatch
from src.models.document import Document
from src.services.facturador.sync import (
    sync_despatch_status_from_facturador,
    sync_document_status_from_facturador,
)

logger = logging.getLogger("hania_api.sweep")

STUCK_STATUSES = ("pending", "processing", "sending", "waiting_sunat", "void_pending")


async def sweep_stuck_documents(stuck_minutes: int | None = None) -> int:
    """Sincroniza desde Haniafacs comprobantes y guías estancadas y retorna cuántos cambiaron."""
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

        despatches = (
            db.query(Despatch)
            .filter(
                Despatch.is_active == True,  # noqa: E712
                Despatch.facturador_despatch_id.isnot(None),
                Despatch.status.in_(STUCK_STATUSES),
                Despatch.created_at <= cutoff,
            )
            .order_by(Despatch.created_at.asc())
            .all()
        )

        if not docs and not despatches:
            logger.debug(
                "Barrido sin comprobantes ni guías estancadas (> %d min en %s).",
                stuck_minutes,
                ", ".join(STUCK_STATUSES),
            )
            return 0

        docs_updated = 0
        for doc in docs:
            prev_status = doc.status
            changed = await sync_document_status_from_facturador(db, doc)
            if changed:
                docs_updated += 1
                logger.info(
                    "Comprobante %s (id=%s): %s -> %s",
                    doc.document_number,
                    doc.id,
                    prev_status,
                    doc.status,
                )

        despatches_updated = 0
        for gre in despatches:
            prev_status = gre.status
            changed = await sync_despatch_status_from_facturador(db, gre)
            if changed:
                despatches_updated += 1
                logger.info(
                    "Guía %s (id=%s): %s -> %s",
                    gre.despatch_number,
                    gre.id,
                    prev_status,
                    gre.status,
                )

        total_updated = docs_updated + despatches_updated
        logger.info(
            "Barrido finalizado: %d/%d comprobantes y %d/%d guías actualizadas.",
            docs_updated,
            len(docs),
            despatches_updated,
            len(despatches),
        )
        log_intern(
            level="INFO",
            channel="sweep",
            event="sweep_completed",
            message=(
                f"Barrido finalizado: {docs_updated}/{len(docs)} comprobantes "
                f"y {despatches_updated}/{len(despatches)} guías actualizadas."
            ),
            context={
                "stuck_minutes": stuck_minutes,
                "documents_checked": len(docs),
                "documents_updated": docs_updated,
                "despatches_checked": len(despatches),
                "despatches_updated": despatches_updated,
            },
        )
        return total_updated
    finally:
        db.close()
