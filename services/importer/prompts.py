"""Prompts and response schemas for the two AI mapping calls.

Lives in the importer package rather than next to `gemini_extractor` so that
nothing under `services/importer` depends on `services/extraction`:
GeminiExtractor implements `ColumnMappingStrategy` by importing these, which
keeps the dependency one-way and the prompts testable on their own.
"""
import json
from functools import lru_cache
from typing import List, Literal, Optional, Sequence

from pydantic import BaseModel, create_model

from constants.categories import CATEGORIES_BY_TYPE
from schemas.expense import EntryType
from schemas.imports import ImportField


def suggest_columns_prompt(
    headers: Sequence[str],
    samples: Sequence[Sequence[str]],
    missing: Sequence[ImportField],
) -> str:
    """Ask for the column index of each unmapped field — headers plus ≤3 rows only."""
    lines = [
        "You are mapping a spreadsheet's columns onto expense-tracking fields.",
        "Headers: " + json.dumps(list(headers), ensure_ascii=False),
    ]
    if samples:
        lines.append("Sample rows (up to 3, values in header order):")
        for row in samples:
            lines.append("- " + json.dumps(list(row), ensure_ascii=False))
    example = {field: index for index, field in enumerate(missing)}
    example[missing[-1]] = None  # show that "no column fits" is a valid answer
    lines += [
        f"Fields to place: {', '.join(missing)}.",
        "Respond with ONLY one JSON object mapping each field to the 0-based index of the "
        'column holding it, or null when no column fits. Never guess: null beats a wrong '
        "answer. Example: " + json.dumps(example, ensure_ascii=False),
    ]
    return "\n".join(lines)


def classify_categories_prompt(values: Sequence[str], entry_type: EntryType) -> str:
    """Ask for one allowed category per raw value, echoed unchanged."""
    allowed = ", ".join(CATEGORIES_BY_TYPE[entry_type])
    return "\n".join(
        [
            "You are sorting spreadsheet values into expense categories.",
            f"Allowed categories: {allowed}.",
            "Values: " + json.dumps(list(values), ensure_ascii=False),
            'Respond with ONLY one JSON object: {"classifications": [{"value": ..., '
            '"category": ...}, ...]}. Include every value exactly once, echoing it '
            'unchanged and mapped to one allowed category; when nothing fits, use "General".',
        ]
    )


def suggest_schema(headers: Sequence[str], missing: Sequence[ImportField]) -> type[BaseModel]:
    """One nullable index per field, constrained to the file's real column indices."""
    index = Literal[tuple(range(len(headers)))]
    # Defaulted to null so a partial answer still parses; the service treats an
    # absent field exactly like an explicit "no column".
    return create_model(
        "ColumnSuggestion",
        **{field: (index | None, None) for field in missing},
    )


@lru_cache(maxsize=None)
def classify_schema(entry_type: EntryType) -> type[BaseModel]:
    """Every value paired with a Literal of the categories that type allows."""
    category = Literal[tuple(CATEGORIES_BY_TYPE[entry_type])]
    pair = create_model("ClassifiedValue", value=(str, ...), category=(category, ...))
    return create_model("CategoryClassification", classifications=(list[pair], ...))
