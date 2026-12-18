from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from src.core.database import get_db
from src.core.deps import get_current_user
from src.core.intern_logger import log_intern
from src.models.company import Company
from src.models.user import User
from src.services.facturador.company_link import (
    HaniafacsLinkError,
    resolve_haniafacs_company_id,
)
from src.services.haniafacs_client import haniafacs_client
from src.services.facturador.responses import sanitize_error_text

router = APIRouter(prefix="/services", tags=["Servicios Auxiliares SUNAT / RENIEC"])


class ReceivedInvoiceLookupRequest(BaseModel):
    company_id: int
    supplier_ruc: str
    type_code: str = "01"
    series: str
    correlative: str
    issue_date: Optional[str] = None
    strategy: str = "auto"


class ParseInvoiceXmlRequest(BaseModel):
    content: str
    is_base64: bool = True


def _extract_error_detail(result: Dict[str, Any], fallback: str) -> str:
    raw_errors = result.get("errors")
    if raw_errors:
        detail = sanitize_error_text(raw_errors, "")
        if detail:
            return detail
    return sanitize_error_text(result.get("message"), fallback)

@router.get("/ruc/{number}")
async def lookup_ruc(
    number: str,
    current_user: User = Depends(get_current_user),
):
    number = number.strip()
    if len(number) != 11 or not number.isdigit():
        raise HTTPException(status_code=400, detail="El RUC debe tener exactamente 11 dígitos numéricos")

    result = await haniafacs_client.get_ruc_data(number)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400),
            detail=sanitize_error_text(result.get("message"), "No se pudo consultar el RUC en SUNAT"),
        )
    return result

@router.get("/dni/{number}")
async def lookup_dni(
    number: str,
    current_user: User = Depends(get_current_user),
):
    number = number.strip()
    if len(number) != 8 or not number.isdigit():
        raise HTTPException(status_code=400, detail="El DNI debe tener exactamente 8 dígitos numéricos")

    result = await haniafacs_client.get_dni_data(number)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400),
            detail=sanitize_error_text(result.get("message"), "No se pudo consultar el DNI en RENIEC"),
        )
    return result

@router.get("/exchange-rate")
async def get_exchange_rate(
    date: str | None = None,
    source: str = "sunat",
    current_user: User = Depends(get_current_user),
):
    result = await haniafacs_client.get_exchange_rate(date=date, source=source)
    if result.get("error"):
        return {
            "status": "success",
            "data": {
                "moneda": "USD",
                "currency": "USD",
                "fecha": date or "hoy",
                "date": date or "hoy",
                "compra": 3.745,
                "venta": 3.755,
                "buy_rate": 3.745,
                "sell_rate": 3.755,
                "origen": source.upper(),
                "source": source.upper(),
            }
        }
    if "data" in result and isinstance(result["data"], dict):
        d = result["data"]
        try:
            buy = d.get("buy_rate") if d.get("buy_rate") is not None else d.get("compra", 3.745)
            sell = d.get("sell_rate") if d.get("sell_rate") is not None else d.get("venta", 3.755)
            d["buy_rate"] = float(buy) if buy is not None else 3.745
            d["sell_rate"] = float(sell) if sell is not None else 3.755
            d["compra"] = d["buy_rate"]
            d["venta"] = d["sell_rate"]
        except (ValueError, TypeError):
            d["buy_rate"] = 3.745
            d["sell_rate"] = 3.755
    return result


@router.post("/received-invoice")
async def lookup_received_invoice(
    payload: ReceivedInvoiceLookupRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company = db.query(Company).filter(Company.id == payload.company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")

    supplier_ruc = payload.supplier_ruc.strip()
    if len(supplier_ruc) != 11 or not supplier_ruc.isdigit():
        raise HTTPException(
            status_code=400,
            detail="El RUC del proveedor debe tener exactamente 11 dígitos numéricos",
        )

    series = payload.series.strip().upper()
    correlative = str(payload.correlative).strip()
    if not series or not correlative:
        raise HTTPException(
            status_code=400,
            detail="La serie y el correlativo son obligatorios",
        )

    used_cached_link = bool(company.facturador_company_id)
    if used_cached_link:
        haniafacs_company_id = str(company.facturador_company_id).strip()
    else:
        try:
            haniafacs_company_id = await resolve_haniafacs_company_id(db, company, False)
        except HaniafacsLinkError as exc:
            log_intern(
                level="WARNING",
                channel="services",
                event="received_invoice_company_link_error",
                message=str(exc),
                user_id=current_user.id,
                company_id=company.id,
            )
            raise HTTPException(status_code=400, detail=str(exc))

    type_code = (payload.type_code or "01").strip()
    strategy = (payload.strategy or "auto").strip()
    doc_num = (
        f"{series}-{correlative.zfill(8)}"
        if correlative.isdigit()
        else f"{series}-{correlative}"
    )

    upstream_payload: Dict[str, Any] = {
        "company_id": haniafacs_company_id,
        "supplier_ruc": supplier_ruc,
        "type_code": type_code,
        "series": series,
        "correlative": correlative,
        "strategy": strategy,
    }
    if payload.issue_date and payload.issue_date.strip():
        upstream_payload["issue_date"] = payload.issue_date.strip()

    result = await haniafacs_client.lookup_received_invoice(upstream_payload)
    if used_cached_link and result.get("error") and result.get("status_code") == 404:
        raw_data = result.get("raw") if isinstance(result.get("raw"), dict) else {}
        err_code = str(raw_data.get("error_code") or "").lower()
        err_msg = str(result.get("message") or "").lower()
        if err_code != "not_found" and (
            err_code == "company_not_found"
            or "empresa" in err_msg
            or "company" in err_msg
        ):
            try:
                resolved_id = await resolve_haniafacs_company_id(db, company, False)
            except HaniafacsLinkError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            if resolved_id != haniafacs_company_id:
                haniafacs_company_id = resolved_id
                upstream_payload["company_id"] = resolved_id
                result = await haniafacs_client.lookup_received_invoice(upstream_payload)
    if result.get("error"):
        raw_status = result.get("status_code")
        upstream_status = (
            raw_status if isinstance(raw_status, int) and raw_status >= 400 else 502
        )
        detail = _extract_error_detail(
            result, "No se pudo consultar el comprobante recibido en SUNAT"
        )
        log_intern(
            level="ERROR" if upstream_status >= 500 else "WARNING",
            channel="services",
            event="received_invoice_lookup_error",
            message=detail,
            user_id=current_user.id,
            company_id=company.id,
            document_number=doc_num,
            status_code=upstream_status,
            context={
                "supplier_ruc": supplier_ruc,
                "type_code": type_code,
                "strategy": strategy,
                "haniafacs_company_id": haniafacs_company_id,
            },
        )
        raise HTTPException(status_code=upstream_status, detail=detail)

    log_intern(
        level="INFO",
        channel="services",
        event="received_invoice_lookup_ok",
        message=f"Comprobante recibido {doc_num} consultado",
        user_id=current_user.id,
        company_id=company.id,
        document_number=doc_num,
        status_code=200,
        context={
            "supplier_ruc": supplier_ruc,
            "type_code": type_code,
            "strategy": strategy,
            "haniafacs_company_id": haniafacs_company_id,
        },
    )
    return result


@router.post("/parse-invoice-xml")
async def parse_invoice_xml(
    payload: ParseInvoiceXmlRequest,
    current_user: User = Depends(get_current_user),
):
    content = payload.content.strip()
    if not content:
        raise HTTPException(
            status_code=400, detail="El contenido XML es obligatorio"
        )

    result = await haniafacs_client.parse_invoice_xml(
        {"content": content, "is_base64": payload.is_base64}
    )
    if result.get("error"):
        raw_status = result.get("status_code")
        upstream_status = (
            raw_status if isinstance(raw_status, int) and raw_status >= 400 else 502
        )
        detail = _extract_error_detail(
            result, "No se pudo parsear el XML del comprobante"
        )
        log_intern(
            level="ERROR" if upstream_status >= 500 else "WARNING",
            channel="services",
            event="parse_invoice_xml_error",
            message=detail,
            user_id=current_user.id,
            status_code=upstream_status,
            context={
                "is_base64": payload.is_base64,
                "content_length": len(content),
            },
        )
        raise HTTPException(status_code=upstream_status, detail=detail)

    log_intern(
        level="INFO",
        channel="services",
        event="parse_invoice_xml_ok",
        message="XML de comprobante parseado correctamente",
        user_id=current_user.id,
        status_code=200,
        context={
            "is_base64": payload.is_base64,
            "content_length": len(content),
        },
    )
    return result
