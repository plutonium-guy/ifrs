"""Pydantic models describing the ETL-ready output structure."""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field

from apps.lease_processing.schemas.lease_models import (
    ExtractedLease,
    FieldEvidence,
    IndexationClause,
    LeaseOption,
    ValidationResult,
)


class EtlHeader(BaseModel):
    """ETL header record."""

    contract_description: Optional[str] = None
    lease_type: Optional[str] = None
    lessor_lessee: Optional[str] = None
    contract_type: Optional[str] = None
    rate_type: Optional[str] = None
    external_or_intercompany: Optional[str] = None
    signed_by_lessor: Optional[bool] = None
    signed_by_lessee: Optional[bool] = None
    identified_asset: Optional[str] = None
    economic_benefits_to_gsk: Optional[str] = None
    right_to_direct_use: Optional[str] = None
    non_lease_components: Optional[str] = None
    lease_components: Optional[str] = None
    po_number: Optional[str] = None
    business_owner_name: Optional[str] = None
    asset_value: Optional[float] = None
    asset_class: Optional[str] = None
    contracting_party: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    lease_provider: Optional[str] = None
    location_of_asset: Optional[str] = None
    external_counterparty: Optional[str] = None
    asset_size: Optional[str] = None
    useful_life_date: Optional[str] = None
    sublease_reference: Optional[str] = None
    sublet_asset_quote: Optional[str] = None
    amortisation_start_date: Optional[str] = None
    asset_scope: Optional[str] = None


class EtlElement(BaseModel):
    """ETL element record."""

    contract_element: Optional[str] = None
    description: Optional[str] = None
    frequency: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    amount: Optional[float] = None
    currency: Optional[str] = None
    payment_day: Optional[str] = None
    delay_days: Optional[int] = 0
    delay_months: Optional[int] = 0


class EtlOutput(BaseModel):
    """Final ETL structure returned to the client."""

    header: EtlHeader = Field(default_factory=EtlHeader)
    elements: list[EtlElement] = Field(default_factory=list)
    options: list[LeaseOption] = Field(default_factory=list)
    indexation_clauses: list[IndexationClause] = Field(default_factory=list)


class ETLWorkbookOutput(BaseModel):
    """Metadata describing the populated ETL workbook produced by the
    Excel Population Agent."""

    generated_file_path: str
    header_rows_written: int = 0
    element_rows_written: int = 0
    workbook_name: str


class ProcessResponse(BaseModel):
    """Response returned by the /process endpoint."""

    job_id: str
    filename: Optional[str] = None
    status: str
    header: EtlHeader = Field(default_factory=EtlHeader)
    elements: list[EtlElement] = Field(default_factory=list)
    options: list[LeaseOption] = Field(default_factory=list)
    indexation_clauses: list[IndexationClause] = Field(default_factory=list)
    validation: ValidationResult = Field(default_factory=ValidationResult)
    extracted: Optional[ExtractedLease] = None
    evidence: list[FieldEvidence] = Field(
        default_factory=list,
        description=(
            "Per-field provenance: page number, source sentence, reason and "
            "confidence for every extracted value."
        ),
    )
    raw_text: Optional[str] = None
    translated_text: Optional[str] = None
    workbook: Optional["ETLWorkbookOutput"] = None
    error: Optional[str] = None


def build_etl_output(extracted: ExtractedLease) -> EtlOutput:
    """Map an ExtractedLease into the ETL output structure."""
    return EtlOutput(
        header=EtlHeader(**extracted.header.model_dump()),
        elements=[EtlElement(**e.model_dump()) for e in extracted.elements],
        options=list(extracted.options),
        indexation_clauses=list(extracted.indexation_clauses),
    )
