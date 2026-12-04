from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from src.core.config import settings
from src.core.database import get_db
from src.core.deps import get_current_user
from src.models.user import User
from src.schemas.system_setting import (
    SystemSettingsOut,
    SystemSettingsUpdate,
    TestApiKeyRequest,
)
from src.services.facturador.client import FacturadorClient, facturador_gateway
from src.services.facturador.company_link import (
    build_webhook_url,
    reset_test_company_cache,
)
from src.services.system_settings import (
    KEY_API_KEY,
    KEY_EMAIL_NOTIFICATIONS_ACTIVE,
    KEY_SEND_TO_CLIENT_EMAIL,
    KEY_WEBHOOK_SECRET,
    KEY_WEBHOOK_URL,
    get_effective_api_key,
    get_effective_email_flags,
    get_effective_webhook_secret,
    get_effective_webhook_url,
    save_settings,
)

router = APIRouter(prefix="/settings", tags=["Configuración Global del Sistema"])


def _require_admin(current_user: User) -> None:
    if (current_user.role or "").upper() != "ADMIN":
        raise HTTPException(
            status_code=403,
            detail="Solo un administrador puede acceder a la configuración global del sistema.",
        )


def _compute_default_webhook_url(request: Request) -> str:
    raw = (settings.HANIA_WEBHOOK_URL or str(request.base_url)).strip()
    return build_webhook_url(raw) or raw


def _build_out(
    request: Request,
    db: Session,
    synced_companies_count: int | None = None,
    sync_error: str | None = None,
) -> SystemSettingsOut:
    email_flags = get_effective_email_flags(db=db)
    default_webhook = _compute_default_webhook_url(request)
    return SystemSettingsOut(
        facturador_api_key=get_effective_api_key(db=db),
        webhook_url=get_effective_webhook_url(
            fallback_base_url=default_webhook, db=db
        ),
        webhook_secret=get_effective_webhook_secret(db=db),
        default_webhook_url=default_webhook,
        email_notifications_active=email_flags["email_notifications_active"],
        send_to_client_email=email_flags["send_to_client_email"],
        synced_companies_count=synced_companies_count,
        sync_error=sync_error,
    )


@router.get("", response_model=SystemSettingsOut)
def get_system_settings(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_admin(current_user)
    return _build_out(request, db)


@router.put("", response_model=SystemSettingsOut)
async def update_system_settings(
    payload: SystemSettingsUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_admin(current_user)
    raw = payload.model_dump(exclude_unset=True)

    to_save: dict[str, str | None] = {}
    api_key_changed = False
    if "facturador_api_key" in raw:
        clean_key = (raw["facturador_api_key"] or "").strip()
        if clean_key != get_effective_api_key(db=db):
            api_key_changed = True
        to_save[KEY_API_KEY] = clean_key or None
    if "webhook_url" in raw:
        to_save[KEY_WEBHOOK_URL] = (raw["webhook_url"] or "").strip() or None
    if "webhook_secret" in raw:
        to_save[KEY_WEBHOOK_SECRET] = (raw["webhook_secret"] or "").strip() or None
    if "email_notifications_active" in raw:
        to_save[KEY_EMAIL_NOTIFICATIONS_ACTIVE] = (
            "true" if raw["email_notifications_active"] else "false"
        )
    if "send_to_client_email" in raw:
        to_save[KEY_SEND_TO_CLIENT_EMAIL] = (
            "true" if raw["send_to_client_email"] else "false"
        )

    if to_save:
        try:
            save_settings(db, to_save)
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail=(
                    "No se pudo guardar en la tabla 'system_settings'. "
                    f"Verifique que la tabla exista en la base de datos: {exc}"
                ),
            )

    if api_key_changed:
        reset_test_company_cache()

    # Propagar webhook y notificaciones por correo a TODAS las empresas en Haniafacs
    email_flags = get_effective_email_flags(db=db)
    effective_webhook_url = get_effective_webhook_url(
        fallback_base_url=_compute_default_webhook_url(request), db=db
    )
    effective_webhook_secret = get_effective_webhook_secret(db=db)

    sync_payload = {
        "webhook_url": effective_webhook_url or None,
        "webhook_secret": effective_webhook_secret or None,
        "email_notifications_active": email_flags["email_notifications_active"],
        "send_to_client_email": email_flags["send_to_client_email"],
    }

    synced_count = 0
    sync_error: str | None = None

    list_res = await facturador_gateway.list_companies()
    if list_res.get("error"):
        sync_error = (
            list_res.get("message")
            or "No se pudo conectar con Haniafacs para propagar a las empresas."
        )
    elif isinstance(list_res.get("data"), list):
        errors: list[str] = []
        for comp in list_res["data"]:
            comp_id = comp.get("id")
            if not comp_id:
                continue
            upd_res = await facturador_gateway.update_company(
                str(comp_id), sync_payload
            )
            if upd_res.get("error"):
                errors.append(
                    f"{comp.get('ruc') or comp_id}: {upd_res.get('message')}"
                )
            else:
                synced_count += 1
        if errors:
            sync_error = " | ".join(errors)

    return _build_out(
        request,
        db,
        synced_companies_count=synced_count,
        sync_error=sync_error,
    )


@router.post("/test-connection")
async def test_haniafacs_connection(
    payload: TestApiKeyRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_admin(current_user)
    candidate_key = (payload.api_key or "").strip() or get_effective_api_key(db=db)
    if not candidate_key:
        return {
            "ok": False,
            "message": "Ingrese una API Key de Haniafacs para probar la conexión.",
        }

    probe = FacturadorClient(api_key=candidate_key)
    res = await probe.request("GET", "auth/me")
    if res.get("error"):
        return {
            "ok": False,
            "message": res.get("message") or "API Key inválida o sin conexión.",
        }

    user_info = res.get("user") or res.get("data") or {}
    return {
        "ok": True,
        "message": "Conexión exitosa con Haniafacs.",
        "user": user_info,
    }
