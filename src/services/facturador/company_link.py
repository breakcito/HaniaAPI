"""Vinculación entre una empresa de Hania y su empresa emisora en Haniafacs.

Reglas:
- Modo prueba: siempre se emite con la empresa de prueba (SUNAT Beta) de la cuenta Haniafacs
  asociada a la API Key. Haniafacs la crea automáticamente si no existe.
- Modo real: se usa `company.facturador_company_id`. Si está vacío se busca en Haniafacs una
  empresa con el mismo RUC (auto-vinculación). Si no existe, la empresa debe registrarse
  en Haniafacs con sus credenciales SUNAT (ver `register_company`).
"""

from typing import Any, Dict, Optional
from urllib.parse import urlparse
from sqlalchemy.orm import Session
from src.api.webhooks import WEBHOOK_FULL_PATH
from src.core.config import settings
from src.models.company import Company
from src.services.facturador.client import facturador_gateway


class HaniafacsLinkError(Exception):
    """La empresa no puede emitir porque no está registrada/vinculada en Haniafacs."""


def build_webhook_url(raw_url: str) -> Optional[str]:
    """Construye la URL oficial del webhook usando scheme://host + WEBHOOK_FULL_PATH."""
    raw = (raw_url or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}{WEBHOOK_FULL_PATH}"


def _webhook_fields() -> Dict[str, Any]:
    fields: Dict[str, Any] = {}
    webhook_url = build_webhook_url(settings.HANIA_WEBHOOK_URL)
    if webhook_url:
        fields["webhook_url"] = webhook_url
        if settings.WEBHOOK_SECRET:
            fields["webhook_secret"] = settings.WEBHOOK_SECRET
    return fields


async def _ensure_webhook(haniafacs_company: Dict[str, Any]) -> None:
    """Apunta el webhook de la empresa en Haniafacs hacia Hania (si está configurado)."""
    fields = _webhook_fields()
    if fields and haniafacs_company.get("webhook_url") != fields["webhook_url"]:
        await facturador_gateway.update_company(str(haniafacs_company["id"]), fields)


_CACHED_TEST_COMPANY_ID: Optional[str] = None


async def get_test_company_id() -> str:
    """Devuelve (creándola si hace falta) la empresa de prueba SUNAT Beta en Haniafacs."""
    global _CACHED_TEST_COMPANY_ID
    if _CACHED_TEST_COMPANY_ID:
        return _CACHED_TEST_COMPANY_ID

    res = await facturador_gateway.create_test_company()
    if res.get("error") or not res.get("data"):
        raise HaniafacsLinkError(
            f"No se pudo obtener la empresa de prueba en Haniafacs: {res.get('message')}"
        )
    await _ensure_webhook(res["data"])
    _CACHED_TEST_COMPANY_ID = str(res["data"]["id"])
    return _CACHED_TEST_COMPANY_ID


async def find_company_by_ruc(ruc: str) -> Optional[Dict[str, Any]]:
    """Busca en Haniafacs una empresa real (producción) con el RUC dado."""
    res = await facturador_gateway.list_companies()
    if res.get("error"):
        raise HaniafacsLinkError(
            f"No se pudo consultar Haniafacs: {res.get('message')}"
        )
    for item in res.get("data", []):
        if item.get("ruc") == ruc and item.get("is_production"):
            return item
    return None


async def try_auto_link(db: Session, company: Company) -> Optional[str]:
    """Vincula la empresa con Haniafacs por RUC si ya existe allá. No lanza error si no existe."""
    if company.facturador_company_id:
        return company.facturador_company_id
    if not company.is_production:
        company.facturador_company_id = await get_test_company_id()
    else:
        found = await find_company_by_ruc(company.ruc)
        if not found:
            return None
        await _ensure_webhook(found)
        company.facturador_company_id = str(found["id"])
    db.commit()
    return company.facturador_company_id


async def sync_company_to_haniafacs(
    company: Company, haniafacs_company_id: str
) -> None:
    """Sincroniza los datos fiscales y el webhook de la empresa de Hania hacia Haniafacs."""
    est_code = (company.establishment_code or "0000").strip()[:4].zfill(4)
    payload: Dict[str, Any] = {
        "business_name": company.business_name,
        "trademark_name": None,
        "address": company.address,
        "ubigeo": company.ubigeo,
        "department": company.department,
        "province": company.province,
        "district": company.district,
        "establishment_code": est_code,
        **_webhook_fields(),
    }
    await facturador_gateway.update_company(str(haniafacs_company_id), payload)


async def resolve_haniafacs_company_id(
    db: Session, company: Company, is_test_mode: bool
) -> str:
    """Determina con qué empresa de Haniafacs se debe emitir el comprobante/guía."""
    if is_test_mode:
        if not company.is_production and company.facturador_company_id:
            haniafacs_id = company.facturador_company_id
        else:
            haniafacs_id = await get_test_company_id()
            if not company.is_production and not company.facturador_company_id:
                company.facturador_company_id = haniafacs_id
                db.commit()
    else:
        haniafacs_id = await try_auto_link(db, company)
        if not haniafacs_id:
            raise HaniafacsLinkError(
                f"La empresa {company.business_name} (RUC {company.ruc}) aún no está habilitada para facturar. "
                "Regístrela en el facturador desde Empresas → 'Habilitar facturación' con su usuario SOL y certificado digital."
            )

    await sync_company_to_haniafacs(company, haniafacs_id)
    return haniafacs_id


async def register_company(
    db: Session,
    company: Company,
    sol_user: str,
    sol_pass: str,
    certificate_pass: str,
    certificate: bytes,
    certificate_filename: str,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
) -> Dict[str, Any]:
    """Registra la empresa en Haniafacs con sus credenciales SUNAT y guarda el vínculo."""
    data = {
        "ruc": company.ruc,
        "business_name": company.business_name,
        "address": company.address,
        "ubigeo": company.ubigeo,
        "department": company.department,
        "province": company.province,
        "district": company.district,
        "establishment_code": company.establishment_code or "0000",
        "sol_user": sol_user,
        "sol_pass": sol_pass,
        "certificate_pass": certificate_pass,
        "client_id": client_id,
        "client_secret": client_secret,
        "is_production": company.is_production,
        **_webhook_fields(),
    }
    res = await facturador_gateway.create_company_with_certificate(
        data, certificate, certificate_filename
    )
    if res.get("error"):
        return res

    company.facturador_company_id = str(res["data"]["id"])
    company.sol_user = sol_user
    db.commit()
    return res
