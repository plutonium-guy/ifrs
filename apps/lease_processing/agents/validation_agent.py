"""Validation Agent — validates extracted lease fields against the GSK IFRS16
pre-work specification (``Cnc_15_Pre_work.xlsx``).

Implements:
* the mandatory-field eligibility gate (Mandatory fields sheet), producing a
  consolidated list of missing information, and
* the business rules (Business Rule sheet): short-term & low-value exemptions,
  signature checks, date-format and date-consistency checks.
"""
from __future__ import annotations

from datetime import date, datetime

from loguru import logger

from apps.lease_processing.domain.business_rules import (
    INTERCOMPANY_BLOCK_MESSAGE,
    MANDATORY_CONTROL_CRITERIA,
    MANDATORY_HEADER_FIELDS,
    MANDATORY_SIGNATURES,
    REQUIRED_DATE_FORMAT_LABEL,
    qualifies_low_value,
    qualifies_short_term,
)
from apps.lease_processing.schemas.lease_models import ExtractedLease, ValidationResult


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except (ValueError, AttributeError):
            continue
    return None


def _is_missing(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    return False


class ValidationAgent:
    async def run(self, extracted: ExtractedLease) -> ValidationResult:
        warnings: list[str] = []
        errors: list[str] = []
        missing: list[str] = []
        exemptions: list[str] = []

        header = extracted.header

        # --- Mandatory-field eligibility gate -----------------------------
        for attr, label in MANDATORY_HEADER_FIELDS.items():
            if _is_missing(getattr(header, attr, None)):
                missing.append(label)

        # Signatures must be present (True). False or None => missing.
        for attr, label in MANDATORY_SIGNATURES.items():
            if getattr(header, attr, None) is not True:
                missing.append(label)

        # IFRS16 control criteria evidencing this is a lease.
        for attr, label in MANDATORY_CONTROL_CRITERIA.items():
            if _is_missing(getattr(header, attr, None)):
                missing.append(label)

        eligible = len(missing) == 0
        if missing:
            warnings.append(
                "Missing mandatory information required before processing: "
                + ", ".join(missing)
                + ". Consolidated list to be shared with the lease owner (via SNOW)."
            )

        # --- Intercompany handling ----------------------------------------
        intra = (header.external_or_intercompany or "").strip().lower()
        if intra == "intercompany":
            warnings.append(INTERCOMPANY_BLOCK_MESSAGE)

        # --- Date parsing / format business rule --------------------------
        start = _parse_date(header.start_date)
        end = _parse_date(header.end_date)

        if header.start_date and start is None:
            warnings.append(
                "Header start_date is not a recognised date; expected "
                f"{REQUIRED_DATE_FORMAT_LABEL}. Confirm with the lease owner."
            )
        if header.end_date and end is None:
            warnings.append(
                "Header end_date is not a recognised date; expected "
                f"{REQUIRED_DATE_FORMAT_LABEL}. Confirm with the lease owner."
            )
        if start and end and end <= start:
            errors.append("Header end_date must be after start_date.")

        # --- IFRS16 exemption business rules ------------------------------
        if qualifies_short_term(start, end):
            exemptions.append("Short-Term Lease")
            warnings.append(
                "Short-Term Lease exemption may apply (term <= 12 months): capture in "
                "Tagetik but do not treat as a normal IFRS16 lease."
            )

        if qualifies_low_value(header.asset_value):
            exemptions.append("Low-Value Lease")
            warnings.append(
                "Low-Value Lease exemption may apply (asset value < EUR 10,000): confirm "
                "the asset is standalone, independently usable and not part of a sublease "
                "or inter-related arrangement before applying the exemption."
            )

        # --- Renewal option consistency -----------------------------------
        original_end = end
        for opt in extracted.options:
            if opt.type.value == "renewal":
                eff = _parse_date(opt.effective_date)
                if original_end and eff and eff <= original_end:
                    warnings.append("Renewal effective_date should be after the original end_date.")

        # --- Element (payment stream) checks ------------------------------
        for idx, element in enumerate(extracted.elements):
            label = element.contract_element or f"element[{idx}]"
            if element.amount is None:
                warnings.append(f"{label}: amount is missing.")
            elif not isinstance(element.amount, (int, float)):
                errors.append(f"{label}: amount must be numeric.")
            if not element.currency:
                warnings.append(f"{label}: currency is missing.")
            e_start = _parse_date(element.start_date)
            e_end = _parse_date(element.end_date)
            if e_start and e_end and e_end <= e_start:
                errors.append(f"{label}: end_date must be after start_date.")

        result = ValidationResult(
            is_valid=len(errors) == 0,
            warnings=warnings,
            errors=errors,
            eligible=eligible,
            missing_mandatory_fields=missing,
            exemptions=exemptions,
        )
        logger.info(
            "[ValidationAgent] valid={} eligible={} missing={} exemptions={} "
            "warnings={} errors={}",
            result.is_valid,
            result.eligible,
            len(result.missing_mandatory_fields),
            result.exemptions,
            len(result.warnings),
            len(result.errors),
        )
        return result
