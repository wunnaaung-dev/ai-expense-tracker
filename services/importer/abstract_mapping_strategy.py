from abc import ABC, abstractmethod
from typing import Dict, List, Optional

from schemas.expense import EntryType
from schemas.imports import ImportField


class ColumnMappingStrategy(ABC):
    """Which column is which, and what unrecognised category values mean.

    Both calls are best-effort. The import flow never fails because the AI did:
    a field the AI can't place stays unmapped with `mapping_source = "none"`
    and its rows show missing-column errors instead of a 5xx.
    """

    @abstractmethod
    async def suggest_columns(
        self,
        headers: List[str],
        samples: List[List[str]],
        missing: List[ImportField],
    ) -> Dict[ImportField, Optional[int]]:
        """A column index (or None) for each field in `missing`.

        `samples` carries up to 3 rows — never the whole file.
        """
        raise NotImplementedError

    @abstractmethod
    async def classify_categories(
        self,
        values: List[str],
        entry_type: EntryType,
    ) -> Dict[str, str]:
        """Normalized raw value -> a category allowed for `entry_type`."""
        raise NotImplementedError
