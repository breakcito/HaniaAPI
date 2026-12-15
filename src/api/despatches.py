import logging
from typing import List, Optional, Dict, Any
from decimal import Decimal
from src.core.datetime_peru import now_peru, parse_iso_date
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func
from src.core.database import get_db
from src.core.deps import get_current_user
from src.core.intern_logger import log_intern
from src.models.user import User
from src.models.company import Company
from src.models.despatch import Despatch, DespatchItem
from src.models.series import CompanySeries
from src.models.carrier import Carrier
from src.models.employee import Employee
from src.schemas.despatch import (
    DespatchCreate,
    DespatchOut,
    DespatchVoidRequest,
    DespatchItemSchema,
)
from src.services.haniafacs_client import haniafacs_client
from src.services.facturador.company_link import (
    resolve_haniafacs_company_id,
    HaniafacsLinkError,
)
from src.services.facturador.responses import (
    clean_file_url,
    map_status,
    file_urls,
    raise_haniafacs_error,
)
from src.services.facturador.sync import (
    FacturadorSyncError,
    sync_despatch_status_from_facturador,
)

logger = logging.getLogger("hania_api.despatches")
router = APIRouter(prefix="/despatches", tags=["Guías de Remisión Electrónica"])


@router.get("", response_model=List[DespatchOut])
def list_despatches(
    company_id: Optional[int] = Query(None),
    is_test_mode: Optional[bool] = Query(None),
    series: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, le=200),
    include_inactive: bool = Query(
        False, description="Incluir guías eliminadas lógicamente"
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    q = db.query(Despatch).options(joinedload(Despatch.items))
    if not include_inactive:
        q = q.filter(Despatch.is_active == True)
    if company_id is not None:
        q = q.filter(Despatch.company_id == company_id)
    if is_test_mode is not None:
        q = q.filter(Despatch.is_test_mode == is_test_mode)
    if series:
        q = q.filter(Despatch.series == series.upper())
    if status:
        q = q.filter(Despatch.status == status)
    if search:
        pattern = f"%{search}%"
        q = q.filter(
            (Despatch.series.ilike(pattern)) | (Despatch.transfer_reason.ilike(pattern))
        )

    return q.order_by(Despatch.created_at.desc()).offset(offset).limit(limit).all()


@router.get("/{despatch_id}", response_model=DespatchOut)
def get_despatch(
    despatch_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    gre = (
        db.query(Despatch)
        .options(joinedload(Despatch.items))
        .filter(Despatch.id == despatch_id)
        .first()
    )
    if not gre:
        raise HTTPException(status_code=404, detail="Guía de remisión no encontrada")
    return gre


@router.post("", response_model=DespatchOut, status_code=status.HTTP_201_CREATED)
async def create_despatch(
    payload: DespatchCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company = db.query(Company).filter(Company.id == payload.company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Empresa emisora no encontrada")

    # Resolver empresa emisora en Haniafacs antes de abrir la transacción de emisión
    try:
        haniafacs_company_id = await resolve_haniafacs_company_id(
            db, company, payload.is_test_mode
        )
    except HaniafacsLinkError as exc:
        log_intern(
            level="WARNING",
            channel="despatches",
            event="despatch_company_link_error",
            message=str(exc),
            user_id=current_user.id,
            company_id=company.id,
        )
        raise HTTPException(status_code=400, detail=str(exc))

    # 1. Si se indicó corregir una guía anterior, darla de baja automáticamente sin silenciar errores
    if payload.previous_despatch_id_to_void:
        prev_gre = (
            db.query(Despatch)
            .filter(Despatch.id == payload.previous_despatch_id_to_void)
            .first()
        )
        if prev_gre and prev_gre.status != "voided":
            void_reason = "Baja por reemisión y corrección de datos de guía de remisión"
            if prev_gre.facturador_despatch_id:
                try:
                    void_res = await haniafacs_client.void_despatch(
                        prev_gre.facturador_despatch_id, void_reason
                    )
                except Exception as exc:
                    logger.exception("Error inesperado anulando guía previa %s", prev_gre.id)
                    log_intern(
                        level="ERROR",
                        channel="despatches",
                        event="despatch_auto_void_exception",
                        message=f"Error anulando guía previa {prev_gre.despatch_number}: {exc}",
                        user_id=current_user.id,
                        company_id=company.id,
                        document_number=prev_gre.despatch_number,
                        context={"previous_despatch_id": prev_gre.id, "error": repr(exc)},
                    )
                    raise HTTPException(
                        status_code=502,
                        detail=f"No se pudo anular la guía anterior en Haniafacs: {exc}",
                    )
                if void_res.get("error"):
                    log_intern(
                        level="WARNING" if void_res.get("status_code", 502) < 500 else "ERROR",
                        channel="despatches",
                        event="despatch_auto_void_failed",
                        message=f"Fallo al anular guía previa {prev_gre.despatch_number}: {void_res.get('message')}",
                        user_id=current_user.id,
                        company_id=company.id,
                        document_number=prev_gre.despatch_number,
                        status_code=void_res.get("status_code"),
                        context={"previous_despatch_id": prev_gre.id, "response": void_res},
                    )
                    raise_haniafacs_error(void_res)
                remote_void_status = map_status(
                    ((void_res.get("data") or {}).get("status")) or "voided"
                )
                prev_gre.status = remote_void_status
                prev_gre.void_reason = void_reason
                if remote_void_status == "voided":
                    prev_gre.voided_at = now_peru()
                db.commit()
            else:
                if prev_gre.status == "accepted":
                    raise HTTPException(
                        status_code=422,
                        detail="No se puede anular automáticamente una guía aceptada sin ID en el facturador.",
                    )
                log_intern(
                    level="INFO",
                    channel="despatches",
                    event="despatch_auto_void_local",
                    message=f"Guía previa {prev_gre.despatch_number} anulada localmente (sin ID en facturador).",
                    user_id=current_user.id,
                    company_id=company.id,
                    document_number=prev_gre.despatch_number,
                    context={"previous_despatch_id": prev_gre.id, "prev_status": prev_gre.status},
                )
                prev_gre.status = "voided"
                prev_gre.void_reason = void_reason
                prev_gre.voided_at = now_peru()
                db.commit()

    series = payload.series.strip().upper()

    # 2. Determinar correlativo
    series_record = (
        db.query(CompanySeries)
        .filter(
            CompanySeries.company_id == company.id,
            CompanySeries.document_type == payload.type_code,
            CompanySeries.series == series,
        )
        .first()
    )
    if payload.correlative is not None and payload.correlative > 0:
        correlative = payload.correlative
    else:
        max_corr = (
            db.query(func.max(Despatch.correlative))
            .filter(
                Despatch.company_id == company.id,
                Despatch.type_code == payload.type_code,
                Despatch.series == series,
            )
            .scalar()
            or 0
        )
        base_corr = series_record.correlative_current if series_record else 0
        correlative = max(base_corr, max_corr) + 1

    # 3. Observaciones y peso referencial
    observations = payload.observations
    if payload.is_referential_weight:
        if not observations or "REFERENCIAL" not in observations.upper():
            observations = (
                (observations + " - EL PESO ES REFERENCIAL")
                if observations
                else "EL PESO ES REFERENCIAL"
            )

    # 4. Certificado vehicular / TUCE
    vehicle_dict = payload.vehicle or {}
    vehicle_cert = (
        payload.vehicle_certificate
        or vehicle_dict.get("tuce")
        or vehicle_dict.get("certificate")
    )

    # 4.1 Guardar/actualizar transportista y su último N° Registro MTC
    if payload.carrier and payload.carrier.get("doc_number"):
        c_ruc = str(payload.carrier.get("doc_number") or "").strip()
        c_name = str(payload.carrier.get("name") or "").strip()
        c_mtc = str(payload.carrier.get("mtc") or "").strip().upper() or None
        if c_ruc and c_name:
            try:
                with db.begin_nested():
                    existing_carrier = (
                        db.query(Carrier).filter(Carrier.ruc == c_ruc).first()
                    )
                    if existing_carrier:
                        existing_carrier.name = c_name
                        if c_mtc:
                            existing_carrier.mtc_registration = c_mtc
                        existing_carrier.is_active = True
                        existing_carrier.deleted_at = None
                        existing_carrier.updated_at = now_peru()
                    else:
                        db.add(
                            Carrier(
                                ruc=c_ruc,
                                name=c_name,
                                mtc_registration=c_mtc,
                                is_default=False,
                                is_active=True,
                            )
                        )
                    db.flush()
            except Exception as exc:
                logger.warning("No se pudo actualizar catálogo de transportista (%s): %s", c_ruc, exc)
                log_intern(
                    level="WARNING",
                    channel="despatches",
                    event="carrier_upsert_failed",
                    message=f"No se pudo guardar/actualizar transportista {c_ruc}: {exc}",
                    user_id=current_user.id,
                    company_id=company.id,
                )

    # 4.2 Guardar conductor en employees si no existe (o actualizar licencia)
    if payload.driver and payload.driver.get("doc_number"):
        d_doc = str(payload.driver.get("doc_number") or "").strip()
        d_type = str(payload.driver.get("doc_type") or "1").strip()
        d_name = str(payload.driver.get("name") or "").strip()
        d_lic = str(payload.driver.get("license") or "").strip().upper() or None
        if d_doc and d_name:
            try:
                with db.begin_nested():
                    existing_driver = (
                        db.query(Employee).filter(Employee.document_number == d_doc).first()
                    )
                    if existing_driver:
                        if d_lic and existing_driver.license_number != d_lic:
                            existing_driver.license_number = d_lic
                        existing_driver.is_active = True
                        existing_driver.deleted_at = None
                    else:
                        parts = d_name.split()
                        first_name = parts[0] if parts else d_name
                        last_name = " ".join(parts[1:]) if len(parts) > 1 else first_name
                        db.add(
                            Employee(
                                document_type=d_type,
                                document_number=d_doc,
                                first_name=first_name[:100],
                                last_name=last_name[:100],
                                license_number=d_lic,
                                is_active=True,
                            )
                        )
                    db.flush()
            except Exception as exc:
                logger.warning("No se pudo actualizar catálogo de conductor (%s): %s", d_doc, exc)
                log_intern(
                    level="WARNING",
                    channel="despatches",
                    event="driver_upsert_failed",
                    message=f"No se pudo guardar/actualizar conductor {d_doc}: {exc}",
                    user_id=current_user.id,
                    company_id=company.id,
                )

    # 4.3 Guardar columnas nativas GRE-31 / establishment_code en BD
    establishment_code = (
        (payload.establishment_code or company.establishment_code or "0000")
        .strip()[:4]
        .zfill(4)
    )
    carrier_to_save = dict(payload.carrier) if payload.carrier else None

    now_pe = now_peru()
    new_gre = Despatch(
        company_id=company.id,
        is_test_mode=payload.is_test_mode,
        type_code=payload.type_code,
        series=series,
        establishment_code=establishment_code,
        correlative=correlative,
        issue_date=parse_iso_date(payload.issue_date),
        issue_time=payload.issue_time or now_pe.strftime("%H:%M:%S"),
        transfer_date=parse_iso_date(payload.transfer_date),
        delivery_date=parse_iso_date(payload.delivery_date),
        transport_mode=payload.transport_mode if payload.transport_mode is not None else "",
        transfer_reason=payload.transfer_reason if payload.transfer_reason is not None else "",
        transfer_description=payload.transfer_description,
        total_weight=payload.total_weight,
        weight_unit=payload.weight_unit,
        packages_count=payload.packages_count,
        recipient=payload.recipient,
        shipper=payload.shipper,
        freight_payer=payload.freight_payer,
        subcontractor=payload.subcontractor,
        indicators=payload.indicators,
        origin=payload.origin,
        destination=payload.destination,
        carrier=carrier_to_save,
        mtc=payload.mtc,
        driver=payload.driver,
        vehicle=vehicle_dict,
        vehicle_certificate=vehicle_cert,
        company_logo=company.logo_url,
        observations=observations,
        is_referential_weight=payload.is_referential_weight,
        related_documents=payload.related_documents,
        status="pending",
        created_at=now_pe,
    )
    db.add(new_gre)
    db.flush()

    despatch_items = list(payload.items)
    if not despatch_items:
        despatch_items = [
            DespatchItemSchema(
                internal_code=None,
                description="Mineral en bruto sin procesar",
                unit_code=payload.weight_unit or "TNE",
                quantity=payload.total_weight or Decimal("1.0"),
            )
        ]

    created_items = []
    for it in despatch_items:
        desc = (
            it.description.strip()
            if it.description
            else "Mineral en bruto sin procesar"
        )
        gre_item = DespatchItem(
            despatch_id=new_gre.id,
            internal_code=it.internal_code,
            description=desc,
            unit_code=it.unit_code or "TNE",
            quantity=it.quantity,
        )
        db.add(gre_item)
        created_items.append(gre_item)
    new_gre.items = created_items

    # Actualizar correlativo de la serie (en la misma transacción aún sin commit)
    if series_record:
        series_record.correlative_current = max(
            series_record.correlative_current, correlative
        )

    haniafacs_rel_docs = None
    if payload.related_documents:
        haniafacs_rel_docs = []
        for rd in payload.related_documents:
            rd_item = dict(rd)
            if not rd_item.get("number"):
                s = rd_item.get("series", "")
                c = rd_item.get("correlative", "")
                if s and c:
                    rd_item["number"] = f"{s}-{c}"
            if not rd_item.get("type_code") and rd_item.get("document_type"):
                rd_item["type_code"] = rd_item["document_type"]
            haniafacs_rel_docs.append(rd_item)

    haniafacs_payload: Dict[str, Any] = {
        "company_id": haniafacs_company_id,
        "external_id": str(new_gre.id),
        "is_test": payload.is_test_mode,
        "type_code": payload.type_code,
        "establishment_code": establishment_code,
        "series": series,
        "correlative": correlative,
        "issue_date": str(payload.issue_date),
        "issue_time": new_gre.issue_time,
        "transfer_date": str(payload.transfer_date),
        "delivery_date": str(payload.delivery_date) if payload.delivery_date else None,
        "transport_mode": payload.transport_mode,
        "transfer_reason": payload.transfer_reason,
        "transfer_description": payload.transfer_description,
        "total_weight": float(payload.total_weight),
        "weight_unit": payload.weight_unit,
        "packages_count": payload.packages_count,
        "is_referential_weight": payload.is_referential_weight,
        "vehicle_certificate": vehicle_cert,
        "company_logo": company.logo_url,
        "observations": observations,
        "related_documents": haniafacs_rel_docs,
        "recipient": payload.recipient,
        "origin": payload.origin,
        "destination": payload.destination,
        "carrier": payload.carrier,
        "supplier": payload.supplier,
        "driver": payload.driver,
        "vehicle": vehicle_dict,
        "shipper": payload.shipper,
        "freight_payer": payload.freight_payer,
        "subcontractor": payload.subcontractor,
        "indicators": payload.indicators,
        "mtc": payload.mtc,
        "items": [
            {
                "internal_code": it.internal_code,
                "description": it.description or "Mineral en bruto sin procesar",
                "unit_code": it.unit_code or "TNE",
                "quantity": float(it.quantity),
            }
            for it in despatch_items
        ],
    }

    # 5. Enviar a Haniafacs API; si falla, revertir la transacción completa antes de responder
    result = await haniafacs_client.send_despatch(haniafacs_payload)
    if result.get("error"):
        desp_num = new_gre.despatch_number
        db.rollback()
        log_intern(
            level="ERROR" if result.get("status_code", 502) >= 500 else "WARNING",
            channel="despatches",
            event="despatch_send_failed",
            message=f"Fallo emitiendo guía {desp_num} en Haniafacs: {result.get('message')}",
            user_id=current_user.id,
            company_id=company.id,
            document_number=desp_num,
            status_code=result.get("status_code"),
            context={"response": result},
        )
        raise_haniafacs_error(result)

    desp_data = result.get("data", {}) or {}
    haniafacs_id = desp_data.get("id")
    if haniafacs_id:
        new_gre.facturador_despatch_id = str(haniafacs_id)
        links = desp_data.get("links", {}) or {}
        fallback_urls = file_urls("despatches", str(haniafacs_id))
        new_gre.pdf_url = clean_file_url(links.get("pdf") or fallback_urls["pdf_url"])
        new_gre.xml_url = clean_file_url(links.get("xml") or fallback_urls["xml_url"])
        new_gre.cdr_url = clean_file_url(links.get("cdr") or fallback_urls["cdr_url"])

    haniafacs_status = desp_data.get("status", "pending")
    new_gre.status = map_status(haniafacs_status)
    sunat_info = desp_data.get("sunat") or {}
    raw_sunat_code = desp_data.get("sunat_code") or sunat_info.get("code")
    raw_sunat_desc = desp_data.get("sunat_description") or sunat_info.get("description")
    if new_gre.status == "accepted":
        new_gre.sunat_code = str(raw_sunat_code) if raw_sunat_code is not None else "0"
        new_gre.sunat_description = raw_sunat_desc or "Guía aceptada por SUNAT"
    else:
        new_gre.sunat_code = str(raw_sunat_code) if raw_sunat_code is not None else None
        new_gre.sunat_description = raw_sunat_desc or (
            "Guía emitida y encolada para procesamiento en Haniafacs."
        )

    db.commit()
    db.refresh(new_gre)
    log_intern(
        level="INFO",
        channel="despatches",
        event="despatch_created",
        message=f"Guía {new_gre.despatch_number} emitida con estado {new_gre.status}",
        user_id=current_user.id,
        company_id=company.id,
        document_number=new_gre.despatch_number,
        context={
            "despatch_id": new_gre.id,
            "type_code": new_gre.type_code,
            "facturador_despatch_id": new_gre.facturador_despatch_id,
            "status": new_gre.status,
        },
    )
    return new_gre


@router.post("/{despatch_id}/sync-status", response_model=DespatchOut)
async def sync_despatch_status(
    despatch_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Consulta el estado actualizado de la guía de remisión en Haniafacs API."""
    gre = db.query(Despatch).filter(Despatch.id == despatch_id).first()
    if not gre:
        raise HTTPException(status_code=404, detail="Guía de remisión no encontrada")

    try:
        await sync_despatch_status_from_facturador(db, gre, raise_on_error=True)
    except FacturadorSyncError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return gre


@router.post("/{despatch_id}/void", response_model=DespatchOut)
async def void_despatch(
    despatch_id: int,
    payload: DespatchVoidRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    gre = db.query(Despatch).filter(Despatch.id == despatch_id).first()
    if not gre:
        raise HTTPException(status_code=404, detail="Guía de remisión no encontrada")

    if gre.status == "voided":
        raise HTTPException(status_code=400, detail="La guía ya se encuentra anulada")
    if gre.status == "void_pending":
        raise HTTPException(
            status_code=400, detail="La guía ya tiene una solicitud de anulación en proceso"
        )

    if not gre.facturador_despatch_id:
        if gre.status == "accepted":
            raise HTTPException(
                status_code=422,
                detail="No se puede anular localmente una guía aceptada sin ID en el facturador.",
            )
        logger.info(
            "Anulando localmente guía %s (id=%s, estado=%s) sin ID en facturador.",
            gre.despatch_number,
            gre.id,
            gre.status,
        )
        gre.status = "voided"
        gre.void_reason = payload.reason
        gre.voided_at = now_peru()
        db.commit()
        db.refresh(gre)
        log_intern(
            level="INFO",
            channel="despatches",
            event="despatch_voided_local",
            message=f"Guía {gre.despatch_number} anulada localmente (sin ID en facturador).",
            user_id=current_user.id,
            company_id=gre.company_id,
            document_number=gre.despatch_number,
            context={"despatch_id": gre.id, "reason": payload.reason},
        )
        return gre

    result = await haniafacs_client.void_despatch(
        gre.facturador_despatch_id, payload.reason
    )
    if result.get("error"):
        log_intern(
            level="WARNING" if result.get("status_code", 502) < 500 else "ERROR",
            channel="despatches",
            event="despatch_void_failed",
            message=f"Fallo anulando guía {gre.despatch_number}: {result.get('message')}",
            user_id=current_user.id,
            company_id=gre.company_id,
            document_number=gre.despatch_number,
            status_code=result.get("status_code"),
            context={"despatch_id": gre.id, "response": result},
        )
        raise_haniafacs_error(result)

    remote_status = (((result.get("data") or {}).get("status")) or "voided").lower()
    if remote_status in ("void_pending", "processing", "pending"):
        gre.status = "void_pending"
        gre.void_reason = payload.reason
    else:
        gre.status = "voided"
        gre.void_reason = payload.reason
        gre.voided_at = now_peru()

    db.commit()
    db.refresh(gre)
    log_intern(
        level="INFO",
        channel="despatches",
        event="despatch_void_requested" if gre.status == "void_pending" else "despatch_voided",
        message=f"Guía {gre.despatch_number} marcada como {gre.status}",
        user_id=current_user.id,
        company_id=gre.company_id,
        document_number=gre.despatch_number,
        context={"despatch_id": gre.id, "reason": payload.reason, "status": gre.status},
    )
    return gre
