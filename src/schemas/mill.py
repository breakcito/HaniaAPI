from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field


class MillCreate(BaseModel):
    ruc: str = Field(..., min_length=8, max_length=15)
    name: str = Field(..., min_length=2, max_length=255)
    address: str = Field(..., min_length=3, max_length=300)
    ubigeo: str = Field(..., min_length=6, max_length=6)
    department: Optional[str] = None
    province: Optional[str] = None
    district: Optional[str] = None


class MillOut(BaseModel):
    id: int
    ruc: str
    name: str
    address: str
    ubigeo: str
    department: Optional[str] = None
    province: Optional[str] = None
    district: Optional[str] = None
    is_active: bool = True
    created_at: datetime

    class Config:
        from_attributes = True
