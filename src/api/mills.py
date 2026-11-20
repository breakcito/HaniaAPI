from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session
from src.core.database import get_db
from src.core.datetime_peru import now_peru
from src.core.deps import get_current_user
from src.models.user import User
from src.models.mill import Mill
from src.schemas.mill import MillCreate, MillOut

router = APIRouter(prefix="/mills", tags=["Catálogo de Molinos"])


@router.get("", response_model=List[MillOut])
def list_mills(
    search: Optional[str] = Query(None),
    include_inactive: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    q = db.query(Mill)
    if not include_inactive:
        q = q.filter(Mill.is_active == True)
    if search:
        pattern = f"%{search}%"
        q = q.filter((Mill.name.ilike(pattern)) | (Mill.ruc.ilike(pattern)))
    return q.order_by(Mill.name.asc()).all()


@router.post("", response_model=MillOut, status_code=status.HTTP_201_CREATED)
def create_mill(
    payload: MillCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    mill = Mill(
        ruc=payload.ruc.strip(),
        name=payload.name.strip(),
        address=payload.address.strip(),
        ubigeo=payload.ubigeo.strip(),
        department=payload.department,
        province=payload.province,
        district=payload.district,
        is_active=True,
    )
    db.add(mill)
    db.commit()
    db.refresh(mill)
    return mill


@router.delete("/{mill_id}", status_code=status.HTTP_200_OK)
def delete_mill(
    mill_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    mill = db.query(Mill).filter(Mill.id == mill_id).first()
    if not mill:
        raise HTTPException(status_code=404, detail="Molino no encontrado")
    mill.is_active = False
    mill.deleted_at = now_peru()
    db.commit()
    return {"message": "Molino desactivado correctamente", "id": mill_id}
