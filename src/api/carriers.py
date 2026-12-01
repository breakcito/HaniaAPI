from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session
from src.core.database import get_db
from src.core.deps import get_current_user
from src.core.datetime_peru import now_peru
from src.models.user import User
from src.models.carrier import Carrier
from src.schemas.carrier import CarrierCreate, CarrierUpdate, CarrierOut

router = APIRouter(prefix="/carriers", tags=["Transportistas GRE"])


@router.get("", response_model=List[CarrierOut])
def list_carriers(
    query: Optional[str] = Query(None, description="Buscar por RUC o razón social"),
    include_inactive: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    q = db.query(Carrier)
    if not include_inactive:
        q = q.filter(Carrier.is_active == True)
    if query:
        pattern = f"%{query.strip()}%"
        q = q.filter((Carrier.ruc.ilike(pattern)) | (Carrier.name.ilike(pattern)))
    return q.order_by(Carrier.is_default.desc(), Carrier.name.asc()).all()


@router.post("", response_model=CarrierOut, status_code=status.HTTP_201_CREATED)
def create_carrier(
    payload: CarrierCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    ruc = payload.ruc.strip()
    existing = db.query(Carrier).filter(Carrier.ruc == ruc).first()
    if existing:
        existing.name = payload.name.strip()
        if payload.mtc_registration:
            existing.mtc_registration = payload.mtc_registration.strip().upper()
        if payload.is_default:
            db.query(Carrier).filter(Carrier.id != existing.id).update({"is_default": False})
            existing.is_default = True
        existing.is_active = True
        existing.deleted_at = None
        existing.updated_at = now_peru()
        db.commit()
        db.refresh(existing)
        return existing

    if payload.is_default:
        db.query(Carrier).update({"is_default": False})

    carrier = Carrier(
        ruc=ruc,
        name=payload.name.strip(),
        mtc_registration=payload.mtc_registration.strip().upper() if payload.mtc_registration else None,
        is_default=payload.is_default,
        is_active=True,
    )
    db.add(carrier)
    db.commit()
    db.refresh(carrier)
    return carrier


@router.put("/{carrier_id}", response_model=CarrierOut)
def update_carrier(
    carrier_id: int,
    payload: CarrierUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    carrier = db.query(Carrier).filter(Carrier.id == carrier_id).first()
    if not carrier:
        raise HTTPException(status_code=404, detail="Transportista no encontrado")

    update_data = payload.model_dump(exclude_unset=True)
    if update_data.get("is_default"):
        db.query(Carrier).filter(Carrier.id != carrier.id).update({"is_default": False})
    if "ruc" in update_data and update_data["ruc"]:
        update_data["ruc"] = update_data["ruc"].strip()
    if "name" in update_data and update_data["name"]:
        update_data["name"] = update_data["name"].strip()
    if "mtc_registration" in update_data:
        update_data["mtc_registration"] = (
            update_data["mtc_registration"].strip().upper()
            if update_data["mtc_registration"]
            else None
        )

    for k, v in update_data.items():
        setattr(carrier, k, v)
    carrier.updated_at = now_peru()
    db.commit()
    db.refresh(carrier)
    return carrier


@router.delete("/{carrier_id}")
def delete_carrier(
    carrier_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    carrier = db.query(Carrier).filter(Carrier.id == carrier_id).first()
    if not carrier:
        raise HTTPException(status_code=404, detail="Transportista no encontrado")
    carrier.is_active = False
    carrier.deleted_at = now_peru()
    db.commit()
    return {"message": "Transportista desactivado con éxito", "id": carrier_id}
