"""Workbook handler service for populating the master IFRS16 ETL template.

The master template ``71 .ETL_VN01_New Lease(#1)_Uploaded.xlsx`` is loaded with
openpyxl (NOT pandas) so that we preserve:

* cell formatting / styles
* formulas in derived columns
* hidden and very-hidden worksheets
* data validation / dropdown lists

Only editable *business* fields are written. Derived/technical columns
(formulas, lookups, etc.) are left untouched.

Layout of the template (discovered by inspection):

* Header worksheet:  ``HEADER (I FILE)``
* Element worksheet: ``ELEMENT (II FILE)``
* Row 6 of each sheet holds the *technical field codes*
  (e.g. ``CONTRACT_DESC0``, ``ASSET_CLASS``, ``RULE_AMOUNT``).
* Data rows start at row 7.

We locate the target column for each business field by matching the technical
code in row 6, so the mapping stays robust even if column order changes.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from loguru import logger
from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from config.settings import Settings, get_settings
from apps.lease_processing.domain.etl_dropdowns import (
    ASSET_CLASS_SYNONYMS,
    ASSET_CLASS_VALUES,
    CONTRACT_ELEMENT_SYNONYMS,
    CONTRACT_ELEMENT_VALUES,
    CURRENCY_VALUES,
    FREQUENCY_SYNONYMS,
    FREQUENCY_VALUES,
    INTRA_EXTRA_SYNONYMS,
    INTRA_EXTRA_VALUES,
    LEASE_TYPE_SYNONYMS,
    LEASE_TYPE_VALUES,
    LESSOR_LESSEE_SYNONYMS,
    LESSOR_LESSEE_VALUES,
    RATE_TYPE_SYNONYMS,
    RATE_TYPE_VALUES,
    OPTION_STATUS_VALUES,
    OPTION_TYPE_VALUES,
    normalise_to_allowed,
)
from apps.lease_processing.schemas.lease_models import ExtractedLease

HEADER_SHEET = "HEADER (I FILE)"
ELEMENT_SHEET = "ELEMENT (II FILE)"
TECH_CODE_ROW = 6
FIRST_DATA_ROW = 7

# --- Header business field -> technical code (row 6) -----------------------
HEADER_FIELD_TO_CODE: dict[str, str] = {
    "contract_description": "CONTRACT_DESC0",
    "lease_type": "LEASE_TYPE",
    "lessor_lessee": "LESSOR_LESSEE",
    "rate_type": "RATE_TYPE",
    "external_or_intercompany": "OPT_TEXT_02",
    "business_owner_name": "OPT_TEXT_07",
    "asset_value": "ASSET_VALUE",
    "asset_class": "ASSET_CLASS",
    "contracting_party": "OPT_TEXT_03",
    "start_date": "DATE_START",
    "end_date": "DATE_END_ORIGINAL",
    "lease_provider": "LEASE_PROVIDER",
    "location_of_asset": "OPT_TEXT_05",
    "external_counterparty": "ENTITY_CTP",
    "asset_size": "ASSET_SIZE",
    "useful_life_date": "DATE_USEF",
    "sublease_reference": "LEASE_REF",
    "sublet_asset_quote": "LEASE_ASSET_QUOTA",
    "amortisation_start_date": "AMORTISATION_START_DATE",
    "asset_scope": "ASSET_SCOPE",
}

# --- Element (payment stream) business field -> technical code -------------
ELEMENT_FIELD_TO_CODE: dict[str, str] = {
    "contract_element": "CONTRACT_ELEMENT",
    "description": "RULE_DESC",
    "frequency": "FREQUENCY",
    "start_date": "START_RULE",
    "end_date": "END_RULE",
    "amount": "RULE_AMOUNT",
    "currency": "CURRENCY",
    "payment_day": "PAYMENT_DAY",
    "delay_months": "DELAY_MM",
    "delay_days": "DELAY",
}

# --- Option -> element-row technical codes ---------------------------------
OPTION_CODES = {
    "flag": "OPT",
    "type": "OPTION_TYPE",
    "status": "OPTION_STATUS",
    "date": "OPTION_DATE",
    "element": "CONTRACT_ELEMENT",
}

# --- Indexation clause -> element-row technical codes ----------------------
INDEXATION_CODES = {
    "flag": "INDEXED_AMOUNT_FLAG",
    "type": "INDEX_TYPE",
    "date": "INDEX_DATE",
    "frequency": "INDEX_FREQUENCY",
    "threshold": "INDEX_TRH_MAX",
    "element": "CONTRACT_ELEMENT",
}

# Date-typed fields that should be normalised to the template's dd/mm/yyyy text.
_DATE_FIELDS = {
    "start_date",
    "end_date",
    "useful_life_date",
    "amortisation_start_date",
}


def _format_date(value: Any) -> Any:
    """Convert an ISO date string (YYYY-MM-DD) to the template's dd/mm/yyyy."""
    if not isinstance(value, str):
        return value
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(value.strip(), fmt).strftime("%d/%m/%Y")
        except ValueError:
            continue
    return value


class ExcelWorkbookService:
    """Loads the master ETL template and populates header/element sheets."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._wb = None

    # --- template loading --------------------------------------------------
    def load_template(self):
        """Load the master workbook, preserving all structure/formatting."""
        template_path = Path(self._settings.etl_template_path)
        if not template_path.is_absolute():
            template_path = (Path.cwd() / template_path).resolve()
        if not template_path.exists():
            raise FileNotFoundError(f"ETL template not found: {template_path}")

        logger.info("[ExcelWorkbookService] Loading template {}", template_path)
        # keep_vba=False (xlsx), data_only=False keeps formulas intact.
        self._wb = load_workbook(filename=str(template_path))
        return self._wb

    # --- column lookup helpers --------------------------------------------
    @staticmethod
    def _build_code_column_map(ws: Worksheet) -> dict[str, int]:
        """Map technical field code (row 6) -> column index (1-based)."""
        mapping: dict[str, int] = {}
        for cell in ws[TECH_CODE_ROW]:
            if cell.value:
                mapping[str(cell.value).strip()] = cell.column
        return mapping

    @staticmethod
    def _clear_business_columns(
        ws: Worksheet, columns: list[int], start_row: int, end_row: int
    ) -> None:
        """Clear values in the given business columns for existing sample rows
        without disturbing formatting or other (derived) columns."""
        for row in range(start_row, end_row + 1):
            for col in columns:
                ws.cell(row=row, column=col).value = None

    # --- header population -------------------------------------------------
    def populate_header_sheet(self, extracted: ExtractedLease) -> int:
        """Write header fields into the single header data row (row 7)."""
        if self._wb is None:
            raise RuntimeError("Template not loaded — call load_template() first.")
        ws = self._wb[HEADER_SHEET]
        code_col = self._build_code_column_map(ws)

        header = extracted.header
        written = 0
        for field_name, code in HEADER_FIELD_TO_CODE.items():
            col = code_col.get(code)
            if col is None:
                continue
            value = getattr(header, field_name, None)
            if value in (None, ""):
                continue
            if field_name in _DATE_FIELDS:
                value = _format_date(value)
            elif field_name == "asset_class":
                value = normalise_to_allowed(
                    value, ASSET_CLASS_VALUES, ASSET_CLASS_SYNONYMS
                )
                if value is None:
                    continue
            elif field_name == "lease_type":
                value = normalise_to_allowed(
                    value, LEASE_TYPE_VALUES, LEASE_TYPE_SYNONYMS
                )
                if value is None:
                    continue
            elif field_name == "lessor_lessee":
                value = normalise_to_allowed(
                    value, LESSOR_LESSEE_VALUES, LESSOR_LESSEE_SYNONYMS
                )
                if value is None:
                    continue
            elif field_name == "rate_type":
                value = normalise_to_allowed(
                    value, RATE_TYPE_VALUES, RATE_TYPE_SYNONYMS
                )
                if value is None:
                    continue
            elif field_name == "external_or_intercompany":
                value = normalise_to_allowed(
                    value, INTRA_EXTRA_VALUES, INTRA_EXTRA_SYNONYMS
                )
                if value is None:
                    continue
            ws.cell(row=FIRST_DATA_ROW, column=col).value = value
            written += 1

        # Default the contract type to Lessee only if extraction did not
        # provide a lessor/lessee role (this PoC centres on the lessee).
        lessee_col = code_col.get("LESSOR_LESSEE")
        if lessee_col is not None and header.lessor_lessee in (None, ""):
            ws.cell(row=FIRST_DATA_ROW, column=lessee_col).value = "Lessee"

        logger.info("[ExcelWorkbookService] Header sheet: wrote {} field(s)", written)
        return 1 if written else 0

    # --- element population ------------------------------------------------
    def populate_element_sheet(self, extracted: ExtractedLease) -> int:
        """Write payment elements, options and indexation clauses as rows."""
        if self._wb is None:
            raise RuntimeError("Template not loaded — call load_template() first.")
        ws = self._wb[ELEMENT_SHEET]
        code_col = self._build_code_column_map(ws)

        # Clear existing sample data rows for the business columns we manage.
        managed_codes = (
            set(ELEMENT_FIELD_TO_CODE.values())
            | set(OPTION_CODES.values())
            | set(INDEXATION_CODES.values())
        )
        managed_cols = [code_col[c] for c in managed_codes if c in code_col]
        last_row = self._last_data_row(ws, code_col.get("CONTRACT_ELEMENT"))
        if last_row >= FIRST_DATA_ROW:
            self._clear_business_columns(ws, managed_cols, FIRST_DATA_ROW, last_row)

        row = FIRST_DATA_ROW

        # 1) Payment elements
        for element in extracted.elements:
            wrote_any = False
            for field_name, code in ELEMENT_FIELD_TO_CODE.items():
                col = code_col.get(code)
                if col is None:
                    continue
                value = getattr(element, field_name, None)
                if value in (None, ""):
                    continue
                if field_name in ("start_date", "end_date"):
                    value = _format_date(value)
                elif field_name == "contract_element":
                    # Strict, like the header dropdowns: never write a value the
                    # cell's data-validation list would reject — skip instead.
                    value = normalise_to_allowed(
                        value, CONTRACT_ELEMENT_VALUES, CONTRACT_ELEMENT_SYNONYMS
                    )
                    if value is None:
                        continue
                elif field_name == "frequency":
                    value = normalise_to_allowed(
                        value, FREQUENCY_VALUES, FREQUENCY_SYNONYMS
                    )
                    if value is None:
                        continue
                elif field_name == "currency":
                    value = normalise_to_allowed(value, CURRENCY_VALUES)
                    if value is None:
                        continue
                ws.cell(row=row, column=col).value = value
                wrote_any = True
            if wrote_any:
                row += 1

        # 2) Options (renewal / termination / purchase)
        option_type_map = {"renewal": "R", "termination": "T", "purchase": "P"}
        for option in extracted.options:
            wrote_any = self._set(ws, code_col, OPTION_CODES["flag"], row, "Y")
            wrote_any |= self._set(
                ws, code_col, OPTION_CODES["element"], row,
                "Termination Option" if option.type.value == "termination"
                else "Purchase Option" if option.type.value == "purchase"
                else "Rent",
            )
            opt_code = option_type_map.get(option.type.value)
            if opt_code in OPTION_TYPE_VALUES:
                wrote_any |= self._set(ws, code_col, OPTION_CODES["type"], row, opt_code)
            if option.reasonably_certain is not None:
                wrote_any |= self._set(
                    ws, code_col, OPTION_CODES["status"], row,
                    OPTION_STATUS_VALUES[1] if option.reasonably_certain
                    else OPTION_STATUS_VALUES[0],
                )
            if option.effective_date:
                wrote_any |= self._set(
                    ws, code_col, OPTION_CODES["date"], row,
                    _format_date(option.effective_date),
                )
            if wrote_any:
                row += 1

        # 3) Indexation clauses
        for clause in extracted.indexation_clauses:
            wrote_any = self._set(ws, code_col, INDEXATION_CODES["flag"], row, "Y")
            wrote_any |= self._set(ws, code_col, INDEXATION_CODES["element"], row, "Rent")
            if clause.indexation_type:
                wrote_any |= self._set(ws, code_col, INDEXATION_CODES["type"], row, clause.indexation_type)
            if clause.reference_date:
                wrote_any |= self._set(
                    ws, code_col, INDEXATION_CODES["date"], row,
                    _format_date(clause.reference_date),
                )
            if clause.frequency:
                wrote_any |= self._set(ws, code_col, INDEXATION_CODES["frequency"], row, clause.frequency)
            if clause.percentage:
                wrote_any |= self._set(ws, code_col, INDEXATION_CODES["threshold"], row, clause.percentage)
            if wrote_any:
                row += 1

        written = row - FIRST_DATA_ROW
        logger.info("[ExcelWorkbookService] Element sheet: wrote {} row(s)", written)
        return written

    @staticmethod
    def _set(ws: Worksheet, code_col: dict[str, int], code: str, row: int, value: Any) -> bool:
        """Write ``value`` into the cell for ``code`` on ``row``. Returns whether
        anything was actually written (column present and value non-empty)."""
        col = code_col.get(code)
        if col is not None and value not in (None, ""):
            ws.cell(row=row, column=col).value = value
            return True
        return False

    @staticmethod
    def _last_data_row(ws: Worksheet, key_col: Optional[int]) -> int:
        """Find the last row containing sample data in the key column."""
        if not key_col:
            return FIRST_DATA_ROW - 1
        last = FIRST_DATA_ROW - 1
        for row in range(FIRST_DATA_ROW, ws.max_row + 1):
            if ws.cell(row=row, column=key_col).value not in (None, ""):
                last = row
        return last

    # --- saving ------------------------------------------------------------
    def save_workbook(self, job_id: str, filename_hint: str | None = None) -> Path:
        """Save the populated workbook into the generated directory."""
        if self._wb is None:
            raise RuntimeError("Template not loaded — nothing to save.")
        out_dir = Path(self._settings.generated_dir)
        if not out_dir.is_absolute():
            out_dir = (Path.cwd() / out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        stem = Path(filename_hint).stem if filename_hint else "lease"
        safe_stem = "".join(c for c in stem if c.isalnum() or c in ("-", "_")) or "lease"
        out_path = out_dir / f"filled_etl_{safe_stem}_{job_id[:8]}.xlsx"
        self._wb.save(str(out_path))
        logger.info("[ExcelWorkbookService] Saved populated workbook {}", out_path)
        return out_path
