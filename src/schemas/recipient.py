from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field


class RecipientCreate(BaseModel):
    doc_type: str = "6"
    doc_number: str = Field(..., min_length=8, max_length=15)
    name: str = Field(..., min_length=2, max_length=255)
    address: Optional[str] = None
    ubigeo: Optional[str] = None
    department: Optional[str] = None
    province: Optional[str] = None
    district: Optional[str] = None
    email: Optional[str] = None


class RecipientOut(BaseModel):
    id: int
    doc_type: str
    doc_number: str
    name: str
    address: Optional[str] = None
    ubigeo: Optional[str] = None
    department: Optional[str] = None
    province: Optional[str] = None
    district: Optional[str] = None
    email: Optional[str] = None
    is_active: bool = True
    created_at: datetime

    class Config:
        from_attributes = True
