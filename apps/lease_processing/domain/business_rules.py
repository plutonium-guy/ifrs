"""Business rules and eligibility criteria derived from ``Cnc_15_Pre_work.xlsx``.

This module is the single source of truth for the GSK IFRS16 pre-work
requirements:

* the **mandatory extraction fields** that must be present before a lease can be
  processed (``Mandatory fields`` sheet), and
* the **business rules** applied during validation (``Business Rule`` sheet):
  short-term lease exemption, low-value lease exemption, date formatting, and
  missing-information handling.

Keeping these as declarative constants lets the validation agent produce a
consolidated, spec-aligned report without hard-coding the rules inline.
"""
from __future__ import annotations

from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Mandatory fields — eligibility gate (Mandatory fields sheet)
# ---------------------------------------------------------------------------
# Each entry maps a HeaderFields attribute -> human readable label used in the
# consolidated "missing information" feedback shared with the lease owner.
MANDATORY_HEADER_FIELDS: dict[str, str] = {
    "lease_type": "Lease Type",
    "lessor_lessee": "Contract Type (Lessee/Lessor/Sublessor)",
    "lease_provider": "Lessor",
    "contracting_party": "Lessee",
    "start_date": "Lease Start Date",
    "end_date": "Lease End Date",
    "asset_class": "Asset Type",
    "contract_description": "Asset Description",
    "location_of_asset": "Asset Location",
}

# Signature attestations required on the contract before processing.
MANDATORY_SIGNATURES: dict[str, str] = {
    "signed_by_lessor": "Signed by Lessor",
    "signed_by_lessee": "Signed by Lessee",
}

# Qualitative IFRS16 control criteria that must be evidenced in the document.
MANDATORY_CONTROL_CRITERIA: dict[str, str] = {
    "identified_asset": "Identified Asset",
    "economic_benefits_to_gsk": "Economic Benefits to GSK",
    "right_to_direct_use": "Right to Direct Use",
}

# ---------------------------------------------------------------------------
# Exemption thresholds (Business Rule sheet)
# ---------------------------------------------------------------------------
# A lease with a term of 12 months or less at commencement qualifies for the
# short-term lease exemption.
SHORT_TERM_LEASE_MAX_MONTHS: int = 12

# A standalone, independently usable asset valued below this threshold (EUR)
# qualifies for the low-value lease exemption.
LOW_VALUE_LEASE_THRESHOLD_EUR: float = 10_000.0

# All date fields must be expressed in this format (dd/mm/yyyy).
REQUIRED_DATE_FORMAT_LABEL: str = "dd/mm/yyyy"

# Intercompany leases are not processed in Tagetik except transfer cases.
INTERCOMPANY_BLOCK_MESSAGE: str = (
    "Intercompany lease detected — intercompany leases are not processed in "
    "Tagetik except transfer cases (transfer between GSK entities). Please "
    "confirm with the lease owner before proceeding."
)


@dataclass(frozen=True)
class ExemptionFlags:
    """Outcome of applying the IFRS16 exemption business rules."""

    short_term: bool = False
    low_value: bool = False


def months_between(start, end) -> int | None:
    """Return the approximate number of whole months between two dates."""
    if start is None or end is None:
        return None
    return (end.year - start.year) * 12 + (end.month - start.month)


def qualifies_short_term(start, end) -> bool:
    """Short-term lease exemption: term of 12 months or less at commencement."""
    months = months_between(start, end)
    if months is None:
        return False
    return 0 <= months <= SHORT_TERM_LEASE_MAX_MONTHS


def qualifies_low_value(asset_value: float | None) -> bool:
    """Low-value lease exemption: asset value strictly below the threshold.

    NOTE: the spec also requires the asset to be standalone, independently
    usable and not part of a sublease/inter-related arrangement — those
    qualitative conditions are surfaced as a warning for human confirmation.
    """
    if asset_value is None:
        return False
    return 0 < asset_value < LOW_VALUE_LEASE_THRESHOLD_EUR
