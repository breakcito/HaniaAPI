"""CLI para sincronizar comprobantes estancados en pending/sending/processing desde Haniafacs.

Uso:
    python -m src.cli.sync_documents
"""

import asyncio
import logging
import os
import sys
from datetime import timedelta

from src.core.database import SessionLocal
from src.core.datetime_peru import now_peru
from src.models.document import Document
from src.services.haniafacs_client import haniafacs_client
from src.services.facturador.sync import sync_document_status_from_facturador

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("hania_api.cli.sync_documents")

STUCK_STATUSES = ("pending", "sending", "processing")


async def run_sync() -> None:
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
            logger.info(
                "Sin comprobantes estancados (> %d min en %s).",
                stuck_minutes,
                ", ".join(STUCK_STATUSES),
            )
            return

        logger.info("Encontrados %d comprobantes para sincronizar.", len(docs))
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
            else:
                logger.info(
                    "Comprobante %s (id=%s): sin cambios (%s)",
                    doc.document_number,
                    doc.id,
                    doc.status,
                )

        logger.info(
            "Barrido finalizado: %d/%d comprobantes actualizados.",
            updated_count,
            len(docs),
        )
    finally:
        db.close()
        if haniafacs_client._client is not None and not haniafacs_client._client.is_closed:
            await haniafacs_client._client.aclose()


def main() -> int:
    asyncio.run(run_sync())
    return 0


if __name__ == "__main__":
    sys.exit(main())
