from decimal import Decimal
from uuid import UUID
from typing import Literal, Optional, List

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from datetime import date

from constants.categories import CATEGORIES_BY_TYPE

EntryType = Literal["expense", "income"]
ExpenseSource = Literal["text", "slip", "voice", "manual", "import"]
ExtractMode = Literal["text", "slip", "voice"]
Currency = Literal["THB", "MMK", "USD"]
# How a draft value was decided: read from the input, or the user's setting.
DefaultSource = Literal["detected", "default"]
PaymentChannel = Literal["Cash", "Bank"]

# Notion's limit for one rich_text segment, so a description always fits in one.
MAX_DESCRIPTION_CHARS = 2000
# Drafts saved in one /entries/batch call (an extract yields far fewer).
MAX_BATCH_ENTRIES = 50

# A class-body field named `date` shadows the `date` type inside its own annotation,
# so `date: date = None` in `EntryUpdate` collapses the annotation to NoneType and
# rejects every real value ("Input should be None"). Annotate through this alias instead.
EntryDate = date

class ExpenseData(BaseModel):
    date: date
    amount: float
    description: str
    category: str = "General"
    # Optional until every backend and extraction prompt supplies them.
    id: Optional[str] = None
    type: EntryType = "expense"
    # Free text on rows written before channels were limited to Cash/Bank.
    payment_channel: Optional[str] = None
    source: Optional[ExpenseSource] = None
    # None only between extraction and EntryDefaults; readers always set it.
    currency: Optional[Currency] = None

class BatchResult(BaseModel):
    filename: str
    status: Literal["success", "failed"]
    data: ExpenseData | None = None
    error: str | None = None

class EntryFilter(BaseModel):
    """Listing filters; every field left as None matches everything."""
    entry_type: Optional[EntryType] = None
    currency: Optional[Currency] = None
    category: Optional[str] = None
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    search: Optional[str] = None

class EntryPage(BaseModel):
    """One page of a listing; `page` is 1-based."""
    model_config = ConfigDict(populate_by_name=True)

    content: List[ExpenseData]
    page: int
    page_size: int = Field(alias="pageSize")
    total_elements: int = Field(alias="totalElements")
    total_pages: int = Field(alias="totalPages")
    first: bool
    last: bool


# --- review step ----------------------------------------------------------------

class EntryDraft(BaseModel):
    """What the review screen shows. Never stored server-side; the client sends it back edited."""
    type: EntryType
    amount: float
    currency: Currency
    currency_source: DefaultSource
    date: date
    category: str
    description: str
    payment_channel: PaymentChannel
    payment_channel_source: DefaultSource
    source: ExtractMode
    source_line: str
    slip_hash: Optional[str] = None

class FileExtractResult(BaseModel):
    """One uploaded slip's outcome, in the order the files were sent.

    Only set for mode=slip: a multi-photo request reports each photo here so the
    client knows which one was a duplicate or unreadable while the others drafted.
    """
    filename: str
    # trial_exhausted: no free slip read was left for this photo (and no own key).
    status: Literal["draft", "duplicate", "unreadable", "trial_exhausted"]


class ExtractResponse(BaseModel):
    """One draft per expense the AI found; the review screen shows them all.

    `drafts` is empty exactly when nothing could be extracted (`duplicate` or
    `unreadable`), so the frontend only branches on `status`.
    """
    status: Literal["draft", "duplicate", "unreadable"]
    drafts: List[EntryDraft] = []
    # Set for "unreadable" so the frontend can word the message per input mode.
    mode: Optional[ExtractMode] = None
    # Per-photo breakdown for slip mode (empty for text and voice).
    files: List[FileExtractResult] = []

class EntryCreate(BaseModel):
    """The reviewed entry. Saved as is: Gemini is not run again."""
    type: EntryType
    amount: float = Field(gt=0)
    currency: Currency
    date: date
    category: str
    description: str = Field(default="", max_length=MAX_DESCRIPTION_CHARS)
    payment_channel: PaymentChannel
    source: ExpenseSource
    slip_hash: Optional[str] = None
    # Chosen by the client once per draft and re-sent on every retry of it: a retry of
    # a save that already landed is answered with that record (`replayed`) instead of
    # writing it again. Optional: without it a save is not retry-safe.
    client_id: Optional[UUID] = None

    @field_validator("description")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _check(self) -> "EntryCreate":
        if self.category not in CATEGORIES_BY_TYPE[self.type]:
            raise ValueError(f"Category {self.category!r} is not allowed for {self.type}")
        exponent = Decimal(str(self.amount)).normalize().as_tuple().exponent
        decimals = max(0, -exponent) if isinstance(exponent, int) else 0
        allowed = 0 if self.currency == "MMK" else 2
        if decimals > allowed:
            raise ValueError(f"{self.currency} amounts allow at most {allowed} decimal places")
        return self

class EntrySaveResponse(BaseModel):
    entry: ExpenseData
    # Link to the saved row ("Open in Google Sheets"); None when it can't be built.
    storage_url: Optional[str] = None
    # True when this `client_id` was already saved by an earlier attempt: nothing new was written.
    replayed: bool = False

class EntryBatchCreate(BaseModel):
    """The reviewed drafts from one extract, saved in one call.

    Slips carry their own `slip_hash`; the service claims every hash before
    writing, so a slip already saved elsewhere fails as its own item while the
    rest of the batch still lands. The same hash twice in one payload is a
    client bug — it would fail against itself — so it is refused up front.
    """
    entries: List[EntryCreate] = Field(min_length=1, max_length=MAX_BATCH_ENTRIES)

    @model_validator(mode="after")
    def _unique_slip_hashes(self) -> "EntryBatchCreate":
        hashes = [entry.slip_hash for entry in self.entries if entry.slip_hash]
        if len(hashes) != len(set(hashes)):
            raise ValueError("the same slip_hash appears twice in one batch")
        client_ids = [entry.client_id for entry in self.entries if entry.client_id]
        if len(client_ids) != len(set(client_ids)):
            raise ValueError("the same client_id appears twice in one batch")
        return self

class BatchItemResult(BaseModel):
    """One item's outcome, in the order the entries were sent."""
    status: Literal["success", "failed"]
    entry: ExpenseData
    # Link to the saved row; None when it can't be built or the item failed.
    storage_url: Optional[str] = None
    error: Optional[str] = None
    # True when this item's `client_id` was already saved by an earlier attempt (status "success").
    replayed: bool = False

class BatchSaveResponse(BaseModel):
    results: List[BatchItemResult]


class EntryUpdate(BaseModel):
    """PATCH body: only the fields sent are changed (mirrors UserSettingsUpdate).

    Defaults are None but the types aren't Optional, so an explicit null is a 422.
    `date` annotates through the `EntryDate` alias: a field named `date` shadows the
    `date` type in the class body, which would collapse its annotation to NoneType.

    `id`, `source` and `type` are deliberately absent — the first identifies the record,
    the second records how it was captured, and the third is fixed by which endpoint
    (`/expense/{id}` or `/income/{id}`) the patch goes through, so none is user-editable.
    """
    model_config = ConfigDict(extra="forbid")

    date: EntryDate = None
    amount: float = None
    description: str = Field(default=None, max_length=MAX_DESCRIPTION_CHARS)
    category: str = None
    payment_channel: PaymentChannel = None
    currency: Currency = None

    @field_validator("description")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()
