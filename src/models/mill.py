from sqlalchemy import Column, Integer, String, Boolean, DateTime
from src.core.database import Base
from src.core.datetime_peru import now_peru


class Mill(Base):
    __tablename__ = "mills"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    ruc = Column(String(15), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    address = Column(String(300), nullable=False)
    ubigeo = Column(String(6), nullable=False)
    department = Column(String(50), nullable=True)
    province = Column(String(50), nullable=True)
    district = Column(String(50), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False, index=True)
    created_at = Column(DateTime, default=now_peru, nullable=False)
    deleted_at = Column(DateTime, nullable=True)
