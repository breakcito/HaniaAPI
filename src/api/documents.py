from typing import List, Optional, Dict, Any
from datetime import datetime
from decimal import Decimal
from src.core.datetime_peru import now_peru
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func
from src.core.config import settings
from src.core.database import get_db
from src.core.deps import get_current_user
from src.models.user import User
from src.models.company import Company
from src.models.client import Client
from src.models.product import Product
from src.models.bank import BankAccount
from src.models.document import Document, DocumentItem
from src.models.applied_advance import AppliedAdvance
from src.models.series import CompanySeries
from src.schemas.document import DocumentCreate, DocumentOut, DocumentVoidRequest
from src.services.haniafacs_client import haniafacs_client
from src.services.facturador.company_link import (
    resolve_haniafacs_company_id,
    HaniafacsLinkError,
)
from src.services.facturador.responses import (
    map_status,
    file_urls,
    raise_haniafacs_error,
)

router = APIRouter(prefix="/documents", tags=["Comprobantes Electrónicos"])

DEFAULT_INVOICE_OBSERVATION = (
    "DOLARES:BANCO BBVA 0011-0249-0100223354 CCI:011-249-000100223354-00 "
    "/CONTRATO <digitar aqui>/ REF.TMHB<digitar aqui> TN/REF tms <DIGITAR AQUi>"
)


@router.get("", response_model=List[DocumentOut])
def list_documents(
    company_id: Optional[int] = Query(None),
    is_test_mode: Optional[bool] = Query(None),
    type_code: Optional[str] = Query(None),
    series: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    is_advance: Optional[bool] = Query(None),
    search: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None, description="Fecha inicio YYYY-MM-DD"),
    end_date: Optional[str] = Query(None, description="Fecha fin YYYY-MM-DD"),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, le=200),
    include_inactive: bool = Query(
        False, description="Incluir comprobantes eliminados lógicamente"
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    q = db.query(Document).options(joinedload(Document.items))
    if not include_inactive:
        q = q.filter(Document.is_active == True)
    if company_id is not None:
        q = q.filter(Document.company_id == company_id)
    if is_test_mode is not None:
        q = q.filter(Document.is_test_mode == is_test_mode)
    if type_code:
        q = q.filter(Document.type_code == type_code)
    if series:
        q = q.filter(Document.series == series.upper())
    if status:
        q = q.filter(Document.status == status)
    if is_advance is not None:
        q = q.filter(Document.is_advance == is_advance)
    if start_date:
        try:
            d_start = datetime.strptime(start_date, "%Y-%m-%d").date()
            q = q.filter(Document.issue_date >= d_start)
        except ValueError:
            pass
    if end_date:
        try:
            d_end = datetime.strptime(end_date, "%Y-%m-%d").date()
            q = q.filter(Document.issue_date <= d_end)
        except ValueError:
            pass
    if search:
        pattern = f"%{search}%"
        q = q.filter(
            (Document.client_name.ilike(pattern))
            | (Document.client_doc_number.ilike(pattern))
            | (Document.series.ilike(pattern))
        )

    return q.order_by(Document.created_at.desc()).offset(offset).limit(limit).all()


@router.get("/advances/available")
def list_available_advances(
    company_id: int = Query(...),
    client_doc_number: str = Query(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Lista anticipos disponibles con saldo para un cliente en específico."""
    advances = (
        db.query(Document)
        .filter(
            Document.company_id == company_id,
            Document.client_doc_number == client_doc_number.strip(),
            Document.is_advance == True,
            Document.advance_balance > 0,
            Document.is_active == True,
        )
        .order_by(Document.issue_date.asc())
        .all()
    )

    result = []
    for adv in advances:
        applied_total = float(adv.advance_total - adv.advance_balance)
        result.append(
            {
                "id": adv.id,
                "facturador_document_id": adv.facturador_document_id,
                "document_number": adv.document_number,
                "series": adv.series,
                "correlative": adv.correlative,
                "type_code": adv.type_code,
                "issue_date": str(adv.issue_date),
                "currency": adv.currency,
                "original_amount": float(adv.advance_total),
                "applied_amount": applied_total,
                "balance": float(adv.advance_balance),
                "description": f"Anticipo {adv.document_number} ({adv.issue_date})",
            }
        )

    return result


@router.get("/{document_id}", response_model=DocumentOut)
def get_document(
    document_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = (
        db.query(Document)
        .options(joinedload(Document.items))
        .filter(Document.id == document_id)
        .first()
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Comprobante no encontrado")
    return doc


@router.post("", response_model=DocumentOut, status_code=status.HTTP_201_CREATED)
async def create_document(
    payload: DocumentCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company = db.query(Company).filter(Company.id == payload.company_id).first()
    if not company:
        raise HTTPException(status_code=404, detail="Empresa emisora no encontrada")

    series = payload.series.strip().upper()

    # 1. Determinar o auto-calcular el siguiente correlativo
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
            db.query(func.max(Document.correlative))
            .filter(
                Document.company_id == company.id,
                Document.type_code == payload.type_code,
                Document.series == series,
            )
            .scalar()
            or 0
        )
        base_corr = series_record.correlative_current if series_record else 0
        correlative = max(base_corr, max_corr) + 1

    # 2. Calcular totales a partir de los ítems SIN redondeo intermedio (precisión completa)
    total_taxable = Decimal("0")
    total_exonerated = Decimal("0")
    total_unaffected = Decimal("0")
    total_exportation = Decimal("0")
    total_free = Decimal("0")
    total_igv = Decimal("0")
    total_doc = Decimal("0")

    FREE_IGV_TYPES = {
        "11",
        "12",
        "13",
        "14",
        "15",
        "16",
        "21",
        "31",
        "32",
        "33",
        "34",
        "35",
        "36",
        "37",
    }

    items_to_create = list(payload.items)
    for it in payload.items:
        item_base = Decimal(str(it.unit_value)) * Decimal(str(it.quantity))
        igv_t = (it.igv_type or "10").strip()
        if igv_t in ("10", "17"):
            total_taxable += item_base
        elif igv_t == "20":
            total_exonerated += item_base
        elif igv_t == "30":
            total_unaffected += item_base
        elif igv_t == "40":
            total_exportation += item_base
        elif igv_t in FREE_IGV_TYPES:
            total_free += item_base
        else:
            total_taxable += item_base

    if total_taxable > Decimal("0"):
        total_igv = total_taxable * Decimal("0.18")
    else:
        total_igv = Decimal("0")
    total_doc = (
        total_taxable
        + total_exonerated
        + total_unaffected
        + total_exportation
        + total_igv
    )

    # 3. Guardar/actualizar cliente en la libreta si no existía (directorio corporativo)
    existing_client = (
        db.query(Client.id)
        .filter(
            Client.doc_number == payload.client.doc_number.strip(),
        )
        .first()
    )
    if not existing_client:
        db.add(
            Client(
                doc_type=payload.client.doc_type,
                doc_number=payload.client.doc_number.strip(),
                name=payload.client.name.strip(),
                address=payload.client.address,
                email=payload.client.email,
            )
        )

    # 4. Respetar exactamente las observaciones enviadas por el usuario (sin autocompletar forzado)
    observations = (
        payload.observations.strip()
        if payload.observations and payload.observations.strip()
        else None
    )
    purchase_order = (
        payload.purchase_order.strip()
        if payload.purchase_order and payload.purchase_order.strip()
        else None
    )

    # 5. Obtener cuentas bancarias visibles en PDF de la empresa emisora para pie_pagina (con eager loading del banco)
    bank_accounts = (
        db.query(BankAccount)
        .options(joinedload(BankAccount.bank))
        .filter(
            BankAccount.company_id == company.id,
            BankAccount.is_active == True,
            BankAccount.show_in_pdf == True,
            BankAccount.deleted_at.is_(None),
        )
        .all()
    )
    cuentas_bancarias_list = [
        {
            "banco": ba.bank.name if ba.bank else "Banco",
            "codigo": ba.bank.code if ba.bank else "",
            "logo": ba.bank.logo if ba.bank and getattr(ba.bank, "logo", None) else "",
            "numero_cuenta": ba.account_number,
            "cci": ba.cci_number or "",
            "moneda": ba.currency,
        }
        for ba in bank_accounts
    ]
    pie_pagina_data = payload.pie_pagina or {}
    if cuentas_bancarias_list and "cuentas_bancarias" not in pie_pagina_data:
        pie_pagina_data["cuentas_bancarias"] = cuentas_bancarias_list
    elif (
        isinstance(pie_pagina_data.get("cuentas_bancarias"), list)
        and cuentas_bancarias_list
    ):
        logo_by_account = {
            c["numero_cuenta"]: c["logo"]
            for c in cuentas_bancarias_list
            if c.get("logo")
        }
        for cb in pie_pagina_data["cuentas_bancarias"]:
            if isinstance(cb, dict) and not cb.get("logo"):
                acc_num = cb.get("numero_cuenta") or cb.get("account_number")
                if acc_num in logo_by_account:
                    cb["logo"] = logo_by_account[acc_num]

    # 6. Manejo de Anticipos y deducción sobre base imponible / IGV / total
    is_advance = payload.is_advance
    has_deductions = bool(payload.applied_advances)

    if payload.applied_advances:
        adv_total_sum = sum(
            (Decimal(str(adv.amount)) for adv in payload.applied_advances), Decimal("0")
        )
        if total_igv > Decimal("0"):
            adv_base_sum = adv_total_sum / Decimal("1.18")
        else:
            adv_base_sum = adv_total_sum

        # Descontar anticipo sobre base sin redondeo intermedio y recalcular IGV y total desde esa base exacta
        if total_doc >= adv_total_sum:
            total_taxable = max(Decimal("0"), total_taxable - adv_base_sum)
            total_igv = (
                (total_taxable * Decimal("0.18"))
                if total_igv > Decimal("0")
                else Decimal("0")
            )
            total_doc = (
                total_taxable
                + total_exonerated
                + total_unaffected
                + total_exportation
                + total_igv
            )

    advance_total = total_doc if is_advance else Decimal("0.00")
    advance_balance = total_doc if is_advance else Decimal("0.00")

    detraction_dict = (
        payload.detraction.model_dump(mode="json") if payload.detraction else None
    )
    if detraction_dict and detraction_dict.get("amount") is not None:
        detraction_dict["amount"] = float(round(float(detraction_dict["amount"])))

    now_pe = now_peru()
    new_doc = Document(
        company_id=company.id,
        is_test_mode=payload.is_test_mode,
        type_code=payload.type_code,
        operation_type=payload.operation_type,
        series=series,
        correlative=correlative,
        issue_date=payload.issue_date,
        issue_time=payload.issue_time or now_pe.strftime("%H:%M:%S"),
        due_date=payload.due_date,
        currency=payload.currency,
        payment_method=payload.payment_method,
        installments=(
            [i.model_dump(mode="json") for i in payload.installments]
            if payload.installments
            else None
        ),
        detraction=detraction_dict,
        retention=payload.retention,
        prepayments=payload.prepayments,
        related_documents=payload.related_documents,
        note_data=payload.note.model_dump() if payload.note else None,
        observations=observations,
        purchase_order=purchase_order,
        pie_pagina=pie_pagina_data,
        company_logo=company.logo_url,
        is_advance=is_advance,
        advance_total=advance_total,
        advance_balance=advance_balance,
        has_deductions=has_deductions,
        client_doc_type=payload.client.doc_type,
        client_doc_number=payload.client.doc_number.strip(),
        client_name=payload.client.name.strip(),
        client_address=payload.client.address,
        client_email=payload.client.email,
        seller_name=payload.seller_name,
        employee_id=payload.employee_id,
        total_taxable=total_taxable,
        total_igv=total_igv,
        total=total_doc,
        status="pending",
        created_at=now_pe,
    )
    db.add(new_doc)
    db.flush()

    created_items = []
    advance_suffix = "****Pago Anticipado***"
    for it in items_to_create:
        desc = (it.description or "").strip()
        if is_advance and advance_suffix not in desc:
            desc = f"{desc} {advance_suffix}".strip()
        doc_item = DocumentItem(
            document_id=new_doc.id,
            internal_code=it.internal_code,
            description=desc,
            unit_code=it.unit_code,
            quantity=it.quantity,
            unit_value=it.unit_value,
            unit_price=it.unit_price,
            igv_type=it.igv_type,
            igv_amount=it.igv_amount,
            total=it.total,
        )
        db.add(doc_item)
        created_items.append(doc_item)
    new_doc.items = created_items

    # 7. Registrar deducción de anticipos en Hania
    applied_advances_for_haniafacs = []
    if payload.applied_advances:
        for adv in payload.applied_advances:
            amount = adv.amount
            orig_doc_haniafacs_id = None
            if adv.advance_document_id:
                orig_adv = (
                    db.query(Document)
                    .filter(Document.id == adv.advance_document_id)
                    .first()
                )
                if orig_adv:
                    if orig_adv.advance_balance < amount:
                        raise HTTPException(
                            status_code=400,
                            detail=f"El monto a aplicar ({amount}) supera el saldo disponible del anticipo {orig_adv.document_number} ({orig_adv.advance_balance})",
                        )
                    orig_adv.advance_balance = max(
                        Decimal("0.00"), orig_adv.advance_balance - amount
                    )
                    orig_doc_haniafacs_id = orig_adv.facturador_document_id

            applied_entry = AppliedAdvance(
                document_id=new_doc.id,
                advance_document_id=adv.advance_document_id,
                advance_type_code=adv.type_code,
                advance_series=adv.series.upper(),
                advance_correlative=str(adv.correlative),
                advance_issue_date=adv.issue_date,
                amount=amount,
                description=adv.description
                or f"Deducción anticipo {adv.series}-{adv.correlative}",
            )
            db.add(applied_entry)

            applied_advances_for_haniafacs.append(
                {
                    "advance_document_id": orig_doc_haniafacs_id,
                    "type_code": adv.type_code,
                    "series": adv.series.upper(),
                    "correlative": adv.correlative,
                    "amount": float(amount),
                    "description": adv.description,
                    "issue_date": str(adv.issue_date) if adv.issue_date else None,
                }
            )

    # 8. Reversión de anticipos si es Nota de Crédito por anulación (motivo 01)
    if payload.type_code == "07" and payload.note and payload.note.code == "01":
        aff_series = payload.note.affected_series.upper()
        aff_corr = payload.note.affected_correlative
        affected_doc = (
            db.query(Document)
            .filter(
                Document.company_id == company.id,
                Document.series == aff_series,
                Document.correlative == aff_corr,
            )
            .first()
        )

        if affected_doc:
            prior_applieds = (
                db.query(AppliedAdvance)
                .filter(
                    AppliedAdvance.document_id == affected_doc.id,
                    AppliedAdvance.is_reversed == False,
                )
                .all()
            )
            for pa in prior_applieds:
                if pa.advance_document_id:
                    orig_adv = (
                        db.query(Document)
                        .filter(Document.id == pa.advance_document_id)
                        .first()
                    )
                    if orig_adv:
                        orig_adv.advance_balance += pa.amount
                pa.is_reversed = True

    # Actualizar correlativo registrado de la serie (reutilizando series_record)
    if series_record:
        series_record.correlative_current = max(
            series_record.correlative_current, correlative
        )

    # 9. Enviar a Haniafacs API (con enlace inmediato al PDF)
    try:
        haniafacs_company_id = await resolve_haniafacs_company_id(
            db, company, payload.is_test_mode
        )
    except HaniafacsLinkError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    haniafacs_payload = {
        "company_id": haniafacs_company_id,
        "external_id": str(new_doc.id),
        "is_test": payload.is_test_mode,
        "type_code": payload.type_code,
        "operation_type": payload.operation_type,
        "series": series,
        "correlative": correlative,
        "issue_date": str(payload.issue_date),
        "issue_time": new_doc.issue_time,
        "due_date": str(payload.due_date) if payload.due_date else None,
        "currency": payload.currency,
        "payment_method": payload.payment_method.lower(),
        "installments": (
            [i.model_dump(mode="json") for i in payload.installments]
            if payload.installments
            else None
        ),
        "detraction": detraction_dict,
        "retention": payload.retention,
        "prepayments": payload.prepayments,
        "related_documents": payload.related_documents,
        "purchase_order": purchase_order,
        "plate_number": payload.plate_number,
        "observations": observations,
        "pie_pagina": pie_pagina_data,
        "company_logo": company.logo_url,
        "is_advance": is_advance,
        "applied_advances": (
            applied_advances_for_haniafacs if applied_advances_for_haniafacs else None
        ),
        "note": payload.note.model_dump() if payload.note else None,
        "client": {
            "doc_type": payload.client.doc_type,
            "doc_number": payload.client.doc_number.strip(),
            "name": payload.client.name.strip(),
            "address": payload.client.address,
            "email": payload.client.email,
        },
        "totals": {
            "taxable": float(total_taxable),
            "unaffected": float(total_unaffected),
            "exonerated": float(total_exonerated),
            "free": float(total_free),
            "exportation": float(total_exportation),
            "igv": float(total_igv),
            "icbper": 0.0,
            "discount": 0.0,
            "total": float(total_doc),
        },
        "items": [
            {
                "internal_code": it.internal_code,
                "description": it.description,
                "unit_code": it.unit_code,
                "quantity": float(it.quantity),
                "unit_value": float(it.unit_value),
                "unit_price": float(it.unit_price),
                "igv_type": it.igv_type,
                "igv_amount": float(it.igv_amount),
                "total": float(it.total),
            }
            for it in created_items
        ],
    }

    result = await haniafacs_client.send_document(haniafacs_payload)
    if result.get("error"):
        err_code = result.get("status_code", 502)
        new_doc.status = "error" if err_code >= 500 else "rejected"
        new_doc.sunat_description = result.get(
            "message", "Error de comunicación o validación con Haniafacs API"
        )
        db.commit()
        raise_haniafacs_error(result)

    doc_data = result.get("data", {})
    haniafacs_id = doc_data.get("id")
    if haniafacs_id:
        new_doc.facturador_document_id = str(haniafacs_id)
        # Tomar links inmediatos devueltos por Haniafacs
        links = doc_data.get("links", {})
        fallback_urls = file_urls("documents", str(haniafacs_id))
        raw_pdf = links.get("pdf") or fallback_urls["pdf_url"]
        raw_xml = links.get("xml") or fallback_urls["xml_url"]
        raw_cdr = links.get("cdr") or fallback_urls["cdr_url"]
        new_doc.pdf_url = raw_pdf.replace("hhttp://", "http://")
        new_doc.xml_url = raw_xml.replace("hhttp://", "http://")
        new_doc.cdr_url = raw_cdr.replace("hhttp://", "http://")

    if new_doc.status == "pending":
        haniafacs_status = doc_data.get("status", "pending")
        new_doc.status = map_status(haniafacs_status)
        if new_doc.status == "accepted":
            new_doc.sunat_code = "0"
            new_doc.sunat_description = doc_data.get(
                "sunat_description", "Aceptado por SUNAT"
            )
        else:
            new_doc.sunat_code = "0"
            new_doc.sunat_description = (
                "Comprobante emitido y encolado para procesamiento en Haniafacs."
            )

    db.commit()
    return new_doc


@router.post("/{document_id}/sync-status", response_model=DocumentOut)
async def sync_document_status(
    document_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Consulta el estado actualizado del comprobante directamente en Haniafacs API."""
    doc = db.query(Document).filter(Document.id == document_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Comprobante no encontrado")

    if not doc.facturador_document_id:
        return doc

    res = await haniafacs_client.get_document(doc.facturador_document_id)
    if res.get("error"):
        raise HTTPException(
            status_code=502,
            detail=res.get("message", "No se pudo consultar el estado en Haniafacs"),
        )

    data = res.get("data", {})
    if data:
        haniafacs_status = data.get("status")
        if haniafacs_status:
            doc.status = map_status(haniafacs_status)
        sunat_info = data.get("sunat") or {}
        if data.get("sunat_code") or sunat_info.get("code"):
            doc.sunat_code = str(data.get("sunat_code") or sunat_info.get("code"))
        if data.get("sunat_description") or sunat_info.get("description"):
            doc.sunat_description = data.get("sunat_description") or sunat_info.get(
                "description"
            )
        if data.get("sunat_notes") or sunat_info.get("notes"):
            doc.sunat_notes = data.get("sunat_notes") or sunat_info.get("notes")
        links = data.get("links") or {}
        if links.get("pdf"):
            doc.pdf_url = links["pdf"]
        if links.get("xml"):
            doc.xml_url = links["xml"]
        if links.get("cdr"):
            doc.cdr_url = links["cdr"]
        db.commit()
        db.refresh(doc)

    return doc


@router.post("/{document_id}/void", response_model=DocumentOut)
async def void_document(
    document_id: int,
    payload: DocumentVoidRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = db.query(Document).filter(Document.id == document_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Comprobante no encontrado")

    if doc.status == "voided":
        raise HTTPException(
            status_code=400, detail="El comprobante ya se encuentra anulado"
        )

    # Si es una factura que aplicó anticipos y se anula, revertir el saldo de los anticipos
    prior_advances = (
        db.query(AppliedAdvance)
        .filter(
            AppliedAdvance.document_id == doc.id,
            AppliedAdvance.is_reversed == False,
        )
        .all()
    )
    for adv in prior_advances:
        if adv.advance_document_id:
            orig_adv = (
                db.query(Document)
                .filter(Document.id == adv.advance_document_id)
                .first()
            )
            if orig_adv:
                orig_adv.advance_balance += adv.amount
        adv.is_reversed = True

    # Invocar anulación en Haniafacs API
    if doc.facturador_document_id:
        result = await haniafacs_client.void_document(
            doc.facturador_document_id, payload.reason
        )
        if result.get("error"):
            raise_haniafacs_error(result)

    now_pe = now_peru()
    doc.status = "voided"
    doc.void_reason = payload.reason
    doc.voided_at = now_pe
    db.commit()
    db.refresh(doc)
    return doc
