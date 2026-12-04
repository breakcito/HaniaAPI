from typing import List, Optional
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session
from src.core.database import get_db
from src.core.deps import get_current_user
from src.models.user import User
from src.models.company import Company
from src.models.series import CompanySeries
from src.schemas.company import (
    CompanyCreate,
    CompanyUpdate,
    CompanyOut,
    CompanyFacturadorSettingsUpdate,
)
from src.core.config import settings
from src.services.facturador.client import facturador_gateway
from src.services.system_settings import (
    get_effective_webhook_url,
    get_effective_webhook_secret,
    get_effective_email_flags,
)
from src.services.facturador.company_link import (
    try_auto_link,
    ensure_company_in_haniafacs,
    register_company,
    sync_company_to_haniafacs,
    fetch_remote_companies_map,
    _matches_remote_company,
    is_remote_company_configured,
    build_webhook_url,
    HaniafacsLinkError,
)
from src.services.facturador.responses import raise_haniafacs_error
from fastapi import UploadFile, File, Form

router = APIRouter(prefix="/companies", tags=["Multiempresa"])


@router.get("", response_model=List[CompanyOut])
async def list_companies(
    include_inactive: bool = Query(
        False, description="Incluir empresas eliminadas lógicamente"
    ),
    is_production: Optional[bool] = Query(
        None, description="Filtrar por entorno de producción o pruebas"
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    q = db.query(Company)
    if not include_inactive:
        q = q.filter(Company.is_active == True)
    if is_production is not None:
        q = q.filter(Company.is_production == is_production)
    companies = q.order_by(Company.is_matrix.desc(), Company.id.asc()).all()

    # Validar contra Haniafacs que cada facturador_company_id realmente exista y coincida en RUC y entorno
    remote_map = await fetch_remote_companies_map()
    if remote_map is not None:
        result: List[CompanyOut] = []
        for comp in companies:
            out = CompanyOut.model_validate(comp)
            remote = (
                remote_map.get(str(out.facturador_company_id))
                if out.facturador_company_id
                else None
            )
            if not remote or not _matches_remote_company(comp, remote):
                matched = next(
                    (
                        r
                        for r in remote_map.values()
                        if _matches_remote_company(comp, r)
                    ),
                    None,
                )
                if matched:
                    out.facturador_company_id = str(matched["id"])
                    out.facturador_configured = is_remote_company_configured(matched)
                else:
                    out.facturador_company_id = None
                    out.facturador_configured = False
            else:
                out.facturador_configured = is_remote_company_configured(remote)
            result.append(out)
        return result

    return companies


@router.get("/{company_id}", response_model=CompanyOut)
def get_company(
    company_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")
    return company


@router.post("", response_model=CompanyOut, status_code=status.HTTP_201_CREATED)
async def create_company(
    payload: CompanyCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    existing = db.query(Company).filter(Company.ruc == payload.ruc).first()
    if existing:
        if not existing.is_active:
            existing.is_active = True
            existing.deleted_at = None
            existing.business_name = payload.business_name or existing.business_name
            db.commit()
            db.refresh(existing)
            return existing
        raise HTTPException(
            status_code=400, detail="El RUC ya está registrado en el sistema"
        )

    # Intentar obtener datos oficiales si falta información
    if not payload.address or not payload.department:
        ruc_info = await facturador_gateway.query_ruc(payload.ruc)
        if not ruc_info.get("error") and ruc_info.get("data"):
            data = ruc_info["data"]
            if not payload.business_name:
                payload.business_name = data.get("razon_social", payload.business_name)
            if not payload.address:
                payload.address = data.get("direccion", payload.address)
            if not payload.department:
                payload.department = data.get("departamento", payload.department)
            if not payload.province:
                payload.province = data.get("provincia", payload.province)
            if not payload.district:
                payload.district = data.get("distrito", payload.district)
            if not payload.ubigeo:
                payload.ubigeo = data.get("ubigeo", payload.ubigeo)

    company = Company(
        ruc=payload.ruc,
        business_name=payload.business_name,
        address=payload.address,
        ubigeo=payload.ubigeo,
        department=payload.department,
        province=payload.province,
        district=payload.district,
        establishment_code=payload.establishment_code,
        sol_user=payload.sol_user,
        detraction_percent_default=payload.detraction_percent_default,
        phone=payload.phone,
        email=payload.email,
        logo_url=payload.logo_url,
        facturador_company_id=payload.facturador_company_id,
        is_matrix=payload.is_matrix,
        is_production=payload.is_production,
        is_active=True,
    )
    db.add(company)
    db.commit()
    db.refresh(company)

    # Registrar / vincular automáticamente la empresa en Haniafacs desde el momento de su creación
    facturador_configured = False
    try:
        haniafacs_id = await ensure_company_in_haniafacs(
            db, company, fallback_base_url=str(request.base_url)
        )
        if haniafacs_id:
            remote_res = await facturador_gateway.get_company(haniafacs_id)
            if not remote_res.get("error") and isinstance(remote_res.get("data"), dict):
                facturador_configured = is_remote_company_configured(remote_res["data"])
    except Exception:
        pass

    # Sembrar series iniciales para esta nueva empresa
    default_series_specs = [
        ("01", "F001", "Serie Principal Facturas"),
        ("03", "B001", "Serie Principal Boletas"),
        ("07", "FC01", "Serie Notas de Crédito Facturas"),
        ("07", "BC01", "Serie Notas de Crédito Boletas"),
        ("08", "FD01", "Serie Notas de Débito Facturas"),
        ("08", "BD01", "Serie Notas de Débito Boletas"),
        ("09", "T001", "Serie Guías Remitente"),
        ("31", "V001", "Serie Guías Transportista"),
    ]
    for doc_type, ser, desc in default_series_specs:
        db.add(
            CompanySeries(
                company_id=company.id,
                document_type=doc_type,
                series=ser,
                correlative_current=0,
                description=desc,
                is_active=True,
            )
        )
    db.commit()

    out = CompanyOut.model_validate(company)
    out.facturador_configured = facturador_configured
    return out


@router.get("/{company_id}/facturador-config")
async def get_company_facturador_config(
    company_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Obtiene la configuración completa de la empresa en Haniafacs (credenciales, webhook, correo y remitente)."""
    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")

    raw_default = get_effective_webhook_url(fallback_base_url=str(request.base_url))
    default_webhook_url = (
        build_webhook_url(raw_default) or raw_default or ""
    )
    email_flags = get_effective_email_flags()

    base_info = {
        "linked": False,
        "configured": False,
        "facturador_company_id": None,
        "facturador_error": None,
        "sol_user": company.sol_user or "",
        "sol_pass": "",
        "client_id": "",
        "client_secret": "",
        "certificate_path": "",
        "certificate_pass": "",
        "has_certificate": False,
        "is_production": company.is_production,
        "webhook_url": default_webhook_url,
        "webhook_secret": get_effective_webhook_secret() or "",
        "default_webhook_url": default_webhook_url,
        "email_notifications_active": email_flags["email_notifications_active"],
        "send_to_client_email": email_flags["send_to_client_email"],
        "mail_from_name": company.business_name or "",
        "company_copy_emails": [],
    }
    haniafacs_id: Optional[str] = None
    link_error: Optional[str] = None
    try:
        haniafacs_id = await try_auto_link(
            db, company, fallback_base_url=str(request.base_url)
        )
    except Exception as exc:
        link_error = str(exc) or "No se pudo consultar Haniafacs"
        haniafacs_id = company.facturador_company_id

    if not haniafacs_id:
        if link_error:
            base_info["facturador_error"] = link_error
        return base_info

    res = await facturador_gateway.get_company(haniafacs_id)
    if res.get("error"):
        base_info["facturador_error"] = (
            res.get("message") or link_error or "No se pudo consultar Haniafacs"
        )
        return base_info

    if isinstance(res.get("data"), dict):
        remote = res["data"]
        if not _matches_remote_company(company, remote):
            return base_info
        return {
            "linked": True,
            "configured": is_remote_company_configured(remote),
            "facturador_company_id": str(remote.get("id") or haniafacs_id),
            "facturador_error": None,
            "sol_user": remote.get("sol_user") or "",
            "sol_pass": remote.get("sol_pass") or "",
            "client_id": remote.get("client_id") or "",
            "client_secret": remote.get("client_secret") or "",
            "certificate_path": remote.get("certificate_path") or "",
            "certificate_pass": remote.get("certificate_pass") or "",
            "has_certificate": bool(str(remote.get("certificate_path") or "").strip()),
            "is_production": bool(remote.get("is_production", company.is_production)),
            "webhook_url": remote.get("webhook_url") or "",
            "webhook_secret": remote.get("webhook_secret") or "",
            "default_webhook_url": default_webhook_url,
            "email_notifications_active": bool(
                remote.get("email_notifications_active", True)
            ),
            "send_to_client_email": bool(remote.get("send_to_client_email", True)),
            "mail_from_name": remote.get("mail_from_name") or "",
            "company_copy_emails": remote.get("company_copy_emails") or [],
        }
    return base_info


@router.put("/{company_id}/facturador-settings")
async def update_company_facturador_settings(
    company_id: int,
    payload: CompanyFacturadorSettingsUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Actualiza webhook, nombre de remitente y correos de copia en Haniafacs."""
    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")

    base_url = str(request.base_url)
    haniafacs_id = await ensure_company_in_haniafacs(
        db, company, fallback_base_url=base_url
    )
    if not haniafacs_id:
        raise HTTPException(
            status_code=422,
            detail="No se pudo vincular la empresa con Haniafacs para guardar la configuración.",
        )

    raw = payload.model_dump(exclude_unset=True)
    remote_payload: dict = {}
    if "webhook_url" in raw:
        remote_payload["webhook_url"] = (raw["webhook_url"] or "").strip() or None
    if "webhook_secret" in raw:
        remote_payload["webhook_secret"] = (raw["webhook_secret"] or "").strip() or None
    if "email_notifications_active" in raw:
        remote_payload["email_notifications_active"] = bool(
            raw["email_notifications_active"]
        )
    if "send_to_client_email" in raw:
        remote_payload["send_to_client_email"] = bool(raw["send_to_client_email"])
    if "mail_from_name" in raw:
        remote_payload["mail_from_name"] = (raw["mail_from_name"] or "").strip() or None
    if "company_copy_emails" in raw:
        emails = [
            e.strip()
            for e in (raw["company_copy_emails"] or [])
            if isinstance(e, str) and e.strip()
        ]
        remote_payload["company_copy_emails"] = emails

    res = await facturador_gateway.update_company(str(haniafacs_id), remote_payload)
    if res.get("error"):
        raise_haniafacs_error(res)

    return {"status": "success", "data": res.get("data")}


@router.post("/{company_id}/enable-facturador", response_model=CompanyOut)
async def enable_company_in_facturador(
    company_id: int,
    request: Request,
    sol_user: Optional[str] = Form(None),
    sol_pass: Optional[str] = Form(None),
    certificate_pass: Optional[str] = Form(None),
    certificate: Optional[UploadFile] = File(None),
    client_id: Optional[str] = Form(None),
    client_secret: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Guarda (total o parcialmente) las credenciales SUNAT y certificado digital de la empresa en Haniafacs."""
    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")

    cert_bytes: Optional[bytes] = None
    cert_filename: Optional[str] = None
    if certificate is not None and certificate.filename:
        cert_bytes = await certificate.read()
        if not cert_bytes:
            raise HTTPException(
                status_code=400, detail="El archivo del certificado digital está vacío"
            )
        cert_filename = certificate.filename

    clean_sol_user = sol_user.strip() if sol_user and sol_user.strip() else None
    clean_sol_pass = sol_pass.strip() if sol_pass and sol_pass.strip() else None
    clean_cert_pass = (
        certificate_pass.strip()
        if certificate_pass and certificate_pass.strip()
        else None
    )

    if cert_bytes and not clean_cert_pass:
        raise HTTPException(
            status_code=400,
            detail="Debe ingresar la contraseña del nuevo certificado digital.",
        )

    res = await register_company(
        db=db,
        company=company,
        sol_user=clean_sol_user,
        sol_pass=clean_sol_pass,
        certificate_pass=clean_cert_pass,
        certificate=cert_bytes,
        certificate_filename=cert_filename,
        client_id=client_id.strip() if client_id is not None else None,
        client_secret=client_secret.strip() if client_secret and client_secret.strip() else None,
        fallback_base_url=str(request.base_url),
    )
    if res.get("error"):
        raise_haniafacs_error(res)

    db.refresh(company)
    out = CompanyOut.model_validate(company)
    remote_after = res.get("data") if isinstance(res.get("data"), dict) else None
    out.facturador_configured = is_remote_company_configured(remote_after)
    return out


@router.put("/{company_id}", response_model=CompanyOut)
async def update_company(
    company_id: int,
    payload: CompanyUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")

    update_data = payload.model_dump(exclude_unset=True)
    for field, val in update_data.items():
        setattr(company, field, val)

    company.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(company)

    # Garantizar presencia y sincronización de datos fiscales con Haniafacs
    facturador_configured = False
    try:
        base_url = str(request.base_url)
        haniafacs_id = await ensure_company_in_haniafacs(
            db, company, fallback_base_url=base_url
        )
        if haniafacs_id:
            await sync_company_to_haniafacs(
                company, haniafacs_id, fallback_base_url=base_url
            )
            remote_res = await facturador_gateway.get_company(haniafacs_id)
            if not remote_res.get("error") and isinstance(remote_res.get("data"), dict):
                facturador_configured = is_remote_company_configured(remote_res["data"])
            db.refresh(company)
    except Exception:
        pass

    out = CompanyOut.model_validate(company)
    out.facturador_configured = facturador_configured
    return out


@router.delete("/{company_id}", status_code=status.HTTP_200_OK)
def delete_company(
    company_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")

    if company.is_matrix:
        raise HTTPException(
            status_code=400, detail="No se puede eliminar la empresa matriz principal"
        )

    if not company.is_active:
        return {
            "message": "La empresa ya se encuentra inactiva",
            "id": company_id,
            "is_active": False,
        }

    company.is_active = False
    company.deleted_at = datetime.now(timezone.utc)
    db.commit()
    return {
        "message": "Empresa eliminada con éxito",
        "id": company_id,
        "is_active": False,
    }
