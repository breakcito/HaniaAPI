from typing import List, Optional
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session, joinedload
from src.core.database import get_db
from src.core.deps import get_current_user
from src.models.user import User
from src.models.company import Company
from src.models.bank import Bank, BankAccount
from src.schemas.bank import (
    BankCreate,
    BankUpdate,
    BankOut,
    BankAccountCreate,
    BankAccountUpdate,
    BankAccountOut,
)

router = APIRouter(tags=["Bancos y Cuentas Bancarias"])


def _bank_priority(bank: Bank) -> tuple:
    """Prioriza BBVA y Banco de la Nación en la parte superior del listado."""
    code = (bank.code or "").upper()
    name = (bank.name or "").upper()
    if code == "BBVA" or "BBVA" in name:
        return (0, name)
    if code == "BN" or bank.is_national or "NACION" in name or "NACIÓN" in name:
        return (1, name)
    return (2, name)


# ==========================================
# Catálogo de Bancos
# ==========================================
@router.get("/banks", response_model=List[BankOut])
def list_banks(
    include_inactive: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Lista las entidades bancarias y financieras habilitadas en el sistema (BBVA y BN primero)."""
    q = db.query(Bank)
    if not include_inactive:
        q = q.filter(Bank.is_active == True)
    banks = q.all()
    banks.sort(key=_bank_priority)
    return banks


@router.post("/banks", response_model=BankOut, status_code=status.HTTP_201_CREATED)
def create_bank(
    payload: BankCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Registra una nueva entidad bancaria con su logo (SVG/base64/URL)."""
    code = payload.code.strip().upper()
    existing = db.query(Bank).filter(Bank.code == code).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Ya existe un banco registrado con el código {code}")

    bank = Bank(
        code=code,
        name=payload.name.strip(),
        logo=payload.logo.strip() if payload.logo else None,
        is_national=payload.is_national,
        is_active=True,
    )
    db.add(bank)
    db.commit()
    db.refresh(bank)
    return bank


@router.put("/banks/{bank_id}", response_model=BankOut)
def update_bank(
    bank_id: int,
    payload: BankUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Actualiza los datos o el logo de una entidad bancaria."""
    bank = db.query(Bank).filter(Bank.id == bank_id).first()
    if not bank:
        raise HTTPException(status_code=404, detail="Entidad bancaria no encontrada")

    update_data = payload.model_dump(exclude_unset=True)
    if "code" in update_data and update_data["code"]:
        update_data["code"] = update_data["code"].strip().upper()
    if "name" in update_data and update_data["name"]:
        update_data["name"] = update_data["name"].strip()
    if "logo" in update_data:
        update_data["logo"] = update_data["logo"].strip() if update_data["logo"] else None

    for key, value in update_data.items():
        setattr(bank, key, value)

    db.commit()
    db.refresh(bank)
    return bank


@router.delete("/banks/{bank_id}")
def delete_bank(
    bank_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Desactiva lógicamente una entidad bancaria."""
    bank = db.query(Bank).filter(Bank.id == bank_id).first()
    if not bank:
        raise HTTPException(status_code=404, detail="Entidad bancaria no encontrada")
    bank.is_active = False
    db.commit()
    return {"message": "Entidad bancaria desactivada con éxito", "id": bank_id}


# ==========================================
# Cuentas Bancarias Empresariales
# ==========================================
@router.get("/bank-accounts", response_model=List[BankAccountOut])
def list_bank_accounts(
    company_id: Optional[int] = Query(None, description="Filtrar por empresa"),
    account_type: Optional[str] = Query(None, description="corriente, ahorros, detraccion"),
    currency: Optional[str] = Query(None, description="PEN, USD"),
    is_detraction: Optional[bool] = Query(None, description="Filtrar cuentas de detracción del Banco de la Nación"),
    include_inactive: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Lista las cuentas bancarias de la empresa (detracciones, cuentas corrientes, etc.)."""
    q = db.query(BankAccount).options(joinedload(BankAccount.bank))
    if not include_inactive:
        q = q.filter(BankAccount.is_active == True)
    if company_id is not None:
        q = q.filter(BankAccount.company_id == company_id)
    if account_type:
        q = q.filter(BankAccount.account_type == account_type)
    if currency:
        q = q.filter(BankAccount.currency == currency.upper())
    if is_detraction is not None:
        q = q.filter(BankAccount.is_detraction == is_detraction)

    return q.order_by(BankAccount.is_default.desc(), BankAccount.id.asc()).all()


@router.post("/bank-accounts", response_model=BankAccountOut, status_code=status.HTTP_201_CREATED)
def create_bank_account(
    payload: BankAccountCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Registra una nueva cuenta bancaria para la empresa."""
    company = db.query(Company).filter(Company.id == payload.company_id, Company.is_active == True).first()
    if not company:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")

    bank = db.query(Bank).filter(Bank.id == payload.bank_id, Bank.is_active == True).first()
    if not bank:
        raise HTTPException(status_code=404, detail="Entidad bancaria no válida")

    # Si es cuenta de detracción, debe ser Banco de la Nación o banco nacional y en Soles (PEN)
    if payload.is_detraction:
        if not (bank.is_national or bank.code == "BN" or "naci" in bank.name.lower()):
            raise HTTPException(status_code=400, detail="Las cuentas de detracción deben pertenecer al Banco de la Nación")
        if payload.currency.upper() != "PEN":
            raise HTTPException(status_code=400, detail="Las cuentas de detracción deben estar en Soles (PEN)")

    # Si es cuenta por defecto, desmarcar otras cuentas de la misma moneda y tipo
    if payload.is_default:
        db.query(BankAccount).filter(
            BankAccount.company_id == payload.company_id,
            BankAccount.currency == payload.currency,
            BankAccount.account_type == payload.account_type,
        ).update({"is_default": False})

    new_account = BankAccount(
        company_id=payload.company_id,
        bank_id=payload.bank_id,
        account_type=payload.account_type,
        currency=payload.currency.upper(),
        account_number=payload.account_number.strip(),
        cci_number=payload.cci_number.strip() if payload.cci_number else None,
        alias=payload.alias.strip() if payload.alias else None,
        is_detraction=payload.is_detraction,
        show_in_pdf=payload.show_in_pdf,
        is_default=payload.is_default,
        is_active=True,
    )
    db.add(new_account)
    db.commit()
    return (
        db.query(BankAccount)
        .options(joinedload(BankAccount.bank))
        .filter(BankAccount.id == new_account.id)
        .first()
    )


@router.put("/bank-accounts/{account_id}", response_model=BankAccountOut)
def update_bank_account(
    account_id: int,
    payload: BankAccountUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Actualiza la información de una cuenta bancaria empresarial."""
    account = db.query(BankAccount).filter(BankAccount.id == account_id).first()
    if not account:
        raise HTTPException(status_code=404, detail="Cuenta bancaria no encontrada")

    update_data = payload.model_dump(exclude_unset=True)
    if "is_default" in update_data and update_data["is_default"]:
        db.query(BankAccount).filter(
            BankAccount.company_id == account.company_id,
            BankAccount.currency == (payload.currency or account.currency),
            BankAccount.account_type == (payload.account_type or account.account_type),
            BankAccount.id != account.id,
        ).update({"is_default": False})

    for key, value in update_data.items():
        setattr(account, key, value)

    account.updated_at = datetime.now(timezone.utc)
    db.commit()
    return (
        db.query(BankAccount)
        .options(joinedload(BankAccount.bank))
        .filter(BankAccount.id == account.id)
        .first()
    )


@router.delete("/bank-accounts/{account_id}")
def delete_bank_account(
    account_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Eliminación lógica de una cuenta bancaria."""
    account = db.query(BankAccount).filter(BankAccount.id == account_id).first()
    if not account:
        raise HTTPException(status_code=404, detail="Cuenta bancaria no encontrada")

    account.is_active = False
    account.deleted_at = datetime.now(timezone.utc)
    db.commit()
    return {"message": "Cuenta bancaria eliminada lógicamente con éxito", "id": account_id}
