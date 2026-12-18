"""Cliente HTTP desacoplado para integración con Haniafacs API (Facturador Electrónico SUNAT).

Este cliente puede ser extraído e incorporado directamente en cualquier POS, ERP
o microservicio con solo configurar la URL base y la API Key.
"""

import httpx
import logging
import time
from typing import Optional, Dict, Any, List
from src.core.config import settings
from src.core.intern_logger import log_intern
from src.services.system_settings import get_effective_api_key

logger = logging.getLogger("facturador_gateway")

import json
from decimal import Decimal
from datetime import date, datetime


def _json_default(o):
    if isinstance(o, Decimal):
        return float(o)
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    return str(o)


class FacturadorClient:
    def __init__(self, base_url: Optional[str] = None, api_key: Optional[str] = None):
        self.base_url = (base_url or settings.API_FACTURADOR_URL).rstrip("/")
        self._explicit_api_key = api_key
        self._client: Optional[httpx.AsyncClient] = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=30.0,
                limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    def _get_headers(self, is_multipart: bool = False) -> Dict[str, str]:
        headers = {"Accept": "application/json"}
        # En multipart httpx define el Content-Type con su boundary
        if not is_multipart:
            headers["Content-Type"] = "application/json"
        effective_key = (self._explicit_api_key or get_effective_api_key() or "").strip()
        if effective_key:
            headers["X-API-KEY"] = effective_key
            headers["Authorization"] = f"Bearer {effective_key}"
        return headers

    async def request(
        self,
        method: str,
        endpoint: str,
        json_data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 30.0,
        form_data: Optional[Dict[str, Any]] = None,
        files: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        clean_endpoint = endpoint.lstrip("/")
        url = f"{self.base_url}/api/v1/{clean_endpoint}"
        is_multipart = files is not None
        headers = self._get_headers(is_multipart)

        doc_num = None
        if isinstance(json_data, dict) and json_data.get("series") and json_data.get("correlative") is not None:
            try:
                doc_num = f"{str(json_data['series']).upper()}-{str(int(json_data['correlative'])).zfill(8)}"
            except Exception:
                doc_num = f"{json_data.get('series')}-{json_data.get('correlative')}"

        # Si hay json_data, serializarlo explícitamente convirtiendo Decimals a float
        content = None
        if not is_multipart and json_data is not None:
            content = json.dumps(json_data, default=_json_default).encode("utf-8")

        client = self._get_client()
        start_ts = time.perf_counter()
        try:
            response = await client.request(
                method=method,
                url=url,
                content=content,
                data=form_data if is_multipart else None,
                files=files,
                params=params,
                headers=headers,
                timeout=timeout,
            )
            duration_ms = (time.perf_counter() - start_ts) * 1000.0

            content_type = response.headers.get("content-type", "")
            if "application/json" in content_type:
                data = response.json()
            else:
                data = {"text": response.text}

            if response.status_code in (200, 201, 202):
                log_intern(
                    level="INFO",
                    channel="facturador",
                    event="facturador_response",
                    message=f"{method} {clean_endpoint} -> {response.status_code}",
                    document_number=doc_num,
                    status_code=response.status_code,
                    duration_ms=duration_ms,
                    context={
                        "method": method,
                        "endpoint": clean_endpoint,
                        "params": params,
                        "request": json_data if json_data is not None else form_data,
                        "response": data,
                    },
                )
                return data
            else:
                logger.warning(
                    f"Facturador API error [{response.status_code}] on {method} {url}: {response.text}"
                )
                log_intern(
                    level="ERROR" if response.status_code >= 500 else "WARNING",
                    channel="facturador",
                    event="facturador_http_error",
                    message=f"{method} {clean_endpoint} -> {response.status_code}: {data.get('message', '')}",
                    document_number=doc_num,
                    status_code=response.status_code,
                    duration_ms=duration_ms,
                    context={
                        "method": method,
                        "endpoint": clean_endpoint,
                        "params": params,
                        "request": json_data if json_data is not None else form_data,
                        "response": data,
                    },
                )
                return {
                    "error": True,
                    "status_code": response.status_code,
                    "message": data.get(
                        "message", "Error al procesar en el Facturador"
                    ),
                    "errors": data.get("errors", None),
                    "raw": data,
                }
        except httpx.RequestError as exc:
            duration_ms = (time.perf_counter() - start_ts) * 1000.0
            logger.exception(
                f"Error de red o timeout conectando con el facturador: {exc}"
            )
            log_intern(
                level="ERROR",
                channel="facturador",
                event="facturador_network_error",
                message=f"{method} {clean_endpoint} network error: {exc}",
                document_number=doc_num,
                status_code=503,
                duration_ms=duration_ms,
                context={
                    "method": method,
                    "endpoint": clean_endpoint,
                    "params": params,
                    "request": json_data if json_data is not None else form_data,
                    "error": repr(exc),
                },
            )
            return {
                "error": True,
                "status_code": 503,
                "message": f"No se pudo conectar con el servicio de facturación: {str(exc)}",
            }
        except Exception as exc:
            duration_ms = (time.perf_counter() - start_ts) * 1000.0
            logger.exception(f"Error inesperado al invocar el facturador: {exc}")
            log_intern(
                level="ERROR",
                channel="facturador",
                event="facturador_unexpected_error",
                message=f"{method} {clean_endpoint} unexpected error: {exc}",
                document_number=doc_num,
                status_code=500,
                duration_ms=duration_ms,
                context={
                    "method": method,
                    "endpoint": clean_endpoint,
                    "error": repr(exc),
                },
            )
            return {
                "error": True,
                "status_code": 500,
                "message": f"Error interno en gateway de facturación: {str(exc)}",
            }

    # ==========================================
    # Servicios Auxiliares (RUC, DNI, Tipo Cambio)
    # ==========================================
    async def query_ruc(self, ruc: str) -> Dict[str, Any]:
        """Consulta datos de empresa o persona jurídica en SUNAT mediante el facturador."""
        return await self.request("GET", f"services/ruc/{ruc.strip()}")

    async def get_ruc_data(self, ruc: str) -> Dict[str, Any]:
        """Alias para query_ruc."""
        return await self.query_ruc(ruc)

    async def query_dni(self, dni: str) -> Dict[str, Any]:
        """Consulta datos de persona natural en RENIEC mediante el facturador."""
        return await self.request("GET", f"services/dni/{dni.strip()}")

    async def get_dni_data(self, dni: str) -> Dict[str, Any]:
        """Alias para query_dni."""
        return await self.query_dni(dni)

    async def query_exchange_rate(
        self, date: Optional[str] = None, source: Optional[str] = "sunat"
    ) -> Dict[str, Any]:
        """Consulta el tipo de cambio oficial (compra/venta) publicado por SBS o SUNAT."""
        params: Dict[str, Any] = {}
        if date:
            params["date"] = date
        if source:
            params["source"] = source.lower()
        return await self.request(
            "GET", "services/exchange-rate", params=params or None
        )

    async def get_exchange_rate(
        self, date: Optional[str] = None, source: Optional[str] = "sunat"
    ) -> Dict[str, Any]:
        """Alias para query_exchange_rate."""
        return await self.query_exchange_rate(date=date, source=source)

    async def lookup_received_invoice(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Consulta y descarga el XML de un comprobante recibido en SUNAT mediante el facturador."""
        return await self.request(
            "POST", "services/received-invoice", json_data=payload, timeout=80.0
        )

    async def parse_invoice_xml(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Parsea un XML UBL de factura/boleta/nota mediante el facturador."""
        return await self.request(
            "POST", "services/parse-invoice-xml", json_data=payload, timeout=30.0
        )

    # ==========================================
    # Gestión de Empresas (Tenants) en Facturador
    # ==========================================
    async def list_companies(self) -> Dict[str, Any]:
        """Lista las empresas vinculadas a la cuenta/API Key en el Facturador."""
        return await self.request("GET", "companies")

    async def get_company(self, company_id: str) -> Dict[str, Any]:
        """Obtiene la información detallada de una empresa en el Facturador."""
        return await self.request("GET", f"companies/{company_id}")

    async def create_test_company(self) -> Dict[str, Any]:
        """Crea una empresa de prueba SUNAT en el Facturador si no existe."""
        return await self.request("POST", "companies/test-company")

    async def create_company(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Crea una nueva empresa en el Facturador."""
        return await self.request("POST", "companies", json_data=data)

    async def create_company_with_certificate(
        self, data: Dict[str, Any], certificate: bytes, filename: str
    ) -> Dict[str, Any]:
        """Crea una empresa en el Facturador subiendo su certificado digital (.pfx/.p12/.pem)."""
        form = {
            k: ("1" if v is True else "0" if v is False else str(v))
            for k, v in data.items()
            if v is not None
        }
        return await self.request(
            "POST",
            "companies",
            form_data=form,
            files={"certificate": (filename, certificate)},
        )

    async def update_company_with_certificate(
        self, company_id: str, data: Dict[str, Any], certificate: bytes, filename: str
    ) -> Dict[str, Any]:
        """Actualiza una empresa en el Facturador incluyendo su certificado digital (multipart + _method=PUT)."""
        form = {
            k: ("1" if v is True else "0" if v is False else str(v))
            for k, v in data.items()
            if v is not None
        }
        form["_method"] = "PUT"
        return await self.request(
            "POST",
            f"companies/{company_id}",
            form_data=form,
            files={"certificate": (filename, certificate)},
        )

    async def update_company(
        self, company_id: str, data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Actualiza los datos de la empresa emisora en el Facturador (razón social, nombre comercial, dirección, ubigeo, credenciales SOL, webhook, etc.)."""
        return await self.request("PUT", f"companies/{company_id}", json_data=data)

    async def delete_company(self, company_id: str) -> Dict[str, Any]:
        """Elimina una empresa en el Facturador."""
        return await self.request("DELETE", f"companies/{company_id}")

    async def update_company_webhook(
        self, company_id: str, webhook_url: str, webhook_secret: Optional[str] = None
    ) -> Dict[str, Any]:
        """Configura la URL de recepción de webhooks de la empresa en el Facturador."""
        payload: Dict[str, Any] = {"webhook_url": webhook_url}
        if webhook_secret:
            payload["webhook_secret"] = webhook_secret
        return await self.update_company(company_id, payload)

    # ==========================================
    # Comprobantes de Pago Electrónicos (CPE)
    # ==========================================
    async def send_document(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Emite una Factura (01), Boleta (03), Nota de Crédito (07) o Débito (08)."""
        return await self.request("POST", "documents", json_data=payload)

    async def get_document(self, document_id: str) -> Dict[str, Any]:
        """Consulta el estado de un comprobante y obtiene los enlaces XML, CDR y PDF."""
        return await self.request("GET", f"documents/{document_id}")

    async def void_document(self, document_id: str, reason: str) -> Dict[str, Any]:
        """Solicita la anulación o comunicación de baja de un comprobante ante SUNAT."""
        return await self.request(
            "POST", f"documents/{document_id}/void", json_data={"reason": reason}
        )

    # ==========================================
    # Guías de Remisión Electrónica (GRE)
    # ==========================================
    async def send_despatch(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Emite una Guía de Remisión Remitente (09) o Transportista (31)."""
        return await self.request("POST", "despatches", json_data=payload)

    async def get_despatch(self, despatch_id: str) -> Dict[str, Any]:
        """Consulta el estado y enlaces de una Guía de Remisión."""
        return await self.request("GET", f"despatches/{despatch_id}")

    async def void_despatch(self, despatch_id: str, reason: str) -> Dict[str, Any]:
        """Solicita la anulación de una Guía de Remisión."""
        return await self.request(
            "POST", f"despatches/{despatch_id}/void", json_data={"reason": reason}
        )


# Instancia singleton preconfigurada
facturador_gateway = FacturadorClient()
