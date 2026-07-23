"""Azure Translator service wrapper.

Detects language and translates non-English text to English using the Azure AI
Translation Text client. Falls back to a pass-through when not configured.
"""
from __future__ import annotations

from loguru import logger

from config.settings import Settings, get_settings
from apps.lease_processing.schemas.lease_models import TranslationResult


class TranslatorService:
    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    async def translate_to_english(
        self, text: str, pages: list[str] | None = None
    ) -> TranslationResult:
        """Translate text to English, detecting the source language.

        When ``pages`` (per-page OCR text) is supplied, each page is translated
        independently so the resulting ``translated_pages`` stay aligned 1:1 with
        the source pages — this preserves real page numbers for field provenance.
        """
        if not text.strip() and not (pages and any(p.strip() for p in pages)):
            return TranslationResult(
                original_language=None, translated_text="", translated_pages=[]
            )

        if self._settings.translator_configured:
            return await self._translate_with_azure(text, pages or [])

        logger.warning("Azure Translator not configured — returning text unchanged.")
        return TranslationResult(
            original_language="unknown",
            translated_text=text,
            translated_pages=list(pages or []),
        )

    async def _translate_with_azure(
        self, text: str, pages: list[str]
    ) -> TranslationResult:
        from azure.ai.translation.text.aio import TextTranslationClient

        from apps.lease_processing.integrations.azure_auth import get_service_principal_credential

        credential = get_service_principal_credential(self._settings)
        client = TextTranslationClient(
            endpoint=self._settings.azure_translator_endpoint,
            credential=credential,
            region=self._settings.azure_translator_region or None,
        )
        async with client:
            if pages:
                logger.info(
                    "Translating {} page(s) via Azure Translator (page-mapped)", len(pages)
                )
                translated_pages, detected_language = await self._translate_pages(client, pages)
                return TranslationResult(
                    original_language=detected_language,
                    translated_text="\n\n".join(translated_pages),
                    translated_pages=translated_pages,
                )

            logger.info("Translating text via Azure Translator ({} chars)", len(text))
            # Chunk to respect Azure request-size limits.
            chunks = self._chunk(text, 45000)
            translated_parts: list[str] = []
            detected_language: str | None = None
            for chunk in chunks:
                response = await client.translate(body=[chunk], to_language=["en"])
                item = response[0]
                if item.detected_language and detected_language is None:
                    detected_language = item.detected_language.language
                if item.translations:
                    translated_parts.append(item.translations[0].text)

        return TranslationResult(
            original_language=detected_language,
            translated_text="\n".join(translated_parts),
            translated_pages=[],
        )

    async def _translate_pages(
        self, client, pages: list[str]
    ) -> tuple[list[str], str | None]:
        """Translate a list of pages preserving 1:1 alignment with the source.

        Pages are sent in batches that respect Azure's per-request size limits.
        Any page exceeding the single-request character budget is translated on
        its own in size-bounded chunks and re-joined so its index is preserved.
        """
        max_chars = 45000
        translated: list[str | None] = [None] * len(pages)
        detected_language: str | None = None

        batch: list[int] = []
        batch_chars = 0

        async def flush(indices: list[int]) -> None:
            nonlocal detected_language
            if not indices:
                return
            body = [pages[i] for i in indices]
            response = await client.translate(body=body, to_language=["en"])
            for local_idx, item in enumerate(response):
                if item.detected_language and detected_language is None:
                    detected_language = item.detected_language.language
                translated[indices[local_idx]] = (
                    item.translations[0].text if item.translations else ""
                )

        for i, page in enumerate(pages):
            if len(page) > max_chars:
                # Oversized single page — flush the pending batch, then translate
                # this page alone in char-bounded chunks and stitch it back.
                await flush(batch)
                batch, batch_chars = [], 0
                parts: list[str] = []
                for chunk in self._chunk(page, max_chars):
                    response = await client.translate(body=[chunk], to_language=["en"])
                    item = response[0]
                    if item.detected_language and detected_language is None:
                        detected_language = item.detected_language.language
                    if item.translations:
                        parts.append(item.translations[0].text)
                translated[i] = "\n".join(parts)
                continue

            if batch_chars + len(page) > max_chars and batch:
                await flush(batch)
                batch, batch_chars = [], 0
            batch.append(i)
            batch_chars += len(page)

        await flush(batch)
        return [t or "" for t in translated], detected_language

    @staticmethod
    def _chunk(text: str, size: int) -> list[str]:
        return [text[i : i + size] for i in range(0, len(text), size)] or [""]
