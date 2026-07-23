"""OCR Agent — extracts raw text from an uploaded document."""
from __future__ import annotations

from loguru import logger

from apps.lease_processing.schemas.lease_models import OcrResult
from apps.lease_processing.integrations.document_intelligence import DocumentIntelligenceService


class OcrAgent:
    def __init__(self, service: DocumentIntelligenceService | None = None) -> None:
        self._service = service or DocumentIntelligenceService()

    async def run(self, file_path: str) -> OcrResult:
        logger.info("[OcrAgent] Processing {}", file_path)
        result = await self._service.extract_text(file_path)
        logger.info("[OcrAgent] Extracted {} chars across {} page(s)", len(result.raw_text), result.page_count)
        return result
