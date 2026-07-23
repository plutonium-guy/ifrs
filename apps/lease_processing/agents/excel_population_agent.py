"""Excel Population Agent — fills the master IFRS16 ETL workbook.

Takes the structured lease extraction and produces the completed ETL workbook
(``filled_etl.xlsx``), the primary business deliverable. Delegates all
openpyxl work to :class:`ExcelWorkbookService` so structure/formatting/formulas
and hidden sheets are preserved.
"""
from __future__ import annotations

from loguru import logger

from apps.lease_processing.schemas.etl_models import ETLWorkbookOutput
from apps.lease_processing.schemas.lease_models import ExtractedLease
from apps.lease_processing.integrations.excel_service import ExcelWorkbookService


class ExcelPopulationAgent:
    def __init__(self, service: ExcelWorkbookService | None = None) -> None:
        self._service = service or ExcelWorkbookService()

    async def run(
        self,
        extracted: ExtractedLease,
        job_id: str,
        filename_hint: str | None = None,
    ) -> ETLWorkbookOutput:
        logger.info("[ExcelPopulationAgent] Generating ETL workbook for job {}", job_id)
        self._service.load_template()
        header_rows = self._service.populate_header_sheet(extracted)
        element_rows = self._service.populate_element_sheet(extracted)
        out_path = self._service.save_workbook(job_id, filename_hint)

        result = ETLWorkbookOutput(
            generated_file_path=str(out_path),
            header_rows_written=header_rows,
            element_rows_written=element_rows,
            workbook_name=out_path.name,
        )
        logger.info(
            "[ExcelPopulationAgent] Workbook {} ready ({} header row, {} element rows)",
            result.workbook_name,
            result.header_rows_written,
            result.element_rows_written,
        )
        return result
