from typing import List, Optional
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session
from src.core.database import get_db
from src.core.datetime_peru import now_peru
from src.core.deps import get_current_user
from src.models.user import User
from src.models.establishment import Establishment
from src.models.company import Company
from src.services.facturador.company_link import sync_company_to_haniafacs, try_auto_link
from src.schemas.establishment import EstablishmentCreate, EstablishmentUpdate, EstablishmentOut

router = APIRouter(prefix="/establishments", tags=["Establecimientos y Locales Anexos"])


async def _sync_company_establishment_code(db: Session, entity_type: str, entity_id: int) -> None:
    """Hania es la fuente de los establecimientos: el código SUNAT del establecimiento principal
    de la empresa se guarda en la empresa y se replica a Haniafacs (cbc:AddressTypeCode del XML)."""
    if entity_type != "company":
        return
    company = db.query(Company).filter(Company.id == entity_id).first()
    if not company:
        return
    primary = (
        db.query(Establishment)
        .filter(
            Establishment.entity_type == "company",
            Establishment.entity_id == entity_id,
            Establishment.is_active == True,
            Establishment.is_primary == True,
        )
        .first()
    )
    code = ((primary.code if primary else None) or "0000").strip()[:4].zfill(4)
    if company.establishment_code != code:
        company.establishment_code = code
        db.commit()
    try:
        haniafacs_id = await try_auto_link(db, company)
        if haniafacs_id:
            await sync_company_to_haniafacs(company, haniafacs_id)
    except Exception:
        pass


@router.get("", response_model=List[EstablishmentOut])
def list_establishments(
    entity_type: Optional[str] = Query(None, description="Tipo de entidad: company, client, supplier"),
    entity_id: Optional[int] = Query(None, description="ID de la entidad"),
    include_inactive: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    q = db.query(Establishment)
    if not include_inactive:
        q = q.filter(Establishment.is_active == True)
    if entity_type:
        q = q.filter(Establishment.entity_type == entity_type)
    if entity_id:
        q = q.filter(Establishment.entity_id == entity_id)
    return q.order_by(Establishment.is_primary.desc(), Establishment.code.asc()).all()

@router.get("/{establishment_id}", response_model=EstablishmentOut)
def get_establishment(
    establishment_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    est = db.query(Establishment).filter(Establishment.id == establishment_id).first()
    if not est:
        raise HTTPException(status_code=404, detail="Establecimiento no encontrado")
    return est

@router.post("", response_model=EstablishmentOut, status_code=status.HTTP_201_CREATED)
async def create_establishment(
    payload: EstablishmentCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if payload.is_primary:
        # Desactivar is_primary previo de la misma entidad
        db.query(Establishment).filter(
            Establishment.entity_type == payload.entity_type,
            Establishment.entity_id == payload.entity_id,
            Establishment.is_primary == True
        ).update({"is_primary": False})

    est = Establishment(
        entity_type=payload.entity_type,
        entity_id=payload.entity_id,
        code=payload.code.strip() if payload.code else "0000",
        description=payload.description.strip(),
        address=payload.address.strip(),
        ubigeo=payload.ubigeo.strip(),
        department=payload.department.strip() if payload.department else None,
        province=payload.province.strip() if payload.province else None,
        district=payload.district.strip() if payload.district else None,
        is_primary=payload.is_primary,
        is_active=True,
    )
    db.add(est)
    db.commit()
    db.refresh(est)
    await _sync_company_establishment_code(db, est.entity_type, est.entity_id)
    db.refresh(est)
    return est

@router.put("/{establishment_id}", response_model=EstablishmentOut)
async def update_establishment(
    establishment_id: int,
    payload: EstablishmentUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    est = db.query(Establishment).filter(Establishment.id == establishment_id).first()
    if not est:
        raise HTTPException(status_code=404, detail="Establecimiento no encontrado")

    update_data = payload.model_dump(exclude_unset=True)
    if update_data.get("is_primary"):
        db.query(Establishment).filter(
            Establishment.entity_type == est.entity_type,
            Establishment.entity_id == est.entity_id,
            Establishment.id != est.id,
            Establishment.is_primary == True,
        ).update({"is_primary": False})

    for field in ("code", "description", "address", "ubigeo", "department", "province", "district"):
        if field in update_data and isinstance(update_data[field], str):
            update_data[field] = update_data[field].strip()

    for key, value in update_data.items():
        setattr(est, key, value)

    db.commit()
    db.refresh(est)
    await _sync_company_establishment_code(db, est.entity_type, est.entity_id)
    db.refresh(est)
    return est

@router.delete("/{establishment_id}", status_code=status.HTTP_200_OK)
async def delete_establishment(
    establishment_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    est = db.query(Establishment).filter(Establishment.id == establishment_id).first()
    if not est:
        raise HTTPException(status_code=404, detail="Establecimiento no encontrado")

    est.is_active = False
    est.deleted_at = now_peru()
    db.commit()
    await _sync_company_establishment_code(db, est.entity_type, est.entity_id)
    return {"message": "Establecimiento desactivado correctamente", "id": establishment_id}
