"""Hybrid demo extractor: exact sample texts run free, custom inputs use capped live Gemini."""
from typing import List, Optional

from schemas.expense import EntryType, ExpenseData
from services.demo.samples import match_sample_text
from services.extraction.abstract_audio_extraction_strategy import AudioExtractionStrategy
from services.extraction.abstract_image_extraction_strategy import ImageExtractionStrategy
from services.extraction.abstract_text_extraction_strategy import TextExtractionStrategy
from services.extraction.gemini_extractor import GeminiExtractor


class DemoExtractor(ImageExtractionStrategy, TextExtractionStrategy, AudioExtractionStrategy):
    """Wraps a DemoAiReads-backed GeminiExtractor with zero-cost sample text matching."""

    def __init__(self, inner: GeminiExtractor):
        self._inner = inner

    async def extract(
        self, image_bytes: bytes, mime_type: str, entry_type: EntryType
    ) -> Optional[ExpenseData]:
        return await self._inner.extract(image_bytes, mime_type, entry_type)

    async def extract_from_text(self, text: str, entry_type: EntryType) -> List[ExpenseData]:
        canned = match_sample_text(text, entry_type)
        if canned is not None:
            return canned
        return await self._inner.extract_from_text(text, entry_type)

    async def extract_from_audio(
        self, audio_bytes: bytes, mime_type: str, entry_type: EntryType
    ) -> tuple[List[ExpenseData], str]:
        return await self._inner.extract_from_audio(audio_bytes, mime_type, entry_type)
