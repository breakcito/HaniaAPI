from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session
from src.core.database import get_db
from src.core.datetime_peru import now_peru
from src.core.deps import get_current_user
from src.models.user import User
from src.models.recipient import Recipient
from src.schemas.recipient import RecipientCreate, RecipientOut

router = APIRouter(prefix="/recipients", tags=["Destinatarios de Guías"])


@router.get("", response_model=List[RecipientOut])
def list_recipients(
    search: Optional[str] = Query(None),
    include_inactive: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    q = db.query(Recipient)
    if not include_inactive:
        q = q.filter(Recipient.is_active == True)
    if search:
        pattern = f"%{search}%"
        q = q.filter(
            (Recipient.name.ilike(pattern)) | (Recipient.doc_number.ilike(pattern))
        )
    return q.order_by(Recipient.name.asc()).all()


@router.post("", response_model=RecipientOut, status_code=status.HTTP_201_CREATED)
def create_recipient(
    payload: RecipientCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    clean_doc = payload.doc_number.strip()
    existing = (
        db.query(Recipient)
        .filter(Recipient.doc_number == clean_doc, Recipient.is_active == True)
        .first()
    )
    if existing:
        existing.name = payload.name.strip()
        existing.address = payload.address.strip() if payload.address else existing.address
        existing.ubigeo = payload.ubigeo.strip() if payload.ubigeo else existing.ubigeo
        existing.department = payload.department or existing.department
        existing.province = payload.province or existing.province
        existing.district = payload.district or existing.district
        existing.email = payload.email or existing.email
        db.commit()
        db.refresh(existing)
        return existing

    rec = Recipient(
        doc_type=payload.doc_type,
        doc_number=clean_doc,
        name=payload.name.strip(),
        address=payload.address.strip() if payload.address else None,
        ubigeo=payload.ubigeo.strip() if payload.ubigeo else None,
        department=payload.department,
        province=payload.province,
        district=payload.district,
        email=payload.email,
        is_active=True,
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return rec


@router.delete("/{recipient_id}", status_code=status.HTTP_200_OK)
def delete_recipient(
    recipient_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    rec = db.query(Recipient).filter(Recipient.id == recipient_id).first()
    if not rec:
        raise HTTPException(status_code=404, detail="Destinatario no encontrado")
    rec.is_active = False
    rec.deleted_at = now_peru()
    db.commit()
    return {"message": "Destinatario desactivado correctamente", "id": recipient_id}
