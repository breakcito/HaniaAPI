"""Endpoints de consulta para logs internos JSONL (solo administradores)."""

from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query

from src.core.deps import get_current_user
from src.core.intern_logger import list_log_dates, query_logs
from src.models.user import User

router = APIRouter(prefix="/intern-logs", tags=["Logs Internos"])


def _require_admin(current_user: User) -> None:
    if (current_user.role or "").upper() != "ADMIN":
        raise HTTPException(
            status_code=403,
            detail="Solo un administrador puede consultar los logs internos del sistema.",
        )


@router.get("/dates")
def get_intern_log_dates(
    current_user: User = Depends(get_current_user),
):
    _require_admin(current_user)
    dates = list_log_dates()
    return {"dates": dates}


@router.get("")
def get_intern_logs(
    date: Optional[str] = Query(None, description="Fecha YYYY-MM-DD"),
    level: Optional[str] = Query(None, description="Nivel: INFO, WARNING, ERROR, DEBUG"),
    channel: Optional[str] = Query(None, description="Canal: http, facturador, documents, despatches, webhooks, sync, sweep"),
    document_number: Optional[str] = Query(None, description="Número de comprobante o guía"),
    search: Optional[str] = Query(None, description="Búsqueda de texto libre"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    current_user: User = Depends(get_current_user),
):
    _require_admin(current_user)
    try:
        return query_logs(
            date=date,
            level=level,
            channel=channel,
            document_number=document_number,
            search=search,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
