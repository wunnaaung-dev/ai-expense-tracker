from abc import ABC, abstractmethod
from typing import List, Tuple

from schemas.expense import ExpenseData, EntryType


class AudioExtractionStrategy(ABC):
    @abstractmethod
    async def extract_from_audio(
        self, audio_bytes: bytes, mime_type: str, entry_type: EntryType
    ) -> Tuple[List[ExpenseData], str]:
        """Every entry the recording describes ([] if no amount was heard), plus the transcript."""
        raise NotImplementedError
