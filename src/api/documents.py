import logging
from typing import List, Optional, Dict, Any, Tuple
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from src.core.datetime_peru import now_peru, parse_iso_date
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func
from src.core.database import get_db
from src.core.deps import get_current_user
from src.core.intern_logger import log_intern
from src.models.user import User
from src.models.company import Company
from src.models.client import Client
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
    clean_file_url,
    map_status,
    file_urls,
    raise_haniafacs_error,
)
from src.services.facturador.sync import (
    sync_document_status_from_facturador,
    reverse_applied_advances_for_document,
    FacturadorSyncError,
)

logger = logging.getLogger("hania_api.documents")
router = APIRouter(prefix="/documents", tags=["Comprobantes Electrónicos"])

TWO_DEC = Decimal("0.01")
IGV_RATE = Decimal("0.18")
IGV_FACTOR = Decimal("1.18")

DEFAULT_INVOICE_OBSERVATION = (
    "DOLARES:BANCO BBVA 0011-0249-0100223354 CCI:011-249-000100223354-00 "
    "/CONTRATO <digitar aqui>/ REF.TMHB<digitar aqui> TN/REF tms <DIGITAR AQUi>"
)


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DEC, rounding=ROUND_HALF_UP)


def _deduct_advances_proportionally(
    total_taxable: Decimal,
    total_exonerated: Decimal,
    total_unaffected: Decimal,
    total_exportation: Decimal,
    total_igv: Decimal,
    adv_total_sum: Decimal,
    total_icbper: Decimal = Decimal("0.00"),
    total_discount: Decimal = Decimal("0.00"),
) -> Tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Descuenta anticipos con precisión Decimal ROUND_HALF_UP en facturas gravadas, no gravadas o mixtas."""
    total_doc = max(
        Decimal("0.00"),
        _q2(
            total_taxable
            + total_exonerated
            + total_unaffected
            + total_exportation
            + total_igv
            + total_icbper
            - total_discount
        ),
    )
    if adv_total_sum > total_doc:
        raise HTTPException(
            status_code=422,
            detail=(
                f"El total de anticipos aplicados ({_q2(adv_total_sum)}) supera "
                f"el importe total del comprobante ({total_doc})."
            ),
        )

    if adv_total_sum <= Decimal("0"):
        return (
            _q2(total_taxable),
            _q2(total_exonerated),
            _q2(total_unaffected),
            _q2(total_exportation),
            _q2(total_igv),
            total_doc,
        )

    taxable_gross = total_taxable + total_igv
    non_taxable_total = total_exonerated + total_unaffected + total_exportation
    buckets_gross_total = taxable_gross + non_taxable_total

    effective_adv = min(adv_total_sum, buckets_gross_total)
    extra_adv_offset = max(Decimal("0.00"), adv_total_sum - effective_adv)

    if non_taxable_total <= Decimal("0") and taxable_gross > Decimal("0"):
        taxable_adv_gross = effective_adv
        non_taxable_adv = Decimal("0")
    elif taxable_gross <= Decimal("0") and non_taxable_total > Decimal("0"):
        taxable_adv_gross = Decimal("0")
        non_taxable_adv = effective_adv
    elif buckets_gross_total > Decimal("0"):
        taxable_adv_gross = _q2(effective_adv * taxable_gross / buckets_gross_total)
        if taxable_adv_gross > taxable_gross:
            taxable_adv_gross = taxable_gross
        non_taxable_adv = effective_adv - taxable_adv_gross
        if non_taxable_adv > non_taxable_total:
            excess = non_taxable_adv - non_taxable_total
            non_taxable_adv = non_taxable_total
            taxable_adv_gross = min(taxable_gross, taxable_adv_gross + excess)
    else:
        taxable_adv_gross = Decimal("0")
        non_taxable_adv = Decimal("0")

    if taxable_adv_gross > Decimal("0"):
        adv_base = taxable_adv_gross / IGV_FACTOR
        total_taxable = max(Decimal("0.00"), _q2(total_taxable - adv_base))
        total_igv = _q2(total_taxable * IGV_RATE)
    else:
        total_taxable = _q2(total_taxable)
        total_igv = _q2(total_igv)

    if non_taxable_adv > Decimal("0") and non_taxable_total > Decimal("0"):
        rem_non_tax = non_taxable_adv
        exo_share = min(
            total_exonerated,
            rem_non_tax,
            _q2(non_taxable_adv * total_exonerated / non_taxable_total),
        )
        rem_non_tax -= exo_share
        unaff_share = min(
            total_unaffected,
            rem_non_tax,
            _q2(non_taxable_adv * total_unaffected / non_taxable_total),
        )
        rem_non_tax -= unaff_share
        exp_share = min(total_exportation, rem_non_tax)
        rem_non_tax -= exp_share

        if rem_non_tax > Decimal("0"):
            for avail, name in (
                (total_exonerated - exo_share, "exo"),
                (total_unaffected - unaff_share, "unaff"),
                (total_exportation - exp_share, "exp"),
            ):
                if avail > Decimal("0") and rem_non_tax > Decimal("0"):
                    take = min(avail, rem_non_tax)
                    if name == "exo":
                        exo_share += take
                    elif name == "unaff":
                        unaff_share += take
                    else:
                        exp_share += take
                    rem_non_tax -= take

        total_exonerated = max(Decimal("0.00"), _q2(total_exonerated - exo_share))
        total_unaffected = max(Decimal("0.00"), _q2(total_unaffected - unaff_share))
        total_exportation = max(Decimal("0.00"), _q2(total_exportation - exp_share))
    else:
        total_exonerated = _q2(total_exonerated)
        total_unaffected = _q2(total_unaffected)
        total_exportation = _q2(total_exportation)

    final_total = max(
        Decimal("0.00"),
        _q2(
            total_taxable
            + total_exonerated
            + total_unaffected
            + total_exportation
            + total_igv
            + total_icbper
            - total_discount
            - extra_adv_offset
        ),
    )
    return (
        total_taxable,
        total_exonerated,
        total_unaffected,
        total_exportation,
        total_igv,
        final_total,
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
        codes = [c.strip() for c in type_code.split(",") if c.strip()]
        if len(codes) == 1:
            q = q.filter(Document.type_code == codes[0])
        elif len(codes) > 1:
            q = q.filter(Document.type_code.in_(codes))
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
    is_test_mode: Optional[bool] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Lista anticipos aceptados disponibles con saldo para un cliente y entorno en específico."""
    effective_test_mode = False if is_test_mode is None else is_test_mode
    advances = (
        db.query(Document)
        .filter(
            Document.company_id == company_id,
            Document.client_doc_number == client_doc_number.strip(),
            Document.is_advance == True,
            Document.status == "accepted",
            Document.is_test_mode == effective_test_mode,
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
                "is_test_mode": adv.is_test_mode,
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

    # Resolver empresa emisora en Haniafacs ANTES de abrir mutaciones locales
    try:
        haniafacs_company_id = await resolve_haniafacs_company_id(
            db, company, payload.is_test_mode
        )
    except HaniafacsLinkError as exc:
        log_intern(
            level="WARNING",
            channel="documents",
            event="document_company_link_error",
            message=str(exc),
            user_id=current_user.id,
            company_id=company.id,
        )
        raise HTTPException(status_code=400, detail=str(exc))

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

    # 2. Calcular totales a partir de los ítems SIN redondeo intermedio
    total_taxable = Decimal("0")
    total_exonerated = Decimal("0")
    total_unaffected = Decimal("0")
    total_exportation = Decimal("0")
    total_free = Decimal("0")
    total_icbper = Decimal("0")

    FREE_IGV_TYPES = {
        "11", "12", "13", "14", "15", "16", "21",
        "31", "32", "33", "34", "35", "36", "37",
    }

    items_to_create = list(payload.items)
    item_attributes_list: List[Optional[Dict[str, Any]]] = []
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

        attrs = dict(it.attributes) if it.attributes else None
        item_attributes_list.append(attrs)
        if attrs:
            if attrs.get("icbper_amount") is not None:
                total_icbper += Decimal(str(attrs["icbper_amount"]))
            elif attrs.get("icbper"):
                factor = Decimal(str(attrs.get("factor_icbper") or "0.50"))
                total_icbper += Decimal(str(it.quantity)) * factor

    total_igv = (
        _q2(total_taxable * IGV_RATE)
        if total_taxable > Decimal("0")
        else Decimal("0.00")
    )
    total_free = _q2(total_free)
    total_icbper = _q2(total_icbper)
    total_discount = _q2(Decimal(str(payload.total_discount or 0)))

    # 3. Manejo de Anticipos y deducción proporcional con Decimal ROUND_HALF_UP
    is_advance = payload.is_advance
    has_deductions = bool(payload.applied_advances)

    if payload.applied_advances:
        adv_total_sum = sum(
            (Decimal(str(adv.amount)) for adv in payload.applied_advances),
            Decimal("0"),
        )
        (
            total_taxable,
            total_exonerated,
            total_unaffected,
            total_exportation,
            total_igv,
            total_doc,
        ) = _deduct_advances_proportionally(
            total_taxable,
            total_exonerated,
            total_unaffected,
            total_exportation,
            total_igv,
            adv_total_sum,
            total_icbper=total_icbper,
            total_discount=total_discount,
        )
    else:
        total_taxable = _q2(total_taxable)
        total_exonerated = _q2(total_exonerated)
        total_unaffected = _q2(total_unaffected)
        total_exportation = _q2(total_exportation)
        total_doc = max(
            Decimal("0.00"),
            _q2(
                total_taxable
                + total_exonerated
                + total_unaffected
                + total_exportation
                + total_igv
                + total_icbper
                - total_discount
            ),
        )

    advance_total = total_doc if is_advance else Decimal("0.00")
    advance_balance = total_doc if is_advance else Decimal("0.00")

    # 4. Guardar/actualizar cliente en la libreta si no existía
    existing_client = (
        db.query(Client)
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
                ubigeo=payload.client.ubigeo,
                department=payload.client.department,
                province=payload.client.province,
                district=payload.client.district,
            )
        )
    else:
        if payload.client.ubigeo and not existing_client.ubigeo:
            existing_client.ubigeo = payload.client.ubigeo
        if payload.client.department and not existing_client.department:
            existing_client.department = payload.client.department
        if payload.client.province and not existing_client.province:
            existing_client.province = payload.client.province
        if payload.client.district and not existing_client.district:
            existing_client.district = payload.client.district

    # 5. Observaciones y orden de compra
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

    # 6. Cuentas bancarias visibles en PDF para pie_pagina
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
    pie_pagina_data = dict(payload.pie_pagina) if payload.pie_pagina else {}
    pie_pagina_data.pop("_meta", None)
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

    # Guardar metadatos sin columna propia en pie_pagina["_meta"]
    doc_meta: Dict[str, Any] = {}
    if total_icbper > Decimal("0"):
        doc_meta["total_icbper"] = float(total_icbper)
    client_location = {
        k: v
        for k, v in {
            "ubigeo": payload.client.ubigeo,
            "department": payload.client.department,
            "province": payload.client.province,
            "district": payload.client.district,
        }.items()
        if v
    }
    if client_location:
        doc_meta["client_location"] = client_location
    if any(a is not None for a in item_attributes_list):
        doc_meta["item_attributes"] = item_attributes_list

    pie_pagina_to_save = dict(pie_pagina_data)
    if doc_meta:
        pie_pagina_to_save["_meta"] = doc_meta

    # Detracción redondeada al entero más cercano según normativa SUNAT (ROUND_HALF_UP)
    detraction_dict = (
        payload.detraction.model_dump(mode="json") if payload.detraction else None
    )
    if detraction_dict:
        if detraction_dict.get("amount") is not None:
            det_amount = Decimal(str(detraction_dict["amount"])).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
            detraction_dict["amount"] = float(det_amount)
        if detraction_dict.get("exchange_rate") is None and payload.exchange_rate is not None:
            detraction_dict["exchange_rate"] = float(payload.exchange_rate)

    establishment_code = (company.establishment_code or "0000").strip()[:4].zfill(4)
    now_pe = now_peru()
    new_doc = Document(
        company_id=company.id,
        is_test_mode=payload.is_test_mode,
        type_code=payload.type_code,
        operation_type=payload.operation_type,
        establishment_code=establishment_code,
        series=series,
        correlative=correlative,
        issue_date=parse_iso_date(payload.issue_date),
        issue_time=payload.issue_time or now_pe.strftime("%H:%M:%S"),
        due_date=parse_iso_date(payload.due_date),
        currency=payload.currency,
        exchange_rate=payload.exchange_rate,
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
        plate_number=payload.plate_number.strip() if payload.plate_number and payload.plate_number.strip() else None,
        extra_fields=payload.extra_fields,
        pie_pagina=pie_pagina_to_save,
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
        total_unaffected=total_unaffected,
        total_exonerated=total_exonerated,
        total_free=total_free,
        total_exportation=total_exportation,
        total_igv=total_igv,
        total_discount=total_discount,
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

    # 7. Registrar deducción de anticipos en Hania (en la misma transacción aún sin commit)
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
                        db.rollback()
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"El monto a aplicar ({amount}) supera el saldo disponible "
                                f"del anticipo {orig_adv.document_number} ({orig_adv.advance_balance})"
                            ),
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
                advance_issue_date=parse_iso_date(adv.issue_date),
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
            reverse_applied_advances_for_document(db, affected_doc.id)

    # Actualizar correlativo registrado de la serie (sin commit hasta confirmar en Haniafacs)
    if series_record:
        series_record.correlative_current = max(
            series_record.correlative_current, correlative
        )

    db.flush()

    haniafacs_payload: Dict[str, Any] = {
        "company_id": haniafacs_company_id,
        "external_id": str(new_doc.id),
        "is_test": payload.is_test_mode,
        "type_code": payload.type_code,
        "operation_type": payload.operation_type,
        "establishment_code": establishment_code,
        "series": series,
        "correlative": correlative,
        "issue_date": str(payload.issue_date),
        "issue_time": new_doc.issue_time,
        "due_date": str(payload.due_date) if payload.due_date else None,
        "currency": payload.currency,
        "exchange_rate": float(payload.exchange_rate) if payload.exchange_rate is not None else None,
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
        "plate_number": payload.plate_number.strip() if payload.plate_number and payload.plate_number.strip() else None,
        "extra_fields": payload.extra_fields,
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
            "ubigeo": payload.client.ubigeo,
            "department": payload.client.department,
            "province": payload.client.province,
            "district": payload.client.district,
        },
        "totals": {
            "taxable": float(total_taxable),
            "unaffected": float(total_unaffected),
            "exonerated": float(total_exonerated),
            "free": float(total_free),
            "exportation": float(total_exportation),
            "igv": float(total_igv),
            "icbper": float(total_icbper),
            "discount": float(total_discount),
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
                "attributes": item_attributes_list[idx],
            }
            for idx, it in enumerate(created_items)
        ],
    }

    # 9. Enviar a Haniafacs API; si falla, hacer rollback para no dejar saldo/correlativo/NC inconsistentes
    result = await haniafacs_client.send_document(haniafacs_payload)
    if result.get("error"):
        doc_num = new_doc.document_number
        db.rollback()
        log_intern(
            level="ERROR" if result.get("status_code", 502) >= 500 else "WARNING",
            channel="documents",
            event="document_send_failed",
            message=f"Fallo emitiendo comprobante {doc_num} en Haniafacs: {result.get('message')}",
            user_id=current_user.id,
            company_id=company.id,
            document_number=doc_num,
            status_code=result.get("status_code"),
            context={"response": result},
        )
        raise_haniafacs_error(result)

    doc_data = result.get("data", {}) or {}
    haniafacs_id = doc_data.get("id")
    if haniafacs_id:
        new_doc.facturador_document_id = str(haniafacs_id)
        links = doc_data.get("links", {}) or {}
        fallback_urls = file_urls("documents", str(haniafacs_id))
        new_doc.pdf_url = clean_file_url(links.get("pdf") or fallback_urls["pdf_url"])
        new_doc.xml_url = clean_file_url(links.get("xml") or fallback_urls["xml_url"])
        new_doc.cdr_url = clean_file_url(links.get("cdr") or fallback_urls["cdr_url"])

    haniafacs_status = doc_data.get("status", "pending")
    new_doc.status = map_status(haniafacs_status)
    sunat_info = doc_data.get("sunat") or {}
    raw_sunat_code = doc_data.get("sunat_code") or sunat_info.get("code")
    raw_sunat_desc = doc_data.get("sunat_description") or sunat_info.get("description")
    if new_doc.status == "accepted":
        new_doc.sunat_code = str(raw_sunat_code) if raw_sunat_code is not None else "0"
        new_doc.sunat_description = raw_sunat_desc or "Aceptado por SUNAT"
    else:
        new_doc.sunat_code = str(raw_sunat_code) if raw_sunat_code is not None else None
        new_doc.sunat_description = raw_sunat_desc or (
            "Comprobante emitido y encolado para procesamiento en Haniafacs."
        )

    db.commit()
    db.refresh(new_doc)
    log_intern(
        level="INFO",
        channel="documents",
        event="document_created",
        message=f"Comprobante {new_doc.document_number} emitido con estado {new_doc.status}",
        user_id=current_user.id,
        company_id=company.id,
        document_number=new_doc.document_number,
        context={
            "document_id": new_doc.id,
            "type_code": new_doc.type_code,
            "facturador_document_id": new_doc.facturador_document_id,
            "status": new_doc.status,
            "total": float(new_doc.total),
        },
    )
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

    try:
        await sync_document_status_from_facturador(db, doc, raise_on_error=True)
    except FacturadorSyncError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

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
    if doc.status == "void_pending":
        raise HTTPException(
            status_code=400,
            detail="El comprobante ya tiene una solicitud de anulación en proceso",
        )

    if not doc.facturador_document_id:
        if doc.status == "accepted":
            raise HTTPException(
                status_code=422,
                detail="No se puede anular localmente un comprobante aceptado sin ID en el facturador.",
            )
        logger.info(
            "Anulando localmente comprobante %s (id=%s, estado=%s) sin ID en facturador.",
            doc.document_number,
            doc.id,
            doc.status,
        )
        reverse_applied_advances_for_document(db, doc.id)
        doc.status = "voided"
        doc.void_reason = payload.reason
        doc.voided_at = now_peru()
        db.commit()
        db.refresh(doc)
        log_intern(
            level="INFO",
            channel="documents",
            event="document_voided_local",
            message=f"Comprobante {doc.document_number} anulado localmente (sin ID en facturador).",
            user_id=current_user.id,
            company_id=doc.company_id,
            document_number=doc.document_number,
            context={"document_id": doc.id, "reason": payload.reason},
        )
        return doc

    # Invocar anulación en Haniafacs API primero
    result = await haniafacs_client.void_document(
        doc.facturador_document_id, payload.reason
    )
    if result.get("error"):
        log_intern(
            level="WARNING" if result.get("status_code", 502) < 500 else "ERROR",
            channel="documents",
            event="document_void_failed",
            message=f"Fallo anulando comprobante {doc.document_number}: {result.get('message')}",
            user_id=current_user.id,
            company_id=doc.company_id,
            document_number=doc.document_number,
            status_code=result.get("status_code"),
            context={"document_id": doc.id, "response": result},
        )
        raise_haniafacs_error(result)

    remote_status = (((result.get("data") or {}).get("status")) or "void_pending").lower()
    if remote_status == "voided":
        doc.status = "voided"
        doc.void_reason = payload.reason
        doc.voided_at = now_peru()
        reverse_applied_advances_for_document(db, doc.id)
    else:
        doc.status = "void_pending"
        doc.void_reason = payload.reason

    db.commit()
    db.refresh(doc)
    log_intern(
        level="INFO",
        channel="documents",
        event="document_void_requested" if doc.status == "void_pending" else "document_voided",
        message=f"Comprobante {doc.document_number} marcado como {doc.status}",
        user_id=current_user.id,
        company_id=doc.company_id,
        document_number=doc.document_number,
        context={"document_id": doc.id, "reason": payload.reason, "status": doc.status},
    )
    return doc
