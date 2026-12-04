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
from src.services.system_settings import (
    get_effective_webhook_url,
    get_effective_webhook_secret,
    get_effective_email_flags,
)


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


def _webhook_fields(fallback_base_url: Optional[str] = None) -> Dict[str, Any]:
    fields: Dict[str, Any] = {}
    raw_url = get_effective_webhook_url(fallback_base_url=fallback_base_url)
    webhook_url = build_webhook_url(raw_url) or (raw_url if raw_url.startswith("http") else None)
    if webhook_url:
        fields["webhook_url"] = webhook_url
    secret = get_effective_webhook_secret()
    if secret:
        fields["webhook_secret"] = secret
    return fields


def _global_email_fields() -> Dict[str, bool]:
    return get_effective_email_flags()


async def _ensure_webhook(
    haniafacs_company: Dict[str, Any],
    fallback_base_url: Optional[str] = None,
) -> None:
    """Apunta el webhook de la empresa en Haniafacs hacia Hania (si está configurado)."""
    fields = _webhook_fields(fallback_base_url)
    if fields.get("webhook_url") and haniafacs_company.get("webhook_url") != fields["webhook_url"]:
        await facturador_gateway.update_company(str(haniafacs_company["id"]), fields)


_CACHED_TEST_COMPANY_ID: Optional[str] = None


def reset_test_company_cache() -> None:
    global _CACHED_TEST_COMPANY_ID
    _CACHED_TEST_COMPANY_ID = None


async def get_test_company_id(
    fallback_base_url: Optional[str] = None, force_refresh: bool = False
) -> str:
    """Devuelve (creándola si hace falta) la empresa de prueba SUNAT Beta en Haniafacs."""
    global _CACHED_TEST_COMPANY_ID
    if _CACHED_TEST_COMPANY_ID and not force_refresh:
        return _CACHED_TEST_COMPANY_ID

    res = await facturador_gateway.create_test_company()
    if res.get("error") or not res.get("data"):
        raise HaniafacsLinkError(
            f"No se pudo obtener la empresa de prueba en Haniafacs: {res.get('message')}"
        )
    await _ensure_webhook(res["data"], fallback_base_url=fallback_base_url)
    _CACHED_TEST_COMPANY_ID = str(res["data"]["id"])
    return _CACHED_TEST_COMPANY_ID


def _matches_remote_company(company: Company, remote: Dict[str, Any]) -> bool:
    """Verifica que la empresa remota en Haniafacs corresponda realmente al mismo RUC y entorno."""
    if not remote:
        return False
    remote_ruc = str(remote.get("ruc") or "").strip()
    remote_is_prod = bool(remote.get("is_production"))
    return remote_ruc == str(company.ruc).strip() and remote_is_prod == bool(
        company.is_production
    )


def is_remote_company_configured(remote: Optional[Dict[str, Any]]) -> bool:
    """Indica si la empresa en Haniafacs tiene todas las credenciales obligatorias completas."""
    if not remote:
        return False
    if remote.get("is_credentials_complete") is not None:
        return bool(remote["is_credentials_complete"])
    has_cert_and_user = bool(str(remote.get("certificate_path") or "").strip()) and bool(
        str(remote.get("sol_user") or "").strip()
    )
    if not has_cert_and_user:
        return False
    if "sol_pass" in remote and not str(remote.get("sol_pass") or "").strip():
        return False
    if "certificate_pass" in remote and not str(remote.get("certificate_pass") or "").strip():
        return False
    return True


async def fetch_remote_companies_map() -> Optional[Dict[str, Dict[str, Any]]]:
    """Obtiene el mapa {id: company} desde Haniafacs. Retorna None si Haniafacs no responde."""
    res = await facturador_gateway.list_companies()
    if res.get("error") or not isinstance(res.get("data"), list):
        return None
    return {str(item["id"]): item for item in res["data"] if item.get("id")}


async def find_company_by_ruc(
    ruc: str, only_production: bool = True
) -> Optional[Dict[str, Any]]:
    """Busca en Haniafacs una empresa con el RUC dado."""
    res = await facturador_gateway.list_companies()
    if res.get("error"):
        raise HaniafacsLinkError(
            f"No se pudo consultar Haniafacs: {res.get('message')}"
        )
    for item in res.get("data", []):
        if item.get("ruc") == ruc and (
            not only_production or item.get("is_production")
        ):
            return item
    return None


async def try_auto_link(
    db: Session,
    company: Company,
    fallback_base_url: Optional[str] = None,
) -> Optional[str]:
    """Vincula la empresa con Haniafacs por RUC si ya existe allá. No lanza error si no existe."""
    force_refresh = False
    if company.facturador_company_id:
        remote_res = await facturador_gateway.get_company(company.facturador_company_id)
        if not remote_res.get("error") and _matches_remote_company(
            company, remote_res.get("data") or {}
        ):
            return company.facturador_company_id
        # El vínculo guardado no corresponde o ya no existe en Haniafacs: limpiarlo y reintentar
        company.facturador_company_id = None
        force_refresh = True
    if not company.is_production:
        company.facturador_company_id = await get_test_company_id(
            fallback_base_url=fallback_base_url, force_refresh=force_refresh
        )
    else:
        found = await find_company_by_ruc(company.ruc, only_production=True)
        if not found:
            db.commit()
            return None
        await _ensure_webhook(found, fallback_base_url=fallback_base_url)
        company.facturador_company_id = str(found["id"])
    db.commit()
    return company.facturador_company_id


async def ensure_company_in_haniafacs(
    db: Session,
    company: Company,
    fallback_base_url: Optional[str] = None,
) -> Optional[str]:
    """Garantiza que la empresa exista en Haniafacs (vinculándola o creándola automáticamente)."""
    linked_id = await try_auto_link(db, company, fallback_base_url=fallback_base_url)
    if linked_id:
        return linked_id

    if not company.is_production:
        return None

    est_code = (company.establishment_code or "0000").strip()[:4].zfill(4)
    payload: Dict[str, Any] = {
        "ruc": company.ruc,
        "business_name": company.business_name,
        "address": company.address,
        "ubigeo": company.ubigeo,
        "department": company.department,
        "province": company.province,
        "district": company.district,
        "establishment_code": est_code,
        "is_production": company.is_production,
        **_webhook_fields(fallback_base_url),
        **_global_email_fields(),
    }
    res = await facturador_gateway.create_company(payload)
    if not res.get("error") and isinstance(res.get("data"), dict) and res["data"].get("id"):
        company.facturador_company_id = str(res["data"]["id"])
        db.commit()
        return company.facturador_company_id
    return None


async def sync_company_to_haniafacs(
    company: Company,
    haniafacs_company_id: str,
    fallback_base_url: Optional[str] = None,
    extra_fields: Optional[Dict[str, Any]] = None,
    preserve_existing_webhook: bool = True,
) -> None:
    """Sincroniza los datos fiscales (y opcionalmente webhook/ajustes) de la empresa hacia Haniafacs."""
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
    }
    if not preserve_existing_webhook:
        payload.update(_webhook_fields(fallback_base_url))
    else:
        remote_res = await facturador_gateway.get_company(str(haniafacs_company_id))
        remote_data = remote_res.get("data") if not remote_res.get("error") else None
        if not remote_data or not remote_data.get("webhook_url"):
            payload.update(_webhook_fields(fallback_base_url))

    if extra_fields:
        payload.update(extra_fields)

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
    sol_user: Optional[str] = None,
    sol_pass: Optional[str] = None,
    certificate_pass: Optional[str] = None,
    certificate: Optional[bytes] = None,
    certificate_filename: Optional[str] = None,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    fallback_base_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Registra o actualiza (incluso parcialmente) las credenciales SUNAT de la empresa en Haniafacs."""
    est_code = (company.establishment_code or "0000").strip()[:4].zfill(4)
    base_data: Dict[str, Any] = {
        "business_name": company.business_name,
        "address": company.address,
        "ubigeo": company.ubigeo,
        "department": company.department,
        "province": company.province,
        "district": company.district,
        "establishment_code": est_code,
        "is_production": company.is_production,
    }
    if sol_user:
        base_data["sol_user"] = sol_user
    if sol_pass:
        base_data["sol_pass"] = sol_pass
    if certificate_pass:
        base_data["certificate_pass"] = certificate_pass
    if client_id is not None:
        base_data["client_id"] = client_id or None
    if client_secret:
        base_data["client_secret"] = client_secret

    existing_id: Optional[str] = None
    existing_remote: Optional[Dict[str, Any]] = None
    if company.facturador_company_id:
        remote_res = await facturador_gateway.get_company(company.facturador_company_id)
        if not remote_res.get("error") and _matches_remote_company(
            company, remote_res.get("data") or {}
        ):
            existing_id = company.facturador_company_id
            existing_remote = remote_res.get("data") or {}

    if not existing_id:
        try:
            existing = await find_company_by_ruc(
                company.ruc, only_production=bool(company.is_production)
            )
            if existing and existing.get("id") and _matches_remote_company(company, existing):
                existing_id = str(existing["id"])
                existing_remote = existing
        except HaniafacsLinkError:
            existing_id = None

    if existing_id:
        if not existing_remote or not existing_remote.get("webhook_url"):
            base_data.update(_webhook_fields(fallback_base_url))
        if certificate:
            res = await facturador_gateway.update_company_with_certificate(
                existing_id,
                base_data,
                certificate,
                certificate_filename or "cert.pfx",
            )
        else:
            res = await facturador_gateway.update_company(existing_id, base_data)
    else:
        create_data = {
            "ruc": company.ruc,
            **base_data,
            **_webhook_fields(fallback_base_url),
            **_global_email_fields(),
        }
        if certificate:
            res = await facturador_gateway.create_company_with_certificate(
                create_data, certificate, certificate_filename or "cert.pfx"
            )
        else:
            res = await facturador_gateway.create_company(create_data)

    if res.get("error"):
        return res

    company.facturador_company_id = str(res["data"]["id"])
    if sol_user:
        company.sol_user = sol_user
    db.commit()
    return res
