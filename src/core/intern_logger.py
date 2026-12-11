"""Logger estructurado interno en formato JSONL diario (zona horaria America/Lima)."""

from __future__ import annotations

import json
import re
import threading
from contextvars import ContextVar, Token
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.core.datetime_peru import PERU_TZ, today_peru

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
LOGS_DIR = PROJECT_ROOT / "logs"

MAX_STR_LEN = 4000
_TRUNC_SUFFIX = "... [truncated]"

_DATE_FILE_RE = re.compile(r"^intern-(\d{4}-\d{2}-\d{2})\.jsonl$")
_DATE_STR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_SENSITIVE_EXACT_KEYS = frozenset(
    {
        "password",
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "facturador_api_key",
        "authorization",
        "x-api-key",
        "x_api_key",
        "sol_pass",
        "client_secret",
        "webhook_secret",
        "certificate_pass",
        "secret_key",
    }
)
_SENSITIVE_SUBSTRINGS = ("password", "secret", "api_key", "access_token", "sol_pass")

_WRITE_LOCK = threading.Lock()

_request_id_var: ContextVar[Optional[str]] = ContextVar("intern_request_id", default=None)
_user_id_var: ContextVar[Optional[int]] = ContextVar("intern_user_id", default=None)
_company_id_var: ContextVar[Optional[int]] = ContextVar("intern_company_id", default=None)


def bind_log_context(
    *,
    request_id: Optional[str] = None,
    user_id: Optional[int] = None,
    company_id: Optional[int] = None,
) -> Dict[str, Token]:
    tokens: Dict[str, Token] = {}
    if request_id is not None:
        tokens["request_id"] = _request_id_var.set(request_id)
    if user_id is not None:
        tokens["user_id"] = _user_id_var.set(user_id)
    if company_id is not None:
        tokens["company_id"] = _company_id_var.set(company_id)
    return tokens


def reset_log_context(tokens: Dict[str, Token]) -> None:
    if "request_id" in tokens:
        _request_id_var.reset(tokens["request_id"])
    if "user_id" in tokens:
        _user_id_var.reset(tokens["user_id"])
    if "company_id" in tokens:
        _company_id_var.reset(tokens["company_id"])


def set_context_user_id(user_id: Optional[int]) -> None:
    if user_id is not None:
        _user_id_var.set(user_id)


def _is_sensitive_key(key: str) -> bool:
    norm = key.strip().lower()
    norm_underscore = norm.replace("-", "_")
    if norm in _SENSITIVE_EXACT_KEYS or norm_underscore in _SENSITIVE_EXACT_KEYS:
        return True
    return any(sub in norm_underscore for sub in _SENSITIVE_SUBSTRINGS)


def _truncate_str(value: str) -> str:
    if len(value) <= MAX_STR_LEN:
        return value
    keep = MAX_STR_LEN - len(_TRUNC_SUFFIX)
    return value[:keep] + _TRUNC_SUFFIX


def sanitize_value(value: Any, *, _depth: int = 0) -> Any:
    """Sanitiza recursivamente secretos y trunca strings mayores a 4000 caracteres."""
    if _depth > 10:
        return "[MAX_DEPTH]"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, bytes):
        try:
            decoded = value.decode("utf-8", errors="replace")
        except Exception:
            decoded = repr(value)
        return _truncate_str(decoded)
    if isinstance(value, str):
        return _truncate_str(value)
    if isinstance(value, Exception):
        return _truncate_str(f"{type(value).__name__}: {value}")
    if isinstance(value, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                cleaned[key_str] = "[REDACTED]"
            else:
                cleaned[key_str] = sanitize_value(v, _depth=_depth + 1)
        return cleaned
    if isinstance(value, (list, tuple, set)):
        return [sanitize_value(item, _depth=_depth + 1) for item in value]
    return _truncate_str(str(value))


def log_intern(
    *,
    level: str = "INFO",
    channel: str = "system",
    event: str = "event",
    message: str = "",
    request_id: Optional[str] = None,
    user_id: Optional[int] = None,
    company_id: Optional[int] = None,
    document_number: Optional[str] = None,
    status_code: Optional[int] = None,
    duration_ms: Optional[float] = None,
    context: Optional[Any] = None,
    logs_dir: Optional[Path] = None,
) -> None:
    """Escribe de forma thread-safe un evento estructurado en logs/intern-YYYY-MM-DD.jsonl."""
    try:
        target_dir = logs_dir or LOGS_DIR
        now_pe = datetime.now(PERU_TZ)
        file_date = now_pe.strftime("%Y-%m-%d")
        file_path = target_dir / f"intern-{file_date}.jsonl"

        eff_request_id = request_id if request_id is not None else _request_id_var.get()
        eff_user_id = user_id if user_id is not None else _user_id_var.get()
        eff_company_id = company_id if company_id is not None else _company_id_var.get()

        entry: Dict[str, Any] = {
            "timestamp": now_pe.isoformat(timespec="milliseconds"),
            "level": (level or "INFO").upper(),
            "channel": channel or "system",
            "event": event or "event",
            "message": _truncate_str(str(message or "")),
            "request_id": eff_request_id,
            "user_id": eff_user_id,
            "company_id": eff_company_id,
            "document_number": document_number,
            "status_code": status_code,
            "duration_ms": round(float(duration_ms), 2) if duration_ms is not None else None,
            "context": sanitize_value(context) if context is not None else None,
        }
        line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"

        with _WRITE_LOCK:
            target_dir.mkdir(parents=True, exist_ok=True)
            with file_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except Exception:
        # El logger interno nunca debe interrumpir el flujo de negocio
        pass


def list_log_dates(logs_dir: Optional[Path] = None) -> List[str]:
    """Retorna las fechas disponibles (YYYY-MM-DD) ordenadas de más reciente a más antigua."""
    target_dir = logs_dir or LOGS_DIR
    if not target_dir.exists() or not target_dir.is_dir():
        return []
    dates: List[str] = []
    for item in target_dir.iterdir():
        if not item.is_file():
            continue
        m = _DATE_FILE_RE.match(item.name)
        if m:
            dates.append(m.group(1))
    dates.sort(reverse=True)
    return dates


def query_logs(
    *,
    date: Optional[str] = None,
    level: Optional[str] = None,
    channel: Optional[str] = None,
    document_number: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    logs_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Consulta y filtra logs JSONL de una fecha dada (más recientes primero)."""
    target_dir = logs_dir or LOGS_DIR
    target_date = (date or "").strip() or today_peru().strftime("%Y-%m-%d")
    if not _DATE_STR_RE.match(target_date):
        raise ValueError("Formato de fecha inválido; use YYYY-MM-DD")

    file_path = target_dir / f"intern-{target_date}.jsonl"
    if not file_path.exists() or not file_path.is_file():
        return {
            "date": target_date,
            "total": 0,
            "limit": limit,
            "offset": offset,
            "items": [],
        }

    lvl_filter = level.strip().upper() if level and level.strip() else None
    chn_filter = channel.strip().lower() if channel and channel.strip() else None
    doc_filter = document_number.strip().lower() if document_number and document_number.strip() else None
    search_filter = search.strip().lower() if search and search.strip() else None

    matched: List[Dict[str, Any]] = []
    with file_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except Exception:
                continue
            if not isinstance(record, dict):
                continue

            if lvl_filter and str(record.get("level") or "").upper() != lvl_filter:
                continue
            if chn_filter and str(record.get("channel") or "").lower() != chn_filter:
                continue
            if doc_filter:
                rec_doc = str(record.get("document_number") or "").lower()
                if doc_filter not in rec_doc:
                    continue
            if search_filter:
                haystack = " ".join(
                    [
                        str(record.get("event") or ""),
                        str(record.get("message") or ""),
                        str(record.get("document_number") or ""),
                        str(record.get("request_id") or ""),
                        str(record.get("channel") or ""),
                        json.dumps(record.get("context"), ensure_ascii=False, default=str)
                        if record.get("context") is not None
                        else "",
                    ]
                ).lower()
                if search_filter not in haystack:
                    continue

            matched.append(record)

    matched.reverse()
    total = len(matched)
    safe_offset = max(0, offset)
    safe_limit = max(1, limit)
    items = matched[safe_offset : safe_offset + safe_limit]

    return {
        "date": target_date,
        "total": total,
        "limit": safe_limit,
        "offset": safe_offset,
        "items": items,
    }
