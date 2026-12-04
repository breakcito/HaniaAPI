from typing import Optional
from pydantic import BaseModel


class SystemSettingsOut(BaseModel):
    facturador_api_key: str = ""
    webhook_url: str = ""
    webhook_secret: str = ""
    default_webhook_url: str = ""
    email_notifications_active: bool = True
    send_to_client_email: bool = True
    synced_companies_count: Optional[int] = None
    sync_error: Optional[str] = None


class SystemSettingsUpdate(BaseModel):
    facturador_api_key: Optional[str] = None
    webhook_url: Optional[str] = None
    webhook_secret: Optional[str] = None
    email_notifications_active: Optional[bool] = None
    send_to_client_email: Optional[bool] = None


class TestApiKeyRequest(BaseModel):
    api_key: Optional[str] = None
