from sqlalchemy import Column, Integer, String, Boolean, DateTime
from src.core.database import Base
from src.core.datetime_peru import now_peru


class Carrier(Base):
    __tablename__ = "carriers"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    ruc = Column(String(15), unique=True, index=True, nullable=False)
    name = Column(String(255), nullable=False)
    mtc_registration = Column(String(50), nullable=True)  # Último N° Registro MTC utilizado
    is_default = Column(Boolean, default=False, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False, index=True)
    created_at = Column(DateTime, default=now_peru, nullable=False)
    updated_at = Column(DateTime, default=now_peru, onupdate=now_peru, nullable=False)
    deleted_at = Column(DateTime, nullable=True)
