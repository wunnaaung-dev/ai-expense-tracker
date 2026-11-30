from abc import ABC, abstractmethod
from typing import List

from schemas.expense import ExpenseData, EntryType


class TextExtractionStrategy(ABC):
    @abstractmethod
    async def extract_from_text(self, text: str, entry_type: EntryType) -> List[ExpenseData]:
        """Every entry the text describes, or [] if no amount was found."""
        raise NotImplementedError
