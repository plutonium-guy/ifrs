"""LangGraph workflow wiring the lease-processing agents together."""
from __future__ import annotations

from pathlib import Path
from typing import Optional, TypedDict

from loguru import logger

from apps.lease_processing.agents.etl_mapper_agent import EtlMapperAgent
from apps.lease_processing.agents.evidence_agent import EvidenceAgent
from apps.lease_processing.agents.excel_population_agent import ExcelPopulationAgent
from apps.lease_processing.agents.lease_extractor_agent import LeaseExtractorAgent
from apps.lease_processing.agents.ocr_agent import OcrAgent
from apps.lease_processing.agents.translator_agent import TranslatorAgent
from apps.lease_processing.agents.validation_agent import ValidationAgent
from apps.lease_processing.schemas.etl_models import EtlOutput
from apps.lease_processing.schemas.lease_models import ExtractedLease, ValidationResult
from apps.lease_processing.integrations.ocr_translation_cache import (
    CachedOcr,
    CachedTranslation,
    compute_file_hash,
    get_cache,
)
from config.settings import get_settings


class WorkflowState(TypedDict, total=False):
    file_path: str
    file_hash: Optional[str]
    filename: Optional[str]
    job_id: Optional[str]
    file_size: Optional[int]
    ocr_cache_hit: bool
    translation_cache_hit: bool
    raw_text: str
    language: Optional[str]
    page_count: int
    pages: list
    original_language: Optional[str]
    translated_text: str
    translated_pages: list
    extracted_fields: dict
    field_evidence: list
    validation_result: dict
    etl_output: dict
    workbook_output: Optional[dict]
    error: Optional[str]


class LeaseWorkflow:
    """Encapsulates the compiled LangGraph state machine."""

    def __init__(self) -> None:
        self._ocr = OcrAgent()
        self._translator = TranslatorAgent()
        self._extractor = LeaseExtractorAgent()
        self._evidence = EvidenceAgent()
        self._validator = ValidationAgent()
        self._mapper = EtlMapperAgent()
        self._populator = ExcelPopulationAgent()
        self._cache = get_cache()
        self._graph = self._build_graph()

    def _build_graph(self):
        from langgraph.graph import END, StateGraph

        graph = StateGraph(WorkflowState)
        graph.add_node("ocr", self._ocr_node)
        graph.add_node("translate", self._translate_node)
        graph.add_node("extract", self._extract_node)
        graph.add_node("validate", self._validate_node)
        graph.add_node("map", self._map_node)
        graph.add_node("populate", self._populate_node)

        graph.set_entry_point("ocr")
        graph.add_edge("ocr", "translate")
        graph.add_edge("translate", "extract")
        graph.add_edge("extract", "validate")
        graph.add_edge("validate", "map")
        graph.add_edge("map", "populate")
        graph.add_edge("populate", END)
        return graph.compile()

    # --- graph nodes -----------------------------------------------------
    async def _ocr_node(self, state: WorkflowState) -> WorkflowState:
        file_hash = state.get("file_hash")
        if file_hash:
            entry = self._cache.load(file_hash)
            if entry and entry.ocr:
                logger.info("[LeaseWorkflow] OCR cache hit for {} — skipping OCR", file_hash[:12])
                return {
                    "raw_text": entry.ocr.raw_text,
                    "language": entry.ocr.language,
                    "page_count": entry.ocr.page_count,
                    "pages": entry.ocr.pages or [],
                    "ocr_cache_hit": True,
                }

        result = await self._ocr.run(state["file_path"])
        if file_hash:
            self._cache.save_ocr(
                file_hash,
                CachedOcr(
                    raw_text=result.raw_text,
                    language=result.language,
                    page_count=result.page_count,
                    pages=result.pages,
                ),
                filename=state.get("filename"),
                file_size=state.get("file_size"),
            )
        return {
            "raw_text": result.raw_text,
            "language": result.language,
            "page_count": result.page_count,
            "pages": result.pages,
            "ocr_cache_hit": False,
        }

    async def _translate_node(self, state: WorkflowState) -> WorkflowState:
        # Translation is optional. When disabled, the original-language OCR text
        # is used everywhere (extraction and evidence) and translation is skipped.
        if not get_settings().translation_enabled:
            logger.info(
                "[LeaseWorkflow] Translation disabled — using original-language text"
            )
            return {
                "original_language": state.get("language"),
                "translated_text": state.get("raw_text", ""),
                "translated_pages": state.get("pages") or [],
                "translation_cache_hit": False,
            }

        file_hash = state.get("file_hash")
        if file_hash:
            entry = self._cache.load(file_hash)
            if entry and entry.translation:
                logger.info(
                    "[LeaseWorkflow] Translation cache hit for {} — skipping translation",
                    file_hash[:12],
                )
                return {
                    "original_language": entry.translation.original_language,
                    "translated_text": entry.translation.translated_text,
                    "translated_pages": entry.translation.translated_pages or [],
                    "translation_cache_hit": True,
                }

        result = await self._translator.run(
            state.get("raw_text", ""),
            state.get("language"),
            state.get("pages") or [],
        )
        if file_hash:
            self._cache.save_translation(
                file_hash,
                CachedTranslation(
                    original_language=result.original_language,
                    translated_text=result.translated_text,
                    translated_pages=result.translated_pages,
                ),
                filename=state.get("filename"),
                file_size=state.get("file_size"),
            )
        return {
            "original_language": result.original_language,
            "translated_text": result.translated_text,
            "translated_pages": result.translated_pages,
            "translation_cache_hit": False,
        }

    async def _extract_node(self, state: WorkflowState) -> WorkflowState:
        # Text/pages selection follows the translation flag:
        #   * translation enabled  -> use translated (English) text everywhere,
        #     with page-mapped translated pages so provenance keeps real page
        #     numbers (falls back to a single blob when per-page translation is
        #     unavailable);
        #   * translation disabled -> use the original OCR text + real pages.
        settings = get_settings()
        if settings.translation_enabled:
            text = state.get("translated_text", "") or state.get("raw_text", "")
            pages = state.get("translated_pages") or []
        else:
            text = state.get("raw_text", "") or state.get("translated_text", "")
            pages = state.get("pages") or []

        # Two-pass (default): a dedicated extraction call enumerates ALL payment
        # elements, options and indexation clauses without also having to emit
        # evidence, then a second pass grounds every populated field. This is far
        # more complete than the combined single call. Set SINGLE_CALL_EXTRACTION
        # to trade completeness for fewer tokens.
        if not settings.single_call_extraction:
            extracted = await self._extractor.run(text)
            try:
                evidence = await self._evidence.run(extracted, text, pages)
                field_evidence = [e.model_dump() for e in evidence]
            except Exception as exc:  # noqa: BLE001 - provenance is best-effort
                logger.warning("[LeaseWorkflow] Evidence step failed: {}", exc)
                field_evidence = []
            return {
                "extracted_fields": extracted.model_dump(),
                "field_evidence": field_evidence,
            }

        # Single combined call (token-optimised).
        try:
            extracted, evidence = await self._extractor.run_with_evidence(text, pages)
            return {
                "extracted_fields": extracted.model_dump(),
                "field_evidence": [e.model_dump() for e in evidence],
            }
        except Exception as exc:  # noqa: BLE001 - provenance is best-effort
            logger.warning(
                "[LeaseWorkflow] Combined extraction+evidence failed ({}); "
                "falling back to extraction only",
                exc,
            )
            extracted = await self._extractor.run(text)
            return {"extracted_fields": extracted.model_dump(), "field_evidence": []}

    async def _validate_node(self, state: WorkflowState) -> WorkflowState:
        extracted = ExtractedLease.model_validate(state.get("extracted_fields", {}))
        result = await self._validator.run(extracted)
        return {"validation_result": result.model_dump()}

    async def _map_node(self, state: WorkflowState) -> WorkflowState:
        extracted = ExtractedLease.model_validate(state.get("extracted_fields", {}))
        output = await self._mapper.run(extracted)
        return {"etl_output": output.model_dump()}

    async def _populate_node(self, state: WorkflowState) -> WorkflowState:
        extracted = ExtractedLease.model_validate(state.get("extracted_fields", {}))
        job_id = state.get("job_id") or "job"
        try:
            workbook = await self._populator.run(
                extracted, job_id=job_id, filename_hint=state.get("filename")
            )
            return {"workbook_output": workbook.model_dump()}
        except Exception as exc:  # noqa: BLE001
            logger.exception("[LeaseWorkflow] ETL workbook population failed")
            return {"workbook_output": None, "error": f"Workbook generation failed: {exc}"}

    # --- public API ------------------------------------------------------
    async def run(self, file_path: str, filename: str | None = None, job_id: str | None = None) -> WorkflowState:
        logger.info("[LeaseWorkflow] Starting workflow for {}", file_path)
        try:
            initial_state: WorkflowState = {
                "file_path": file_path,
                "filename": filename,
                "job_id": job_id,
            }
            try:
                path = Path(file_path)
                initial_state["file_hash"] = compute_file_hash(path)
                initial_state["file_size"] = path.stat().st_size
            except OSError as exc:  # noqa: BLE001
                logger.warning("[LeaseWorkflow] Could not hash file (cache disabled): {}", exc)
            final_state = await self._graph.ainvoke(initial_state)
            logger.info("[LeaseWorkflow] Workflow completed")
            return final_state  # type: ignore[return-value]
        except Exception as exc:  # noqa: BLE001
            logger.exception("[LeaseWorkflow] Workflow failed")
            return {
                "file_path": file_path,
                "error": str(exc),
                "extracted_fields": ExtractedLease().model_dump(),
                "validation_result": ValidationResult(
                    is_valid=False, errors=[f"Workflow error: {exc}"]
                ).model_dump(),
                "etl_output": EtlOutput().model_dump(),
            }


_workflow: LeaseWorkflow | None = None


def get_workflow() -> LeaseWorkflow:
    global _workflow
    if _workflow is None:
        _workflow = LeaseWorkflow()
    return _workflow
