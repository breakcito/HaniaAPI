import json
from decimal import Decimal
from datetime import date, datetime
from typing import Generator
from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from sqlalchemy.pool import NullPool
from src.core.config import settings


def _json_serializer(obj):
    return json.dumps(
        obj,
        default=lambda o: float(o) if isinstance(o, Decimal) else o.isoformat() if isinstance(o, (date, datetime)) else str(o)
    )


# NullPool: abre conexión solo durante la petición y la cierra al terminar (igual que PHP/Laravel),
# evitando conexiones inactivas colgadas o cortadas por el servidor MySQL remoto.
engine = create_engine(
    settings.SQLALCHEMY_DATABASE_URI,
    poolclass=NullPool,
    connect_args={
        "connect_timeout": 5,
        "read_timeout": 10,
        "write_timeout": 10,
    },
    json_serializer=_json_serializer,
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)

Base = declarative_base()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        raise
    finally:
        db.close()
