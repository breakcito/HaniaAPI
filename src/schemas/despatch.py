from datetime import date, datetime
from typing import Optional, List, Dict, Any
from decimal import Decimal
from pydantic import BaseModel, Field, model_validator


class DespatchItemSchema(BaseModel):
    internal_code: Optional[str] = None
    description: str = "Mineral en bruto sin procesar"
    unit_code: str = "TNE"
    quantity: Decimal = Field(..., gt=0)

    class Config:
        from_attributes = True


class DespatchCreate(BaseModel):
    company_id: int
    is_test_mode: bool = False

    type_code: str = "09"  # 09=Remitente, 31=Transportista
    establishment_code: Optional[str] = None
    series: str = Field(..., min_length=4, max_length=4)
    correlative: Optional[int] = None

    issue_date: str  # YYYY-MM-DD
    issue_time: Optional[str] = None
    transfer_date: str  # YYYY-MM-DD
    delivery_date: Optional[str] = None  # Distinguir fecha de entrega al transportista

    # En GRE Remitente (09) son obligatorios (por defecto "01"); en GRE Transportista (31) son opcionales
    transport_mode: Optional[str] = None  # 01=Público, 02=Privado
    transfer_reason: Optional[str] = None  # 01=Venta, 02=Compra, 04=Traslado entre establecimientos, 13=Otros
    transfer_description: Optional[str] = None

    total_weight: Decimal = Field(..., gt=0)
    weight_unit: str = "TNE"  # TNE o KGM
    packages_count: int = Field(default=1, ge=1)

    is_referential_weight: bool = False  # Indicador de si el peso es referencial
    vehicle_certificate: Optional[str] = None  # TUCE o Certificado Vehicular
    observations: Optional[str] = None
    related_documents: Optional[List[Dict[str, Any]]] = None  # Facturas de compra de proveedores

    # En caso de corregir una guía anterior: se anula automáticamente la anterior y se emite esta nueva
    previous_despatch_id_to_void: Optional[int] = None

    # Destinatario
    recipient: Dict[str, Any]  # {doc_type, doc_number, name, address, email}

    # Puntos de partida y llegada ({ubigeo, address, ruc?, cod_local?})
    origin: Dict[str, Any]
    destination: Dict[str, Any]

    # Transporte público (GRE 09)
    carrier: Optional[Dict[str, Any]] = None  # {doc_type, doc_number, name, mtc}
    supplier: Optional[Dict[str, Any]] = None  # Proveedor en motivo Compra (02): {doc_type, doc_number, name}

    # Transporte privado / conductor y vehículo (GRE 09 y GRE 31)
    driver: Optional[Dict[str, Any]] = None  # {doc_type, doc_number, name, license}
    vehicle: Optional[Dict[str, Any]] = None  # {plate, secondary_plate, certificate}

    # Campos específicos GRE Transportista (31)
    shipper: Optional[Dict[str, Any]] = None  # Remitente del traslado {doc_type, doc_number, name}
    freight_payer: Optional[str] = None  # Pagador del flete (Remitente / Subcontratador / Tercero)
    subcontractor: Optional[Dict[str, Any]] = None  # Subcontratador {doc_type, doc_number, name}
    indicators: Optional[List[str]] = None  # Indicadores SUNAT (ej. SUNAT_Envio_IndicadorTrasladoVehiculoM1L)
    mtc: Optional[str] = None  # Registro MTC del transportista emisor

    items: List[DespatchItemSchema]

    @model_validator(mode="after")
    def _apply_defaults_for_remitente(self) -> "DespatchCreate":
        if self.type_code != "31":
            if self.transport_mode is None:
                self.transport_mode = "01"
            if self.transfer_reason is None:
                self.transfer_reason = "01"
        return self


class DespatchVoidRequest(BaseModel):
    reason: str = Field(..., min_length=5, max_length=250, description="Motivo de la anulación de la GRE")


class DespatchOut(BaseModel):
    id: int
    company_id: int
    is_test_mode: bool
    facturador_despatch_id: Optional[str] = None
    external_id: Optional[str] = None
    type_code: str
    establishment_code: Optional[str] = None
    series: str
    correlative: int
    despatch_number: str
    issue_date: date
    issue_time: str
    transfer_date: date
    delivery_date: Optional[date] = None
    transport_mode: Optional[str] = None
    transfer_reason: Optional[str] = None
    transfer_description: Optional[str] = None
    total_weight: Decimal
    weight_unit: str
    packages_count: int
    is_referential_weight: bool = False
    vehicle_certificate: Optional[str] = None
    observations: Optional[str] = None
    related_documents: Optional[List[Dict[str, Any]]] = None
    recipient: Dict[str, Any]
    origin: Dict[str, Any]
    destination: Dict[str, Any]
    carrier: Optional[Dict[str, Any]] = None
    driver: Optional[Dict[str, Any]] = None
    vehicle: Optional[Dict[str, Any]] = None
    shipper: Optional[Dict[str, Any]] = None
    freight_payer: Optional[str] = None
    subcontractor: Optional[Dict[str, Any]] = None
    indicators: Optional[List[str]] = None
    mtc: Optional[str] = None
    items: Optional[List[DespatchItemSchema]] = None
    status: str
    sunat_code: Optional[str] = None
    sunat_description: Optional[str] = None
    sunat_notes: Optional[List[str]] = None
    pdf_url: Optional[str] = None
    xml_url: Optional[str] = None
    cdr_url: Optional[str] = None
    void_reason: Optional[str] = None
    voided_at: Optional[datetime] = None
    is_active: bool = True
    deleted_at: Optional[datetime] = None
    created_at: datetime

    @model_validator(mode="after")
    def _unpack_gre31_metadata(self) -> "DespatchOut":
        if isinstance(self.carrier, dict) and "gre31" in self.carrier:
            carrier_copy = dict(self.carrier)
            meta = carrier_copy.pop("gre31") or {}
            if isinstance(meta, dict):
                if self.shipper is None:
                    self.shipper = meta.get("shipper")
                if self.freight_payer is None:
                    self.freight_payer = meta.get("freight_payer")
                if self.subcontractor is None:
                    self.subcontractor = meta.get("subcontractor")
                if self.indicators is None:
                    self.indicators = meta.get("indicators")
                if self.mtc is None:
                    self.mtc = meta.get("mtc")
                if self.establishment_code is None:
                    self.establishment_code = meta.get("establishment_code")
            self.carrier = carrier_copy or None

        if self.type_code == "31":
            if self.transport_mode == "":
                self.transport_mode = None
            if self.transfer_reason == "":
                self.transfer_reason = None
        return self

    class Config:
        from_attributes = True
