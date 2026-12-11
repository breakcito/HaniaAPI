"""Utilidades para interpretar las respuestas de Haniafacs API."""

from typing import Any, Dict
from fastapi import HTTPException
from src.core.config import settings

# Estados diferenciados de Haniafacs -> estados de Hania
_STATUS_MAP = {
    "draft": "pending",
    "pending": "pending",
    "processing": "processing",
    "sending": "sending",
    "waiting_sunat": "sending",
    "accepted": "accepted",
    "rejected": "rejected",
    "void_pending": "void_pending",
    "voided": "voided",
    "error": "error",
    "failed": "error",
}


def clean_file_url(url: Any) -> str | None:
    """Normaliza enlaces devueltos por Haniafacs corrigiendo prefijos malformados."""
    if not url:
        return None
    return str(url).replace("hhttp://", "http://")


def map_status(haniafacs_status: str) -> str:
    """Mapea estados diferenciados según el ciclo de procesamiento y respuesta de SUNAT."""
    return _STATUS_MAP.get((haniafacs_status or "").lower(), "pending")


def file_urls(resource: str, haniafacs_id: str) -> Dict[str, str]:
    """Enlaces de descarga en Haniafacs. `resource` = 'documents' | 'despatches'."""
    base = f"{settings.API_FACTURADOR_URL}/api/v1/{resource}/{haniafacs_id}"
    return {
        "pdf_url": f"{base}/pdf",
        "xml_url": f"{base}/xml",
        "cdr_url": f"{base}/cdr",
    }


def sanitize_error_text(
    raw: Any, fallback: str = "Ocurrió un error al procesar la solicitud."
) -> str:
    """Convierte respuestas JSON/listas/errores técnicos en texto plano legible para el usuario."""
    import json
    import re

    if raw is None:
        return fallback
    if isinstance(raw, list):
        parts = [sanitize_error_text(item, "") for item in raw]
        joined = " | ".join(p for p in parts if p)
        return joined or fallback
    if isinstance(raw, dict):
        for key in ("detail", "message", "error", "msg", "description"):
            val = raw.get(key)
            if val and not isinstance(val, bool):
                return sanitize_error_text(val, fallback)
        if "errors" in raw:
            return sanitize_error_text(raw["errors"], fallback)
        vals = [sanitize_error_text(v, "") for v in raw.values() if v]
        joined = " | ".join(p for p in vals if p)
        return joined or fallback

    text = str(raw).strip()
    if not text:
        return fallback

    # Si el texto contiene un JSON embebido al final (ej: "Error (422): {\"message\": \"...\"}")
    json_match = re.search(r"(\{.*\}|\[.*\])$", text, re.DOTALL)
    if json_match:
        try:
            parsed = json.loads(json_match.group(1))
            extracted = sanitize_error_text(parsed, "")
            prefix = text[: json_match.start()].strip().rstrip(":").strip()
            if extracted:
                return (
                    f"{prefix}: {extracted}"
                    if prefix and extracted.lower() not in prefix.lower()
                    else extracted
                )
        except Exception:
            pass

    return text


def raise_haniafacs_error(result: Dict[str, Any]) -> None:
    """Convierte un error de Haniafacs en un HTTP 422/502 legible para el frontend."""
    message = sanitize_error_text(
        result.get("message"), "Error al procesar en el facturador"
    )
    raw_errors = result.get("errors")
    details = []
    if isinstance(raw_errors, dict):
        details = [
            sanitize_error_text(msg, "")
            for msgs in raw_errors.values()
            for msg in (msgs if isinstance(msgs, list) else [msgs])
        ]
    elif isinstance(raw_errors, list):
        details = [sanitize_error_text(x, "") for x in raw_errors]
    elif raw_errors:
        details = [sanitize_error_text(raw_errors, "")]

    details = [d for d in details if d]
    if details:
        message = " | ".join(details)

    status_code = result.get("status_code", 502)
    raise HTTPException(
        status_code=422 if status_code in (400, 409, 422) else 502, detail=message
    )
