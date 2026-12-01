import time
from typing import Dict, Tuple, Optional
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.exc import OperationalError
from src.core.database import SessionLocal, engine
from src.core.security import decode_access_token
from src.models.user import User

security_scheme = HTTPBearer(auto_error=False)

_USER_CACHE: Dict[int, Tuple[float, User]] = {}
_USER_CACHE_TTL = 300.0


def invalidate_user_cache(user_id: Optional[int] = None) -> None:
    if user_id is None:
        _USER_CACHE.clear()
    else:
        _USER_CACHE.pop(int(user_id), None)


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security_scheme),
) -> User:
    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No autenticado. Por favor inicie sesión.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = credentials.credentials
    user_id = decode_access_token(token)
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido o expirado.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        uid = int(user_id)
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido o expirado.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    now = time.monotonic()
    cached = _USER_CACHE.get(uid)
    if cached and (now - cached[0]) < _USER_CACHE_TTL:
        return cached[1]

    for attempt in range(2):
        db = SessionLocal()
        try:
            user = db.query(User).filter(User.id == uid, User.is_active == True).first()
            if not user:
                _USER_CACHE.pop(uid, None)
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Usuario no encontrado o inactivo.",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            db.expunge(user)
            _USER_CACHE[uid] = (now, user)
            return user
        except OperationalError:
            db.close()
            if attempt == 0:
                engine.dispose()
                continue
            raise
        finally:
            db.close()
