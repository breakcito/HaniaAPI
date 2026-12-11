import sys
from pathlib import Path

# Asegurar que el directorio raíz del proyecto esté siempre en sys.path
# Compatible con `fastapi dev src/main.py`, `fastapi run`, `uvicorn`, etc.
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import asyncio
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from urllib.parse import urlparse
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger().setLevel(logging.INFO)

from src.core.config import settings
from src.core.intern_logger import bind_log_context, log_intern, reset_log_context
from src.core.security import decode_access_token
from src.api.auth import router as auth_router
from src.api.companies import router as companies_router
from src.api.documents import router as documents_router
from src.api.despatches import router as despatches_router
from src.api.services import router as services_router
from src.api.clients import router as clients_router
from src.api.products import router as products_router
from src.api.dashboard import router as dashboard_router
from src.api.banks import router as banks_router
from src.api.series import router as series_router
from src.api.catalogs import router as catalogs_router
from src.api.webhooks import (
    router as webhooks_router,
    close_all_sse_streams,
    WEBHOOK_FULL_PATH,
)
from src.api.reports import router as reports_router
from src.api.employees import router as employees_router
from src.api.vehicles import router as vehicles_router
from src.api.purchases import router as purchases_router
from src.api.establishments import router as establishments_router
from src.api.recipients import router as recipients_router
from src.api.mills import router as mills_router
from src.api.carriers import router as carriers_router
from src.api.settings import router as settings_router
from src.api.intern_logs import router as intern_logs_router
from src.services.facturador.client import facturador_gateway
from src.services.facturador.sweep import sweep_stuck_documents

logger = logging.getLogger("hania_api")


async def _document_sweep_loop(interval_seconds: int) -> None:
    """Ejecuta periódicamente el barrido de comprobantes y guías estancadas sin bloquear la app."""
    while True:
        try:
            await asyncio.sleep(interval_seconds)
            await sweep_stuck_documents()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error inesperado en el barrido automático de comprobantes.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Iniciando aplicación Hania API...")
    if settings.HANIA_WEBHOOK_URL:
        parsed = urlparse(settings.HANIA_WEBHOOK_URL.strip())
        parsed_path = parsed.path.rstrip("/")
        if parsed_path and parsed_path != WEBHOOK_FULL_PATH:
            logger.warning(
                "HANIA_WEBHOOK_URL incluye path '%s' distinto al receptor '%s'; "
                "se normalizará automáticamente usando el host + '%s'.",
                parsed_path,
                WEBHOOK_FULL_PATH,
                WEBHOOK_FULL_PATH,
            )

    interval_seconds = max(10, int(os.getenv("SYNC_INTERVAL_SECONDS", "60")))
    sweep_task = asyncio.create_task(_document_sweep_loop(interval_seconds))
    logger.info(
        "Barrido automático de comprobantes activo cada %d segundos.",
        interval_seconds,
    )
    try:
        yield
    finally:
        sweep_task.cancel()
        try:
            await sweep_task
        except asyncio.CancelledError:
            pass
        close_all_sse_streams()
        await facturador_gateway.close()
        logger.info("Finalizando Hania API...")


app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="API empresarial para Corporación de Servicios Cupper & Hannia E.I.R.L - Sistema Multiempresa y Facturador SUNAT",
    lifespan=lifespan,
)


def _cors_headers(request: Request) -> dict:
    origin = request.headers.get("origin") or "*"
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Credentials": "true",
        "Access-Control-Allow-Methods": "*",
        "Access-Control-Allow-Headers": "*",
    }


def _extract_user_id_from_request(request: Request) -> int | None:
    auth_header = request.headers.get("authorization") or ""
    if not auth_header.lower().startswith("bearer "):
        return None
    token = auth_header[7:].strip()
    if not token:
        return None
    sub = decode_access_token(token)
    if sub and str(sub).isdigit():
        return int(sub)
    return None


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    messages = []
    for err in exc.errors():
        loc = [str(x) for x in err.get("loc", []) if x not in ("body", "query", "path")]
        field = ".".join(loc) if loc else "campo"
        msg = err.get("msg", "valor inválido")
        messages.append(f"{field}: {msg}")
    detail = " | ".join(messages) if messages else "Los datos enviados no son válidos."
    log_intern(
        level="WARNING",
        channel="http",
        event="validation_error",
        message=f"422 en {request.method} {request.url.path}: {detail}",
        request_id=getattr(request.state, "request_id", None),
        user_id=_extract_user_id_from_request(request),
        status_code=422,
        context={"method": request.method, "path": request.url.path, "errors": exc.errors()},
    )
    return JSONResponse(status_code=422, content={"detail": detail}, headers=_cors_headers(request))


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception(f"Error no controlado en {request.method} {request.url.path}: {exc}")
    log_intern(
        level="ERROR",
        channel="http",
        event="unhandled_exception",
        message=f"500 en {request.method} {request.url.path}: {exc}",
        request_id=getattr(request.state, "request_id", None),
        user_id=_extract_user_id_from_request(request),
        status_code=500,
        context={"method": request.method, "path": request.url.path, "error": repr(exc)},
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "Error interno al procesar la solicitud. Intente nuevamente."},
        headers=_cors_headers(request),
    )


@app.middleware("http")
async def http_intern_logging_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/intern-logs") or path == "/api/webhooks/stream":
        return await call_next(request)

    request_id = (request.headers.get("x-request-id") or "").strip() or uuid.uuid4().hex[:12]
    user_id = _extract_user_id_from_request(request)
    request.state.request_id = request_id
    tokens = bind_log_context(request_id=request_id, user_id=user_id)
    start_ts = time.perf_counter()

    try:
        response = await call_next(request)
        duration_ms = (time.perf_counter() - start_ts) * 1000.0
        status_code = response.status_code
        level = "ERROR" if status_code >= 500 else "WARNING" if status_code >= 400 else "INFO"
        log_intern(
            level=level,
            channel="http",
            event="http_request",
            message=f"{request.method} {path} -> {status_code}",
            request_id=request_id,
            user_id=user_id,
            status_code=status_code,
            duration_ms=duration_ms,
            context={
                "method": request.method,
                "path": path,
                "query": str(request.url.query) if request.url.query else None,
                "client": request.client.host if request.client else None,
            },
        )
        response.headers["X-Request-ID"] = request_id
        return response
    except Exception as exc:
        duration_ms = (time.perf_counter() - start_ts) * 1000.0
        log_intern(
            level="ERROR",
            channel="http",
            event="http_request_exception",
            message=f"{request.method} {path} exception: {exc}",
            request_id=request_id,
            user_id=user_id,
            status_code=500,
            duration_ms=duration_ms,
            context={"method": request.method, "path": path, "error": repr(exc)},
        )
        raise
    finally:
        reset_log_context(tokens)


# CORS completamente permisivo (deshabilita bloqueos CORS en cualquier origen, incluso en errores)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=".*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

# Rutas bajo el prefijo /api
app.include_router(auth_router, prefix="/api")
app.include_router(companies_router, prefix="/api")
app.include_router(documents_router, prefix="/api")
app.include_router(despatches_router, prefix="/api")
app.include_router(services_router, prefix="/api")
app.include_router(clients_router, prefix="/api")
app.include_router(products_router, prefix="/api")
app.include_router(dashboard_router, prefix="/api")
app.include_router(banks_router, prefix="/api")
app.include_router(series_router, prefix="/api")
app.include_router(catalogs_router, prefix="/api")
app.include_router(webhooks_router, prefix="/api")
app.include_router(reports_router, prefix="/api")
app.include_router(employees_router, prefix="/api")
app.include_router(vehicles_router, prefix="/api")
app.include_router(purchases_router, prefix="/api")
app.include_router(establishments_router, prefix="/api")
app.include_router(recipients_router, prefix="/api")
app.include_router(mills_router, prefix="/api")
app.include_router(carriers_router, prefix="/api")
app.include_router(settings_router, prefix="/api")
app.include_router(intern_logs_router, prefix="/api")


@app.get("/health")
@app.get("/api/health")
def health_check():
    return {
        "status": "ok",
        "service": settings.PROJECT_NAME,
        "company": settings.DEFAULT_COMPANY_NAME,
        "ruc": settings.DEFAULT_COMPANY_RUC,
    }
