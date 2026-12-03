"""CLI para sincronizar comprobantes estancados en pending/sending/processing desde Haniafacs.

Uso:
    python -m src.cli.sync_documents
"""

import asyncio
import logging
import sys

from src.services.haniafacs_client import haniafacs_client
from src.services.facturador.sweep import sweep_stuck_documents

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


async def run_sync() -> None:
    try:
        await sweep_stuck_documents()
    finally:
        if haniafacs_client._client is not None and not haniafacs_client._client.is_closed:
            await haniafacs_client._client.aclose()


def main() -> int:
    asyncio.run(run_sync())
    return 0


if __name__ == "__main__":
    sys.exit(main())
