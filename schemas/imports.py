"""Spreadsheet import models: mapping, preview rows and the chunked commit.

The preview is stateless — the client re-uploads the file with an edited
mapping instead of the server keeping a session — and a commit carries at most
`MAX_COMMIT_ROWS` reviewed rows so the frontend drives its own progress bar.
"""
from datetime import date
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from schemas.expense import Currency, EntryCreate, EntryType, PaymentChannel, ExpenseData

ImportField = Literal["date", "amount", "description", "category", "type", "currency", "payment_channel"]
TypeMode = Literal["column", "sign", "fixed"]
DateOrder = Literal["DMY", "MDY", "YMD"]
MappingSource = Literal["synonym", "ai", "user", "none"]
RowStatus = Literal["valid", "warning", "error", "duplicate"]
# The value-resolution fields a client can override cell by cell.
ValueField = Literal["category", "payment_channel", "currency", "type"]

# One commit request carries at most this many reviewed rows; the client chunks.
# Lives here because it is the model's max_length (a request-level concern the
# router never sees: FastAPI rejects the body before the handler runs).
MAX_COMMIT_ROWS = 100


class ImportMapping(BaseModel):
    """How the file's columns and values map to our fields. The client may send a partial one."""

    sheet: Optional[str] = None  # xlsx only; default = first sheet
    header_row: Optional[int] = None  # 1-based; default = auto-detect
    columns: Dict[ImportField, Optional[int]] = {}  # field -> 0-based column index
    type_mode: TypeMode = "fixed"
    fixed_type: EntryType = "expense"
    date_order: Optional[DateOrder] = None  # default = auto-detect
    # raw cell value (normalized) -> our value; the client's overrides win.
    value_maps: Dict[ValueField, Dict[str, str]] = {}


class ImportHeader(BaseModel):
    index: int
    name: str
    samples: List[str] = []  # up to 3 sample values


class ImportIssue(BaseModel):
    field: Optional[ImportField] = None
    code: str
    message: str


class ImportDraft(BaseModel):
    """One validated row, in the shape the commit endpoint takes. Source is always "import"."""

    type: EntryType
    amount: float
    currency: Currency
    date: date
    category: str
    description: str = ""
    payment_channel: PaymentChannel
    source: Literal["import"] = "import"


class ImportRow(BaseModel):
    row_number: int  # row number as the user sees it in the spreadsheet (1-based)
    status: RowStatus
    occurrence: int  # 0-based count of earlier identical rows in this file (section 6)
    draft: Optional[ImportDraft] = None  # None when the row can't be built
    issues: List[ImportIssue] = []
    raw: Dict[str, str] = {}  # header name -> original cell text


class ImportSummary(BaseModel):
    total: int = 0
    valid: int = 0
    warning: int = 0
    error: int = 0
    duplicate: int = 0


class ImportPreviewResponse(BaseModel):
    file_name: str
    sheets: List[str] = []  # [] for csv
    sheet: Optional[str] = None
    header_row: int  # 1-based
    headers: List[ImportHeader]
    mapping: ImportMapping  # the effective mapping (auto + user overrides)
    mapping_source: Dict[ImportField, MappingSource]
    value_maps: Dict[str, Dict[str, str]]  # the effective value maps the server applied
    summary: ImportSummary
    rows: List[ImportRow]


class ImportEntryCreate(EntryCreate):
    """A preview row sent back for commit; `occurrence` feeds the server-recomputed hash."""

    source: Literal["import"] = "import"
    occurrence: int = Field(ge=0)
    # Never trust a client-sent hash: commit recomputes it from the fields.
    slip_hash: Literal[None] = None


class ImportCommitRequest(BaseModel):
    entries: List[ImportEntryCreate] = Field(min_length=1, max_length=MAX_COMMIT_ROWS)


class ImportItemResult(BaseModel):
    occurrence: int
    status: Literal["success", "failed", "duplicate"]
    entry: Optional[ExpenseData] = None
    storage_url: Optional[str] = None
    error: Optional[str] = None


class ImportCommitSummary(BaseModel):
    success: int = 0
    failed: int = 0
    duplicate: int = 0


class ImportCommitResponse(BaseModel):
    results: List[ImportItemResult]
    summary: ImportCommitSummary
