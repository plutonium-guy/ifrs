"""Azure OpenAI service for structured lease field extraction.

Uses LangChain's AzureChatOpenAI with structured output bound to the
ExtractedLease Pydantic model. Falls back to a deterministic mock extraction
when Azure OpenAI is not configured so the workflow remains runnable.
"""
from __future__ import annotations

import re

from loguru import logger

from config.settings import Settings, get_settings
from apps.lease_processing.domain.etl_dropdowns import (
    ASSET_CLASS_VALUES,
    CONTRACT_ELEMENT_VALUES,
    FREQUENCY_VALUES,
    INTRA_EXTRA_VALUES,
    LEASE_TYPE_VALUES,
    LESSOR_LESSEE_VALUES,
    RATE_TYPE_VALUES,
)
from apps.lease_processing.schemas.lease_models import ExtractedLease

SYSTEM_PROMPT = """You are a senior IFRS16 lease accounting expert extracting structured \
data from lease agreements for an ETL pipeline.

GOAL
Populate EVERY field in the provided schema. Do not stop after the first few obvious \
fields — scan the entire document (recitals, definitions, term, rent, payment, \
options, escalation, sublease, special conditions, appendices/schedules) and fill in \
as many fields as the text supports.

MANDATORY ELIGIBILITY FIELDS (must be found before a lease can be processed)
Actively look for and populate these — they gate downstream processing:
- lease_type (Operating/Finance), lessor_lessee (Lessee/Lessor/Sublessor)
- lease_provider (Lessor) and contracting_party (Lessee)
- signed_by_lessor and signed_by_lessee (true if the contract is executed/signed by \
  that party — look for signature blocks, 'signed', 'executed', 'in witness whereof')
- start_date and end_date
- identified_asset, asset_class (Asset Type), contract_description (Asset Description), \
  location_of_asset (Asset Location)
- economic_benefits_to_gsk and right_to_direct_use (IFRS16 control criteria — quote or \
  summarise the clause evidencing GSK obtains the economic benefits and directs use)
- non_lease_components and lease_components

GROUNDING RULES
- Prefer values explicitly stated in the document.
- You MAY perform simple, deterministic derivations that are unambiguous:
  * Compute end_date from start_date + a stated term/duration (e.g. 36 months, 5 years).
  * Normalise dates to ISO format YYYY-MM-DD.
  * Convert written amounts to plain numbers (strip currency symbols/separators/words):
    "40,600,000 VND" -> amount 40600000, currency "VND".
  * Map currency words/symbols to ISO 4217 codes (dong->VND, $->USD, etc.).
  * Classify asset_class and frequency from the described asset/wording.
- Do NOT hallucinate names, addresses, dates or amounts that are not supported by the text.
- If, after a genuine search, a value truly cannot be found or derived, return null \
(or 0 for delay_days/delay_months).

CONTROLLED VOCABULARY (ETL dropdown fields)
Some fields are written into Excel dropdown cells and therefore MUST use exactly one \
of the allowed values below (choose the closest match; never invent a new value):
- asset_class: {asset_class}
- lease_type: {lease_type}
- lessor_lessee: {lessor_lessee}
- rate_type: {rate_type}
- external_or_intercompany: {intra_extra}
- element.contract_element: {contract_element}
- element.frequency: {frequency}
- element.currency: a valid ISO 4217 code (e.g. VND, USD, EUR, GBP, INR).
Map synonyms to the allowed value, e.g. 'Basic Rent'/'Additional Rent' -> 'Rent', \
'Service Charge'/'Management Fee' -> 'Service', 'Maintenance' -> 'Common Area \
Maintenance', 'annual' -> 'Yearly', 'semi-annual' -> 'Half-Yearly', \
'one-time'/'installments' -> 'Single Payment', 'Warehouse'/'Office' -> 'Land & Buildings'.

ELEMENTS (payment streams)
Create a SEPARATE element for every distinct financial obligation, including but not \
limited to: basic/base rent, additional rent, service/management charges, common area \
fees, maintenance, insurance, VAT/taxes, security deposit, and any one-off payments. \
Do not merge different obligations into one element.

OPTIONS
Capture every renewal, termination and purchase option separately. For \
reasonably_certain, apply IFRS16 judgement based on incentives, penalties and \
economic terms; use true/false and reserve null only when there is no basis at all.

INDEXATION
Capture every rent escalation / CPI / market-review clause with its rate and frequency.

OUTPUT
Return ONLY valid JSON matching the provided schema. Never return free text or commentary.
""".format(
    asset_class=", ".join(ASSET_CLASS_VALUES),
    lease_type=", ".join(LEASE_TYPE_VALUES),
    lessor_lessee=", ".join(LESSOR_LESSEE_VALUES),
    rate_type=", ".join(RATE_TYPE_VALUES),
    intra_extra=", ".join(INTRA_EXTRA_VALUES),
    contract_element=", ".join(CONTRACT_ELEMENT_VALUES),
    frequency=", ".join(FREQUENCY_VALUES),
)


class AzureOpenAIService:
    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    async def extract_lease_fields(self, text: str) -> ExtractedLease:
        """Extract structured IFRS16 lease fields from English text.

        For small documents a single LLM call is made. For large documents
        (e.g. 100-300 page leases) the text is split into overlapping chunks,
        each extracted concurrently, and the partial results are merged.
        """
        if not text.strip():
            return ExtractedLease()

        if not self._settings.openai_configured:
            logger.warning("Azure OpenAI not configured — using mock extraction.")
            return self._mock_extraction(text)

        if self._settings.extraction_use_token_sizing:
            token_count = _count_tokens(text, self._settings.extraction_token_encoding)
            if token_count <= self._settings.extraction_chunk_token_limit:
                return await self._extract_with_llm(text)
            return await self._extract_large_document(text)

        limit = self._settings.extraction_chunk_char_limit
        if len(text) <= limit:
            return await self._extract_with_llm(text)

        return await self._extract_large_document(text)

    # --- combined extraction + evidence (single pass) --------------------
    async def extract_lease_with_evidence(
        self, text: str, pages: list[str] | None = None
    ) -> tuple["ExtractedLease", list]:
        """Extract lease fields AND per-field provenance in a single LLM call.

        Returns ``(ExtractedLease, list[FieldEvidence])``. Any populated field
        the LLM does not return evidence for is backfilled with the deterministic
        heuristic so every value is grounded. Falls back to the mock extractor +
        heuristic evidence when Azure OpenAI is not configured.
        """
        from apps.lease_processing.schemas.lease_models import ExtractedLease

        if not text.strip():
            return ExtractedLease(), []

        if not self._settings.openai_configured:
            logger.warning("Azure OpenAI not configured — using mock extraction + heuristic evidence.")
            extracted = self._mock_extraction(text)
            evidence = _heuristic_evidence(_iter_populated_fields(extracted), pages or [], text)
            return extracted, evidence

        if self._settings.extraction_use_token_sizing:
            token_count = _count_tokens(text, self._settings.extraction_token_encoding)
            if token_count <= self._settings.extraction_chunk_token_limit:
                extracted, llm_evidence = await self._extract_with_evidence_llm(text, pages or [])
            else:
                extracted, llm_evidence = await self._extract_large_document_with_evidence(text)
        else:
            limit = self._settings.extraction_chunk_char_limit
            if len(text) <= limit:
                extracted, llm_evidence = await self._extract_with_evidence_llm(text, pages or [])
            else:
                extracted, llm_evidence = await self._extract_large_document_with_evidence(text)

        evidence = _reconcile_evidence(extracted, llm_evidence, pages or [], text)
        return extracted, evidence

    async def _extract_with_evidence_llm(
        self, text: str, pages: list[str]
    ) -> tuple["ExtractedLease", list]:
        logger.info("Extracting lease fields + evidence via Azure OpenAI (single call)")
        structured = self._build_structured_llm_with_evidence()
        return await self._invoke_structured_with_evidence(structured, text, pages)

    async def _extract_large_document_with_evidence(
        self, text: str
    ) -> tuple["ExtractedLease", list]:
        import asyncio


        if self._settings.extraction_use_token_sizing:
            chunks = _split_into_chunks_by_tokens(
                text,
                self._settings.extraction_chunk_token_limit,
                self._settings.extraction_chunk_token_overlap,
                self._settings.extraction_token_encoding,
            )
        else:
            chunks = _split_into_chunks(
                text,
                self._settings.extraction_chunk_char_limit,
                self._settings.extraction_chunk_overlap,
            )

        logger.info(
            "[AzureOpenAIService] Large document split into {} chunk(s) for "
            "combined extraction+evidence",
            len(chunks),
        )

        structured = self._build_structured_llm_with_evidence()
        semaphore = asyncio.Semaphore(self._settings.extraction_max_concurrency)
        total = len(chunks)

        async def run_chunk(index: int, chunk: str):
            async with semaphore:
                logger.info("[AzureOpenAIService] Extracting chunk {}/{}", index + 1, total)
                # Per-chunk page numbers are unknown, so no page annotation here.
                return await self._invoke_structured_with_evidence(
                    structured, chunk, [], index, total
                )

        results = await asyncio.gather(
            *(run_chunk(i, c) for i, c in enumerate(chunks)),
            return_exceptions=True,
        )

        partials: list[ExtractedLease] = []
        all_evidence: list = []
        for i, res in enumerate(results):
            if isinstance(res, Exception):
                logger.error("[AzureOpenAIService] Chunk {}/{} failed: {}", i + 1, total, res)
                continue
            extracted_i, evidence_i = res
            partials.append(extracted_i)
            all_evidence.extend(evidence_i)

        merged = _merge_extractions(partials)
        # Chunk-local list indices (elements[0], options[1], ...) no longer point
        # at the right rows after merge dedupes/concatenates; re-point them so the
        # LLM's provenance survives reconciliation instead of being discarded.
        all_evidence = _reindex_chunk_evidence(merged, all_evidence)
        return merged, all_evidence

    async def _invoke_structured_with_evidence(
        self, structured, chunk: str, pages: list[str], index: int = 0, total: int = 1
    ) -> tuple["ExtractedLease", list]:
        from langchain_core.messages import HumanMessage, SystemMessage

        from apps.lease_processing.schemas.lease_models import (
            ExtractedLease,
            ExtractedLeaseWithEvidence,
        )

        annotated = _page_annotated_text(pages, chunk)
        section = (
            f"This is section {index + 1} of {total} of a single lease agreement. "
            if total > 1
            else ""
        )
        instruction = (
            f"{section}Extract the IFRS16 lease fields from the agreement text below AND, "
            "for EVERY field you populate, add a matching provenance record to 'evidence'. "
            "Pages are delimited by markers like '<<<PAGE n>>>' where present. Populate as "
            "many schema fields as the text supports (header, all payment elements, all "
            "options, and all indexation clauses). Each evidence record must contain: "
            "'field' (dotted path, e.g. header.lease_type, elements[0].amount, "
            "options[0].type, indexation_clauses[0].percentage), 'value', 'page' (1-based, or "
            "null if unknown), 'source_text' (quote the FULL surrounding context the value "
            "was taken from — not just the single sentence: include the complete clause or "
            "paragraph plus any heading, label or adjacent sentence needed to understand it, "
            "typically 2-5 sentences or the whole clause, verbatim in the document's own "
            "language), 'reason' (a detailed explanation of how the value was determined or "
            "derived, referencing the specific wording/numbers in source_text — if the value "
            "was computed, show the derivation), and 'confidence' (0-1). Return one evidence "
            "record per populated field — do not omit elements, options or indexation "
            "clauses.\n\n"
            f"Lease agreement text:\n\n{annotated}"
        )
        messages = [
            SystemMessage(content=SYSTEM_PROMPT),
            HumanMessage(content=instruction),
        ]
        result = await structured.ainvoke(messages)
        combined = (
            result
            if isinstance(result, ExtractedLeaseWithEvidence)
            else ExtractedLeaseWithEvidence.model_validate(result)
        )
        evidence = list(combined.evidence)
        extracted = ExtractedLease.model_validate(
            combined.model_dump(exclude={"evidence"})
        )
        return extracted, evidence

    def _build_structured_llm_with_evidence(self):
        from langchain_openai import AzureChatOpenAI

        from apps.lease_processing.integrations.azure_auth import get_kong_token_provider
        from apps.lease_processing.schemas.lease_models import ExtractedLeaseWithEvidence

        bearer_token = get_kong_token_provider().get_token()
        llm = AzureChatOpenAI(
            azure_endpoint=self._settings.azure_openai_endpoint,
            azure_ad_token=bearer_token,
            azure_deployment=self._settings.azure_openai_deployment,
            model=self._settings.azure_openai_deployment,
            api_version=self._settings.azure_openai_api_version,
            temperature=0,
        )
        return llm.with_structured_output(
            ExtractedLeaseWithEvidence, method="function_calling"
        )

    # --- field-level provenance / evidence (second pass) -----------------
    async def extract_field_evidence(
        self, text: str, extracted: "ExtractedLease", pages: list[str] | None = None
    ) -> list:
        """Produce provenance for every populated field of ``extracted``.

        Returns a list of ``FieldEvidence`` describing, for each non-null field,
        the page number, the exact source clause/paragraph, a reason for the
        extraction and a confidence score. Falls back to a deterministic
        text-search heuristic when Azure OpenAI is not configured, and backfills
        any field the LLM omits so every populated value stays grounded.
        """
        populated = _iter_populated_fields(extracted)
        if not populated:
            return []

        if not self._settings.openai_configured:
            logger.warning("Azure OpenAI not configured — using heuristic evidence.")
            return _heuristic_evidence(populated, pages or [], text)

        try:
            llm_evidence = await self._extract_evidence_with_llm(text, populated, pages or [])
        except Exception as exc:  # noqa: BLE001 - evidence is best-effort
            logger.warning("[AzureOpenAIService] Evidence extraction failed: {}", exc)
            return _heuristic_evidence(populated, pages or [], text)

        return _reconcile_evidence(extracted, llm_evidence, pages or [], text)

    async def _extract_evidence_with_llm(
        self, text: str, populated: list[tuple[str, object]], pages: list[str]
    ) -> list:
        from langchain_core.messages import HumanMessage, SystemMessage

        from apps.lease_processing.schemas.lease_models import FieldEvidenceCollection

        from langchain_openai import AzureChatOpenAI

        from apps.lease_processing.integrations.azure_auth import get_kong_token_provider

        bearer_token = get_kong_token_provider().get_token()
        llm = AzureChatOpenAI(
            azure_endpoint=self._settings.azure_openai_endpoint,
            azure_ad_token=bearer_token,
            azure_deployment=self._settings.azure_openai_deployment,
            model=self._settings.azure_openai_deployment,
            api_version=self._settings.azure_openai_api_version,
            temperature=0,
        ).with_structured_output(FieldEvidenceCollection, method="function_calling")

        annotated = _page_annotated_text(pages, text)
        field_lines = "\n".join(f"- {path} = {value!r}" for path, value in populated)
        instruction = (
            "Below is a lease agreement whose pages are delimited by markers like "
            "'<<<PAGE n>>>' where present. A list of already-extracted fields (with "
            "dotted paths and values) follows. For EACH listed field, locate where in "
            "the document the value comes from and return a provenance record with: the "
            "same 'field' path, the 'value', the 1-based 'page' number (or null if "
            "unknown), 'source_text', 'reason' and 'confidence' (0-1).\n\n"
            "For 'source_text' quote the FULL surrounding context the value was taken "
            "from — not just the single sentence: include the complete clause or "
            "paragraph plus any heading, label or adjacent sentence needed to understand "
            "it, typically 2-5 sentences or the whole clause, verbatim in the document's "
            "own language. For 'reason' give a detailed explanation of how the value was "
            "determined or derived, referencing the specific wording/numbers in "
            "source_text; if a value was derived (e.g. an end date computed from a term), "
            "quote the clause it was derived from and explain the derivation. Return one "
            "record per listed field.\n\n"
            f"Extracted fields:\n{field_lines}\n\n"
            f"Lease agreement:\n\n{annotated}"
        )
        messages = [
            SystemMessage(
                content=(
                    "You are an IFRS16 lease extraction auditor. You explain and ground "
                    "each extracted field against the source document. Return ONLY valid "
                    "JSON matching the schema."
                )
            ),
            HumanMessage(content=instruction),
        ]
        result = await llm.ainvoke(messages)
        collection = (
            result
            if isinstance(result, FieldEvidenceCollection)
            else FieldEvidenceCollection.model_validate(result)
        )
        return list(collection.evidence)

    # --- large-document map-reduce ---------------------------------------
    async def _extract_large_document(self, text: str) -> ExtractedLease:
        import asyncio

        if self._settings.extraction_use_token_sizing:
            chunks = _split_into_chunks_by_tokens(
                text,
                self._settings.extraction_chunk_token_limit,
                self._settings.extraction_chunk_token_overlap,
                self._settings.extraction_token_encoding,
            )
            size_desc = (
                f"{_count_tokens(text, self._settings.extraction_token_encoding)} tokens"
            )
        else:
            chunks = _split_into_chunks(
                text,
                self._settings.extraction_chunk_char_limit,
                self._settings.extraction_chunk_overlap,
            )
            size_desc = f"{len(text)} chars"

        logger.info(
            "[AzureOpenAIService] Large document ({}) split into {} chunk(s) "
            "for map-reduce extraction",
            size_desc,
            len(chunks),
        )

        llm = self._build_structured_llm()
        semaphore = asyncio.Semaphore(self._settings.extraction_max_concurrency)
        total = len(chunks)

        async def run_chunk(index: int, chunk: str) -> ExtractedLease:
            async with semaphore:
                logger.info("[AzureOpenAIService] Extracting chunk {}/{}", index + 1, total)
                return await self._invoke_structured(llm, chunk, index, total)

        results = await asyncio.gather(
            *(run_chunk(i, c) for i, c in enumerate(chunks)),
            return_exceptions=True,
        )

        partials: list[ExtractedLease] = []
        for i, res in enumerate(results):
            if isinstance(res, Exception):
                logger.error("[AzureOpenAIService] Chunk {}/{} failed: {}", i + 1, total, res)
                continue
            partials.append(res)

        merged = _merge_extractions(partials)
        logger.info(
            "[AzureOpenAIService] Merged {} chunk result(s) -> {} element(s), "
            "{} option(s), {} indexation clause(s)",
            len(partials),
            len(merged.elements),
            len(merged.options),
            len(merged.indexation_clauses),
        )
        return merged

    # --- LLM plumbing -----------------------------------------------------
    def _build_structured_llm(self):
        from langchain_openai import AzureChatOpenAI

        from apps.lease_processing.integrations.azure_auth import get_kong_token_provider

        bearer_token = get_kong_token_provider().get_token()
        llm = AzureChatOpenAI(
            azure_endpoint=self._settings.azure_openai_endpoint,
            azure_ad_token=bearer_token,
            azure_deployment=self._settings.azure_openai_deployment,
            model=self._settings.azure_openai_deployment,
            api_version=self._settings.azure_openai_api_version,
            temperature=0,
        )
        return llm.with_structured_output(ExtractedLease)

    async def _invoke_structured(
        self, structured, chunk: str, index: int = 0, total: int = 1
    ) -> ExtractedLease:
        from langchain_core.messages import HumanMessage, SystemMessage

        if total > 1:
            instruction = (
                f"This is section {index + 1} of {total} of a single lease agreement. "
                "Extract every IFRS16 field that appears in THIS section only. "
                "Some fields (e.g. header details) may not be present here — return null "
                "for anything not in this section rather than guessing. Capture ALL payment "
                "elements, options and indexation clauses found in this section.\n\n"
                f"Lease agreement section:\n\n{chunk}"
            )
        else:
            instruction = (
                "Extract the IFRS16 lease fields from the agreement below. "
                "Work through the whole document and populate as many schema "
                "fields as the text supports (header, all payment elements, all "
                "options, and all indexation clauses).\n\n"
                f"Lease agreement text:\n\n{chunk}"
            )

        messages = [
            SystemMessage(content=SYSTEM_PROMPT),
            HumanMessage(content=instruction),
        ]
        result = await structured.ainvoke(messages)
        if isinstance(result, ExtractedLease):
            return result
        return ExtractedLease.model_validate(result)

    async def _extract_with_llm(self, text: str) -> ExtractedLease:
        logger.info("Extracting lease fields via Azure OpenAI (Kong gateway)")
        structured = self._build_structured_llm()
        return await self._invoke_structured(structured, text, 0, 1)

    @staticmethod
    def _mock_extraction(text: str) -> ExtractedLease:
        """Very small heuristic extractor used only for offline demos.

        It deliberately fabricates **no** financial figures: a mock run must not
        emit an amount or currency that a downstream consumer (or the populated
        ETL workbook) could mistake for a real extraction. Only structural,
        clearly-labelled placeholders derived from keyword presence are set.
        """
        from apps.lease_processing.schemas.lease_models import (
            ElementField,
            HeaderFields,
            IndexationClause,
            LeaseOption,
            OptionType,
        )

        lowered = text.lower()

        header = HeaderFields(
            contract_description="Lease agreement (mock extraction — Azure OpenAI not configured)",
            asset_class="Property" if "property" in lowered or "office" in lowered else None,
        )
        # No amount/currency: an offline mock never invents monetary values.
        elements = [
            ElementField(
                contract_element="Base rent",
                description="Mock element — Azure OpenAI not configured; amount not extracted",
            )
        ]
        options = []
        if "renew" in lowered:
            options.append(LeaseOption(type=OptionType.renewal, reasonably_certain=False))
        if "terminat" in lowered:
            options.append(LeaseOption(type=OptionType.termination, reasonably_certain=False))
        indexation = []
        if "index" in lowered or "cpi" in lowered:
            indexation.append(IndexationClause(indexation_type="CPI"))

        return ExtractedLease(
            header=header,
            elements=elements,
            options=options,
            indexation_clauses=indexation,
        )


# ---------------------------------------------------------------------------
# Map-reduce helpers for very large documents
# ---------------------------------------------------------------------------
# Token counting is used to size chunks against the model's real context budget.
# tiktoken is loaded lazily and cached; if it is unavailable we fall back to a
# character-based estimate (~4 chars/token).
_TOKEN_ENCODER_CACHE: dict[str, object] = {}


def _get_token_encoder(encoding_name: str):
    """Return a cached tiktoken encoder, or ``None`` if tiktoken is unavailable."""
    if encoding_name in _TOKEN_ENCODER_CACHE:
        return _TOKEN_ENCODER_CACHE[encoding_name]
    try:
        import tiktoken

        try:
            encoder = tiktoken.get_encoding(encoding_name)
        except Exception:  # noqa: BLE001 — unknown encoding name
            encoder = tiktoken.get_encoding("cl100k_base")
    except Exception:  # noqa: BLE001 — tiktoken not installed
        logger.warning(
            "tiktoken unavailable — falling back to character-based token estimate."
        )
        encoder = None
    _TOKEN_ENCODER_CACHE[encoding_name] = encoder
    return encoder


def _count_tokens(text: str, encoding_name: str) -> int:
    """Count tokens in ``text`` using tiktoken, with a char-based fallback."""
    encoder = _get_token_encoder(encoding_name)
    if encoder is not None:
        return len(encoder.encode(text))
    # Fallback heuristic: average ~4 characters per token.
    return max(1, (len(text) + 3) // 4)


# ---------------------------------------------------------------------------
# Field-level provenance helpers
# ---------------------------------------------------------------------------
def _iter_populated_fields(extracted: "ExtractedLease") -> list[tuple[str, object]]:
    """Return ``[(dotted_path, value), ...]`` for every non-null extracted field."""
    populated: list[tuple[str, object]] = []

    def _is_empty(value: object) -> bool:
        return value is None or (isinstance(value, str) and value.strip() == "")

    for name, value in extracted.header.model_dump().items():
        if not _is_empty(value):
            populated.append((f"header.{name}", value))

    for i, element in enumerate(extracted.elements):
        for name, value in element.model_dump().items():
            if not _is_empty(value):
                populated.append((f"elements[{i}].{name}", value))

    for i, option in enumerate(extracted.options):
        for name, value in option.model_dump().items():
            if not _is_empty(value):
                populated.append((f"options[{i}].{name}", value))

    for i, clause in enumerate(extracted.indexation_clauses):
        for name, value in clause.model_dump().items():
            if not _is_empty(value):
                populated.append((f"indexation_clauses[{i}].{name}", value))

    return populated


def _page_annotated_text(pages: list[str], fallback_text: str) -> str:
    """Return the document text with ``<<<PAGE n>>>`` markers per page."""
    if not pages:
        return fallback_text
    return "\n\n".join(f"<<<PAGE {i + 1}>>>\n{page}" for i, page in enumerate(pages))


def _find_snippet(value: object, pages: list[str], full_text: str) -> tuple[int | None, str | None]:
    """Locate ``value`` in the document, returning ``(page, source_sentence)``.

    Used by the offline heuristic. Searches per-page (to derive a page number)
    then falls back to the whole text; returns the sentence/line containing the
    match where possible.
    """
    needle = str(value).strip()
    if not needle:
        return None, None
    # Numbers are often formatted with separators in the source; compare loosely.
    candidates = {needle, needle.lower()}
    if isinstance(value, float) and value.is_integer():
        candidates.add(str(int(value)))

    search_spaces: list[tuple[int | None, str]] = []
    if pages:
        search_spaces.extend((i + 1, page) for i, page in enumerate(pages))
    else:
        search_spaces.append((None, full_text))

    for page_no, hay in search_spaces:
        low = hay.lower()
        for cand in candidates:
            pos = low.find(cand.lower())
            if pos != -1:
                # Expand to the surrounding paragraph/clause for richer context:
                # walk back to the start of the paragraph (blank line) and forward
                # a few sentences so the snippet is self-explanatory.
                para_start = hay.rfind("\n\n", 0, pos)
                start = para_start + 2 if para_start != -1 else max(0, pos - 400)
                para_end = hay.find("\n\n", pos)
                # Include up to ~3 sentence terminators after the match.
                cursor = pos
                sentence_end = -1
                for _ in range(3):
                    nxt = hay.find(". ", cursor + 1)
                    if nxt == -1:
                        break
                    sentence_end = nxt + 1
                    cursor = nxt + 1
                candidates_end = [e for e in (para_end, sentence_end) if e != -1]
                if candidates_end:
                    end = min(min(candidates_end), pos + 600)
                    end = max(end, pos + len(cand))
                else:
                    end = min(len(hay), pos + 600)
                return page_no, hay[start:end].strip()
    return None, None


def _heuristic_evidence(
    populated: list[tuple[str, object]], pages: list[str], full_text: str
) -> list:
    """Offline provenance: locate each value in the text via string search."""
    from apps.lease_processing.schemas.lease_models import FieldEvidence

    evidence: list = []
    for path, value in populated:
        page, snippet = _find_snippet(value, pages, full_text)
        found = snippet is not None
        evidence.append(
            FieldEvidence(
                field=path,
                value=str(value),
                page=page,
                source_text=snippet,
                reason=(
                    "Matched the extracted value to this text in the source document."
                    if found
                    else "Value inferred/derived; no verbatim match found in the source text."
                ),
                confidence=0.9 if found else 0.4,
            )
        )
    return evidence


_EVIDENCE_PATH_RE = re.compile(r"^(elements|options|indexation_clauses)\[(\d+)\]\.(.+)$")


def _reindex_chunk_evidence(merged: "ExtractedLease", evidence: list) -> list:
    """Re-point chunk-local list indices in evidence paths to the merged indices.

    Per-chunk extraction numbers ``elements``/``options``/``indexation_clauses``
    from 0 within each chunk; after :func:`_merge_extractions` dedupes and
    concatenates them the positions change, so a path like ``elements[0].amount``
    from chunk 2 no longer references the right merged row. Each such record is
    re-pointed to the merged item whose corresponding field value matches the
    evidence value (each merged row is claimed at most once). Records with no
    match keep their original path — :func:`_reconcile_evidence` then
    de-prioritises them and backfills the gap heuristically. Header paths are
    left unchanged (the header merges to a single record).
    """
    dumped = {
        "elements": [item.model_dump() for item in merged.elements],
        "options": [item.model_dump() for item in merged.options],
        "indexation_clauses": [item.model_dump() for item in merged.indexation_clauses],
    }
    used: dict[str, set[int]] = {name: set() for name in dumped}

    for ev in evidence:
        path = getattr(ev, "field", None)
        match = _EVIDENCE_PATH_RE.match(path) if path else None
        if match is None:
            continue
        coll, _old_idx, field_name = match.group(1), match.group(2), match.group(3)
        target = str(getattr(ev, "value", "")).strip().lower()
        for i, row in enumerate(dumped[coll]):
            if i in used[coll]:
                continue
            cell = row.get(field_name)
            if cell is not None and str(cell).strip().lower() == target:
                used[coll].add(i)
                ev.field = f"{coll}[{i}].{field_name}"
                break
    return evidence


def _reconcile_evidence(
    extracted: "ExtractedLease",
    llm_evidence: list,
    pages: list[str],
    text: str,
) -> list:
    """Ensure every populated field of ``extracted`` has a provenance record.

    The LLM sometimes returns provenance for only a subset of fields (e.g. only
    header fields), which would leave element/option/indexation cells without
    evidence and therefore not clickable in the UI. Any populated field the LLM
    did not cover is backfilled with the deterministic heuristic, and the final
    list is sorted into the natural field order (header, elements, options,
    indexation).
    """
    populated = _iter_populated_fields(extracted)
    if not populated:
        return []

    covered = {getattr(e, "field", None) for e in llm_evidence}
    missing = [(path, value) for path, value in populated if path not in covered]
    evidence = list(llm_evidence)
    if missing:
        logger.info(
            "[AzureOpenAIService] Backfilling heuristic evidence for {} field(s) "
            "not covered by the LLM",
            len(missing),
        )
        evidence += _heuristic_evidence(missing, pages, text)

    order = {path: i for i, (path, _) in enumerate(populated)}
    evidence.sort(key=lambda e: order.get(getattr(e, "field", ""), 1_000_000))
    return evidence


def _split_into_chunks_by_tokens(
    text: str, token_limit: int, token_overlap: int, encoding_name: str
) -> list[str]:
    """Split ``text`` into <= ``token_limit`` token chunks with token overlap.

    Boundaries are preferred at paragraph, then line, then sentence, then word
    breaks so clauses are not cut mid-sentence. Sizing is measured in tokens so
    each chunk fits the model's context window regardless of character density.
    If tiktoken is unavailable, this falls back to character-based splitting
    using an approximate 4 chars/token ratio.
    """
    if token_limit <= 0:
        return [text]

    encoder = _get_token_encoder(encoding_name)
    if encoder is None:
        # No tokenizer — approximate via characters (~4 chars/token).
        return _split_into_chunks(text, token_limit * 4, token_overlap * 4)

    tokens = encoder.encode(text)
    if len(tokens) <= token_limit:
        return [text]

    overlap = max(0, min(token_overlap, token_limit // 2))
    chunks: list[str] = []
    start = 0
    n = len(tokens)
    while start < n:
        end = min(start + token_limit, n)
        chunk_text = encoder.decode(tokens[start:end])

        if end < n:
            # Prefer to end the chunk on a natural boundary near the tail.
            search_from = max(int(len(chunk_text) * 0.6), 0)
            cut = -1
            for sep in ("\n\n", "\n", ". ", " "):
                pos = chunk_text.rfind(sep, search_from)
                if pos != -1:
                    cut = pos + len(sep)
                    break
            if cut > 0:
                chunk_text = chunk_text[:cut]
                # Re-align token cursor to the trimmed text length.
                end = start + len(encoder.encode(chunk_text))

        chunks.append(chunk_text)
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return chunks


def _split_into_chunks(text: str, limit: int, overlap: int) -> list[str]:
    """Split ``text`` into <= ``limit`` char chunks with ``overlap`` char overlap.

    Splitting prefers paragraph boundaries (double newline) and then single
    newlines so clauses are not cut mid-sentence. Overlap carries context across
    boundaries so a clause spanning two chunks is still captured in at least one.
    """
    if limit <= 0 or len(text) <= limit:
        return [text]
    overlap = max(0, min(overlap, limit // 2))

    chunks: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + limit, n)
        if end < n:
            # Try to break on a paragraph, then a line, then a space.
            window_start = max(start + limit - overlap, start)
            candidate = -1
            for sep in ("\n\n", "\n", ". ", " "):
                pos = text.rfind(sep, window_start, end)
                if pos != -1 and pos > start:
                    candidate = pos + len(sep)
                    break
            if candidate != -1:
                end = candidate
        chunks.append(text[start:end])
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return chunks


def _merge_extractions(partials: list["ExtractedLease"]) -> "ExtractedLease":
    """Merge chunk-level extractions into one deduplicated ExtractedLease.

    * Header — first non-empty value wins for each field (header details almost
      always appear at the start of the document / first chunk).
    * Elements / options / indexation — concatenated across chunks with
      near-duplicate rows removed (overlap regions produce duplicates).
    """
    from apps.lease_processing.schemas.lease_models import (
        ElementField,
        HeaderFields,
        IndexationClause,
        LeaseOption,
    )

    if not partials:
        return ExtractedLease()

    # --- header: first non-null value per field ---
    # Exception: boolean fields (e.g. signed_by_lessor/lessee) are OR-merged.
    # Signatures usually live in the signature block at the *end* of a document,
    # so an early chunk reporting False must not shadow a later chunk's True —
    # any chunk that evidences the signature wins.
    header_data: dict = {}
    for name in HeaderFields.model_fields:
        values = [
            getattr(part.header, name, None)
            for part in partials
            if getattr(part.header, name, None) not in (None, "")
        ]
        if not values:
            continue
        if any(isinstance(v, bool) for v in values):
            header_data[name] = True if any(v is True for v in values) else False
        else:
            header_data[name] = values[0]
    merged_header = HeaderFields(**header_data)

    # --- de-duplicating collectors ---
    def key_of(model, fields: tuple[str, ...]) -> tuple:
        return tuple(
            str(getattr(model, f, None)).strip().lower() if getattr(model, f, None) is not None else None
            for f in fields
        )

    elements: list[ElementField] = []
    seen_el: set = set()
    for part in partials:
        for el in part.elements:
            k = key_of(el, ("contract_element", "description", "amount", "start_date", "end_date"))
            if k in seen_el:
                continue
            seen_el.add(k)
            elements.append(el)

    options: list[LeaseOption] = []
    seen_op: set = set()
    for part in partials:
        for op in part.options:
            k = key_of(op, ("type", "effective_date"))
            if k in seen_op:
                continue
            seen_op.add(k)
            options.append(op)

    indexation: list[IndexationClause] = []
    seen_ix: set = set()
    for part in partials:
        for ix in part.indexation_clauses:
            k = key_of(ix, ("indexation_type", "reference_date", "frequency", "percentage"))
            if k in seen_ix:
                continue
            seen_ix.add(k)
            indexation.append(ix)

    return ExtractedLease(
        header=merged_header,
        elements=elements,
        options=options,
        indexation_clauses=indexation,
    )
