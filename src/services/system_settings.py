"""Gestión de parámetros globales de Hania persistidos en BD con respaldo en .env."""

from datetime import datetime, timezone
from typing import Dict, Optional
from sqlalchemy.orm import Session
from src.core.config import settings
from src.core.database import SessionLocal
from src.models.system_setting import SystemSetting

KEY_API_KEY = "facturador_api_key"
KEY_WEBHOOK_URL = "webhook_url"
KEY_WEBHOOK_SECRET = "webhook_secret"
KEY_EMAIL_NOTIFICATIONS_ACTIVE = "email_notifications_active"
KEY_SEND_TO_CLIENT_EMAIL = "send_to_client_email"

_CACHE: Dict[str, Optional[str]] = {}
_CACHE_LOADED: bool = False


def invalidate_settings_cache() -> None:
    global _CACHE, _CACHE_LOADED
    _CACHE = {}
    _CACHE_LOADED = False


def _load_cache(db: Optional[Session] = None, force: bool = False) -> Dict[str, Optional[str]]:
    global _CACHE, _CACHE_LOADED
    if _CACHE_LOADED and not force:
        return _CACHE

    owns_session = db is None
    session = db or SessionLocal()
    try:
        rows = session.query(SystemSetting).all()
        _CACHE = {row.key: row.value for row in rows}
        _CACHE_LOADED = True
    except Exception:
        # Si la tabla aún no existe o hay fallo transitorio, usar respaldo de .env sin bloquear la app
        _CACHE = {}
    finally:
        if owns_session:
            try:
                session.close()
            except Exception:
                pass
    return _CACHE


def _parse_bool(raw: Optional[str], default: bool = True) -> bool:
    if raw is None or raw == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "si", "on")


def get_effective_api_key(db: Optional[Session] = None) -> str:
    cache = _load_cache(db=db)
    val = (cache.get(KEY_API_KEY) or "").strip()
    return val or (settings.API_KEY_FACTURADOR or "").strip()


def get_effective_webhook_url(
    fallback_base_url: Optional[str] = None, db: Optional[Session] = None
) -> str:
    cache = _load_cache(db=db)
    val = (cache.get(KEY_WEBHOOK_URL) or "").strip()
    if val:
        return val
    return (settings.HANIA_WEBHOOK_URL or fallback_base_url or "").strip()


def get_effective_webhook_secret(db: Optional[Session] = None) -> str:
    cache = _load_cache(db=db)
    val = (cache.get(KEY_WEBHOOK_SECRET) or "").strip()
    return val or (settings.WEBHOOK_SECRET or "").strip()


def get_effective_email_flags(db: Optional[Session] = None) -> Dict[str, bool]:
    cache = _load_cache(db=db)
    return {
        "email_notifications_active": _parse_bool(
            cache.get(KEY_EMAIL_NOTIFICATIONS_ACTIVE), default=True
        ),
        "send_to_client_email": _parse_bool(
            cache.get(KEY_SEND_TO_CLIENT_EMAIL), default=True
        ),
    }


def save_settings(db: Session, values: Dict[str, Optional[str]]) -> None:
    now = datetime.now(timezone.utc)
    for k, v in values.items():
        existing = db.query(SystemSetting).filter(SystemSetting.key == k).first()
        if existing:
            existing.value = v
            existing.updated_at = now
        else:
            db.add(SystemSetting(key=k, value=v, updated_at=now))
    db.commit()
    _load_cache(db=db, force=True)
