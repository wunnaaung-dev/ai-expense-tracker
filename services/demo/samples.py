"""Instant, zero-quota canned extraction samples for demo mode.

Each sample produces the exact `ExtractResponse` shape returned by
`POST /api/v1/entries/extract`, anchored to `core.clock.today()` and filled
through the demo user's `EntryDefaults`.
"""
import hashlib
from dataclasses import dataclass
from typing import List, Optional, Tuple

from constants.categories import CATEGORIES_BY_TYPE, DEFAULT_CATEGORY
from core import clock
from schemas.demo import DemoSampleOut
from schemas.expense import (
    Currency,
    EntryDraft,
    EntryType,
    ExpenseData,
    ExtractMode,
    ExtractResponse,
    FileExtractResult,
    PaymentChannel,
)
from services.demo.errors import DemoSampleNotFoundError
from services.entries.entry_defaults import EntryDefaults
from services.entries.entry_service import _voice_line


@dataclass(frozen=True)
class _SampleItem:
    amount: float
    description: str
    category: str
    currency: Optional[Currency]
    payment_channel: Optional[PaymentChannel]


@dataclass(frozen=True)
class _DemoSample:
    id: str
    mode: ExtractMode
    type: EntryType
    title: str
    subtitle: str
    preview_text: str
    currency: Currency
    items: Tuple[_SampleItem, ...]
    filename: Optional[str] = None
    duration_seconds: Optional[int] = None


_SAMPLES: Tuple[_DemoSample, ...] = (
    _DemoSample(
        id="text_thb_lunch",
        mode="text",
        type="expense",
        title="Thai lunch & iced coffee",
        subtitle="Multi-entry text in English + THB",
        preview_text="Lunch pad kra pao 85 baht, iced latte 65 baht by PromptPay",
        currency="THB",
        items=(
            _SampleItem(85.0, "Pad kra pao lunch", "Food", "THB", "Bank"),
            _SampleItem(65.0, "Iced latte", "Food", "THB", "Bank"),
        ),
    ),
    _DemoSample(
        id="text_mmk_daily",
        mode="text",
        type="expense",
        title="Burmese breakfast & Grab",
        subtitle="Multi-entry Burmese text in MMK",
        preview_text="မနက်စာ မုန့်ဟင်းခါး 2500 ကျပ်၊ Grab 8000 Ks KBZPay နဲ့",
        currency="MMK",
        items=(
            _SampleItem(2500.0, "မုန့်ဟင်းခါး (Mohinga breakfast)", "Food", "MMK", None),
            _SampleItem(8000.0, "Grab ride", "Transportation", "MMK", "Bank"),
        ),
    ),
    _DemoSample(
        id="text_income_freelance",
        mode="text",
        type="income",
        title="Freelance invoice paid",
        subtitle="USD income via bank transfer",
        preview_text="Client paid $250 for UI design via bank transfer",
        currency="USD",
        items=(
            _SampleItem(250.0, "UI design freelance payment", "Freelance", "USD", "Bank"),
        ),
    ),
    _DemoSample(
        id="slip_kbank_coffee",
        mode="slip",
        type="expense",
        title="KBank PromptPay cafe slip",
        subtitle="Simulated Thai bank transfer receipt",
        preview_text="KBank PromptPay transfer · Specialty Coffee Co. · 145.00 THB",
        currency="THB",
        filename="kbank-coffee-slip.jpg",
        items=(
            _SampleItem(145.0, "Specialty Coffee Co.", "Food", "THB", "Bank"),
        ),
    ),
    _DemoSample(
        id="slip_kbzpay_market",
        mode="slip",
        type="expense",
        title="KBZPay supermarket slip",
        subtitle="Simulated Myanmar e-wallet transfer",
        preview_text="KBZPay transfer · City Mart Express · 18,500 Ks",
        currency="MMK",
        filename="kbzpay-market-slip.jpg",
        items=(
            _SampleItem(18500.0, "City Mart Express groceries", "Shopping", "MMK", "Bank"),
        ),
    ),
    _DemoSample(
        id="voice_evening",
        mode="voice",
        type="expense",
        title="Evening commute & dinner",
        subtitle="Simulated 8-second voice note",
        preview_text="Today BTS 47 baht and dinner with friends 320 baht cash",
        currency="THB",
        duration_seconds=8,
        items=(
            _SampleItem(47.0, "BTS commute", "Transportation", "THB", "Cash"),
            _SampleItem(320.0, "Dinner with friends", "Food", "THB", "Cash"),
        ),
    ),
)

_BY_ID = {sample.id: sample for sample in _SAMPLES}


def _normalize_text(text: str) -> str:
    return " ".join(text.strip().casefold().split())


def _sample_slip_hash(sample_id: str) -> str:
    return hashlib.sha256(f"demo-sample:{sample_id}".encode("utf-8")).hexdigest()


def list_samples() -> List[DemoSampleOut]:
    return [
        DemoSampleOut(
            id=sample.id,
            mode=sample.mode,
            type=sample.type,
            title=sample.title,
            subtitle=sample.subtitle,
            preview_text=sample.preview_text,
            currency=sample.currency,
        )
        for sample in _SAMPLES
    ]


def match_sample_text(text: str, entry_type: EntryType) -> Optional[List[ExpenseData]]:
    """Return canned ExpenseData if `text` matches a text sample for `entry_type`."""
    needle = _normalize_text(text)
    if not needle:
        return None
    today = clock.today()
    for sample in _SAMPLES:
        if sample.mode == "text" and sample.type == entry_type and _normalize_text(sample.preview_text) == needle:
            return [
                ExpenseData(
                    date=today,
                    amount=item.amount,
                    description=item.description,
                    category=item.category,
                    type=entry_type,
                    payment_channel=item.payment_channel,
                    currency=item.currency,
                )
                for item in sample.items
            ]
    return None


async def extract_sample(
    sample_id: str,
    defaults: EntryDefaults,
    dedup=None,
) -> ExtractResponse:
    """Build an ExtractResponse for a canned sample at zero AI quota."""
    sample = _BY_ID.get(sample_id)
    if sample is None:
        raise DemoSampleNotFoundError(sample_id)

    today = clock.today()
    categories = CATEGORIES_BY_TYPE[sample.type]

    if sample.mode == "slip":
        filename = sample.filename or f"{sample.id}.jpg"
        slip_hash = _sample_slip_hash(sample.id)
        if dedup is not None and await dedup.exists(slip_hash):
            return ExtractResponse(
                status="duplicate",
                drafts=[],
                files=[FileExtractResult(filename=filename, status="duplicate")],
            )
        source_line = filename
        files = [FileExtractResult(filename=filename, status="draft")]
    elif sample.mode == "voice":
        slip_hash = None
        source_line = _voice_line(sample.preview_text, sample.duration_seconds)
        files = []
    else:
        slip_hash = None
        source_line = f"“{sample.preview_text}”"
        files = []

    drafts: List[EntryDraft] = []
    for item in sample.items:
        currency, currency_source = defaults.currency(item.currency)
        channel, channel_source = defaults.payment_channel(item.payment_channel)
        drafts.append(
            EntryDraft(
                type=sample.type,
                amount=item.amount,
                currency=currency,
                currency_source=currency_source,
                date=today,
                category=item.category if item.category in categories else DEFAULT_CATEGORY,
                description=item.description,
                payment_channel=channel,
                payment_channel_source=channel_source,
                source=sample.mode,
                source_line=source_line,
                slip_hash=slip_hash,
            )
        )

    return ExtractResponse(status="draft", drafts=drafts, files=files)
