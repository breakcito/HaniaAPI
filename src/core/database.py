import json
import time
import threading
from decimal import Decimal
from datetime import date, datetime
from typing import Generator
import pymysql
from sqlalchemy import create_engine, event
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from src.core.config import settings

_connect_lock = threading.Lock()
_IDLE_PING_THRESHOLD_SECONDS = 10.0


def _json_serializer(obj):
    return json.dumps(
        obj,
        default=lambda o: float(o) if isinstance(o, Decimal) else o.isoformat() if isinstance(o, (date, datetime)) else str(o)
    )


def _create_connection():
    # Serializar la creación de nuevas conexiones TCP hacia el servidor MySQL remoto
    # para evitar que ráfagas simultáneas de paquetes SYN sean bloqueadas por el firewall.
    with _connect_lock:
        return pymysql.connect(
            host=settings.DB_HOST,
            port=settings.DB_PORT,
            user=settings.DB_USERNAME,
            password=settings.DB_PASSWORD,
            database=settings.DB_DATABASE,
            charset="utf8mb4",
            connect_timeout=10,
            read_timeout=20,
            write_timeout=20,
        )


engine = create_engine(
    "mysql+pymysql://",
    creator=_create_connection,
    pool_pre_ping=False,
    pool_reset_on_return=None,
    pool_recycle=900,
    pool_size=4,
    max_overflow=0,
    pool_timeout=30,
    json_serializer=_json_serializer,
)


@event.listens_for(engine, "connect")
def _on_connect(dbapi_connection, connection_record):
    connection_record.info["last_used"] = time.monotonic()


@event.listens_for(engine, "checkin")
def _on_checkin(dbapi_connection, connection_record):
    if dbapi_connection is not None:
        connection_record.info["last_used"] = time.monotonic()


@event.listens_for(engine, "checkout")
def _on_checkout(dbapi_connection, connection_record, connection_proxy):
    now = time.monotonic()
    last_used = connection_record.info.get("last_used", 0.0)
    # Solo hacer ping si la conexión estuvo inactiva >= 10s (0ms de overhead en ráfagas activas)
    if (now - last_used) >= _IDLE_PING_THRESHOLD_SECONDS:
        try:
            dbapi_connection.ping(reconnect=True)
            connection_record.info["last_used"] = time.monotonic()
        except Exception as exc:
            raise DisconnectionError("MySQL connection lost while idle") from exc

SessionLocal = sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)

Base = declarative_base()


def warm_db_pool(connections_count: int = 4) -> None:
    """Pre-abre conexiones en el pool de forma secuencial para evitar latencia en frío."""
    conns = []
    try:
        for _ in range(connections_count):
            conns.append(engine.raw_connection())
    except Exception:
        pass
    finally:
        for c in conns:
            try:
                c.close()
            except Exception:
                pass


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
