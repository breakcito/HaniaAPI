from datetime import datetime
from typing import Optional
from pydantic import BaseModel, ConfigDict, Field


class CarrierBase(BaseModel):
    ruc: str = Field(..., min_length=11, max_length=15)
    name: str = Field(..., min_length=2, max_length=255)
    mtc_registration: Optional[str] = Field(None, max_length=50)
    is_default: bool = False


class CarrierCreate(CarrierBase):
    pass


class CarrierUpdate(BaseModel):
    ruc: Optional[str] = None
    name: Optional[str] = None
    mtc_registration: Optional[str] = None
    is_default: Optional[bool] = None
    is_active: Optional[bool] = None


class CarrierOut(CarrierBase):
    id: int
    is_active: bool
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)
