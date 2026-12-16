"""Zero-cost ColumnMappingStrategy for demo spreadsheet imports.

`ImportService` still maps standard CSV/XLSX headers via synonyms and defaults
unknown categories to General, without spending Gemini calls in demo mode.
"""
from typing import Dict, List, Optional

from schemas.expense import EntryType
from schemas.imports import ImportField
from services.importer.abstract_mapping_strategy import ColumnMappingStrategy


class NoOpColumnMappingStrategy(ColumnMappingStrategy):
    async def suggest_columns(
        self, headers: List[str], samples: List[List[str]], missing: List[ImportField]
    ) -> Dict[ImportField, Optional[int]]:
        return {}

    async def classify_categories(self, values: List[str], entry_type: EntryType) -> Dict[str, str]:
        return {}
