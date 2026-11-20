from sqlalchemy import Column, Integer, String, Boolean, DateTime
from src.core.database import Base
from src.core.datetime_peru import now_peru


class Recipient(Base):
    __tablename__ = "recipients"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    doc_type = Column(String(2), default="6", nullable=False)  # 6=RUC, 1=DNI, 4=CE
    doc_number = Column(String(15), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    address = Column(String(300), nullable=True)
    ubigeo = Column(String(6), nullable=True)
    department = Column(String(50), nullable=True)
    province = Column(String(50), nullable=True)
    district = Column(String(50), nullable=True)
    email = Column(String(255), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False, index=True)
    created_at = Column(DateTime, default=now_peru, nullable=False)
    deleted_at = Column(DateTime, nullable=True)
