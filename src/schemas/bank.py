from typing import Optional
from datetime import datetime
from pydantic import BaseModel, ConfigDict

class BankCreate(BaseModel):
    code: str
    name: str
    logo: Optional[str] = None
    is_national: bool = False


class BankUpdate(BaseModel):
    code: Optional[str] = None
    name: Optional[str] = None
    logo: Optional[str] = None
    is_national: Optional[bool] = None
    is_active: Optional[bool] = None


class BankOut(BaseModel):
    id: int
    code: str
    name: str
    logo: Optional[str] = None
    is_national: bool = False
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class BankAccountBase(BaseModel):
    bank_id: int
    account_type: str = "corriente" # corriente, ahorros, detraccion
    currency: str = "PEN" # PEN, USD
    account_number: str
    cci_number: Optional[str] = None
    alias: Optional[str] = None
    is_detraction: bool = False
    show_in_pdf: bool = True
    is_default: bool = False


class BankAccountCreate(BankAccountBase):
    company_id: int


class BankAccountUpdate(BaseModel):
    bank_id: Optional[int] = None
    account_type: Optional[str] = None
    currency: Optional[str] = None
    account_number: Optional[str] = None
    cci_number: Optional[str] = None
    alias: Optional[str] = None
    is_detraction: Optional[bool] = None
    show_in_pdf: Optional[bool] = None
    is_default: Optional[bool] = None
    is_active: Optional[bool] = None


class BankAccountOut(BankAccountBase):
    id: int
    company_id: int
    is_active: bool
    created_at: datetime
    bank: Optional[BankOut] = None

    model_config = ConfigDict(from_attributes=True)
