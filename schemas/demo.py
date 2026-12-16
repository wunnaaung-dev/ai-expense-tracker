from typing import List

from pydantic import BaseModel

from schemas.expense import Currency, EntryType, ExtractMode


class DemoSampleOut(BaseModel):
    """One instant, zero-quota sample input visitors can try in demo mode."""

    id: str
    mode: ExtractMode
    type: EntryType
    title: str
    subtitle: str
    preview_text: str
    currency: Currency


class DemoSamplesResponse(BaseModel):
    samples: List[DemoSampleOut]
