"""Módulo puente de compatibilidad para haniafacs_client hacia el gateway desacoplado."""

from src.services.facturador.client import FacturadorClient, facturador_gateway

# Alias retrocompatible
haniafacs_client = facturador_gateway
HaniafacsClient = FacturadorClient
