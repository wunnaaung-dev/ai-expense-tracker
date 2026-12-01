import asyncio
import json
import logging
import random
import re
import threading
import time
from contextlib import asynccontextmanager
from datetime import date
from functools import lru_cache
from typing import Any, Dict, List, Literal, Optional

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from pydantic import BaseModel, create_model

from constants.ai_models import GEMINI_FALLBACK_MODEL, GEMINI_MODEL_FOR_OCR, thinking_level_for
from constants.categories import CATEGORIES_BY_TYPE
from constants.currencies import CURRENCIES
from constants.payment_channels import PAYMENT_CHANNELS

from schemas.expense import ExpenseData, EntryType
from schemas.imports import ImportField
from core.clock import today
from core.config import settings
from services.extraction.abstract_audio_extraction_strategy import AudioExtractionStrategy
from services.extraction.abstract_image_extraction_strategy import ImageExtractionStrategy
from services.extraction.abstract_text_extraction_strategy import TextExtractionStrategy
from services.extraction.ai_budget import AiBudget
from services.extraction.ai_reads import AiReads, ReadLease, ResolvedKey
from services.extraction.errors import ExtractionUnavailableError
from services.extraction.image_resize import shrink_image
from services.importer.abstract_mapping_strategy import ColumnMappingStrategy
from services.importer.prompts import (
    classify_categories_prompt,
    classify_schema,
    suggest_columns_prompt,
    suggest_schema,
)

logger = logging.getLogger(__name__)

CURRENCY_RULES = """
- currency: exactly one of "THB", "MMK", "USD", decided from signals in the input:
  - THB: "baht", "฿", "บาท", Thai banks (KBank, SCB, Bangkok Bank, Krungsri), PromptPay
  - MMK: "Ks", "kyat", "ကျပ်", KBZPay, Wave Pay, AYA Pay, CB Pay
  - USD: "$", "USD", "dollar", "ဒေါ်လာ"
  If there is no clear signal, use null. Never guess and never convert the amount.
"""

CHANNEL_RULES = """
- payment_channel: exactly "Bank" or "Cash". Bank names, bank transfers, cards,
  PromptPay and e-wallets (KBZPay, Wave Pay, AYA Pay, CB Pay, TrueMoney, ...) are
  "Bank". Cash in hand is "Cash". If there is no clear signal, use null.
"""

# Thinking tokens count toward this too, so it has headroom for a long batch of
# entries while still bounding a runaway generation.
GEMINI_MAX_OUTPUT_TOKENS = 4096
# HttpOptions.timeout is milliseconds in google-genai 2.14.0: a stuck call must
# not pin a worker thread (extract_slips runs several of these at once).
GEMINI_HTTP_TIMEOUT_MS = 45_000


def _fields(entry_type: EntryType) -> str:
    """The per-entry extraction rules shared by every prompt."""
    money = "money spent" if entry_type == "expense" else "money received"
    return f"""- date (YYYY-MM-DD; if "today"/"ဒီနေ့" is mentioned or no date is given, use today: {today().isoformat()})
- amount ({money}; number only, no currency symbol, exactly as given)
- description (short description: merchant, payer or what it was for)
- category (choose EXACTLY one from this list: {", ".join(CATEGORIES_BY_TYPE[entry_type])}.
  If nothing matches clearly, respond with "General")
{CURRENCY_RULES}{CHANNEL_RULES}"""


ENTRY_JSON = '{"date": "YYYY-MM-DD", "amount": 0.0, "description": "...", "category": "...", "currency": "THB", "payment_channel": "Cash"}'

# The text and voice shapes: one JSON object holding every entry found.
ENTRIES_JSON = '{"entries": [' + ENTRY_JSON + ', ...]}'


def image_prompt(entry_type: EntryType) -> str:
    return f"""
You are a receipt/slip extraction assistant. The user is logging an {entry_type}.

First, determine if this image contains an actual receipt, invoice, payment slip,
or transaction confirmation (digital or printed).

If the image is NOT a receipt/slip (e.g. a photo of a person, random object,
screenshot unrelated to a transaction, blank/unclear image), or no amount is
readable, respond with:
{{"is_valid_receipt": false}}

If it IS a valid receipt/slip, extract:
{_fields(entry_type)}
Respond with ONLY a JSON object, no markdown fences, no other text:
{{"is_valid_receipt": true, {ENTRY_JSON[1:]}
"""


def text_prompt(entry_type: EntryType) -> str:
    return f"""
You are a money-logging assistant. The user describes one or more {entry_type}s in free text
(possibly in Burmese, English or Thai), usually separated by commas.

Extract every {entry_type} mentioned as a separate item — one item per thing that
was bought or paid for. Never merge two of them into one and never leave any out.

Extract for each item:
{_fields(entry_type)}
Respond with ONLY a JSON object, no markdown fences, no other text:
{ENTRIES_JSON}

If the text contains no amount at all, respond with: {{"entries": []}}
"""


def audio_prompt(entry_type: EntryType) -> str:
    return f"""
You are a money-logging assistant. Listen to this audio carefully.
The speaker may be speaking in Burmese (Myanmar language), English, Thai,
or a mix of languages — transcribe accurately regardless of language,
paying close attention to Burmese numerals and currency terms
(ဘတ်, ကျပ်, ဒေါ်လာ) if spoken. The user is logging {entry_type}s.

First, transcribe what was said. Then decide if it describes a real {entry_type}
with an amount. If it does NOT (silence, noise, unrelated speech, unclear
audio, no amount), respond with:
{{"is_valid": false, "transcript": "..."}}

If it does, extract every {entry_type} mentioned as a separate item — one item
per thing that was bought or paid for. Never merge two of them into one and
never leave any out:
{_fields(entry_type)}
Respond with ONLY a JSON object, no markdown fences, no other text:
{{"is_valid": true, "transcript": "...", "entries": [{ENTRY_JSON}, ...]}}
"""


# --- response schemas -------------------------------------------------------
# The exact JSON the prompts above ask for and _parse_json consumes, modelled as
# Pydantic so response_schema can constrain the API to it. Category is built
# from the same list _fields() prints, so prompt and schema cannot drift apart.


def _category_type(entry_type: EntryType) -> Any:
    """The prompt's category list as a Literal."""
    return Literal[tuple(CATEGORIES_BY_TYPE[entry_type])]


def _entry_fields(entry_type: EntryType, *, required: bool) -> dict[str, tuple[Any, Any]]:
    """The ENTRY_JSON fields as create_model annotations.

    `required` is False for the image answer, where {"is_valid_receipt": false}
    carries no entry at all, so every field has to be omittable or null there.
    """
    default = ... if required else None
    return {
        "date": (str, default),
        "amount": (float, default),
        "description": (str, default),
        "category": (_category_type(entry_type), default),
        # Both prompts allow "no clear signal" -> null for these two.
        "currency": (Literal[CURRENCIES] | None, default),
        "payment_channel": (Literal[PAYMENT_CHANNELS] | None, default),
    }


@lru_cache(maxsize=None)
def image_schema(entry_type: EntryType) -> type[BaseModel]:
    """The image prompt's answer: a bare {"is_valid_receipt": false} must stay valid."""
    return create_model(
        "ImageExtraction",
        is_valid_receipt=(bool, ...),
        **_entry_fields(entry_type, required=False),
    )


@lru_cache(maxsize=None)
def text_schema(entry_type: EntryType) -> type[BaseModel]:
    """The text prompt's answer: one object holding every entry found."""
    entry = create_model("ExtractedEntry", **_entry_fields(entry_type, required=True))
    return create_model("TextExtraction", entries=(list[entry], ...))


@lru_cache(maxsize=None)
def audio_schema(entry_type: EntryType) -> type[BaseModel]:
    """The audio prompt's answer: the transcript, plus the entries when it is a real one."""
    entry = create_model("ExtractedEntry", **_entry_fields(entry_type, required=True))
    return create_model(
        "AudioExtraction",
        is_valid=(bool, ...),
        transcript=(str | None, None),
        entries=(list[entry] | None, None),
    )


def _currency(raw) -> str | None:
    """Gemini's currency if it's one we support; None lets the user's last currency apply."""
    if not isinstance(raw, str):
        return None
    code = raw.strip().upper()
    return code if code in CURRENCIES else None


def _call_kind(contents) -> tuple[str, Optional[int], Optional[str]]:
    """(kind, input_bytes, mime) of what's being sent, for the timing log only.

    Derived from the parts themselves — the payload is never logged.
    """
    for part in contents:
        if isinstance(part, dict) and "inline_data" in part:
            inline = part["inline_data"]
            mime = str(inline.get("mime_type") or "")
            data = inline.get("data")
            kind = "image" if mime.startswith("image/") else "audio"
            return kind, (len(data) if data is not None else 0), mime
    return "text", None, None


def _log_attempt(
    kind: str,
    model: str,
    thinking_level: str,
    input_bytes: Optional[int],
    mime: Optional[str],
    started: float,
    ok: str,
    finish_reason: Optional[genai_types.FinishReason] = None,
    usage: Optional[dict[str, int]] = None,
    code=None,
) -> None:
    """One INFO line per generate_content attempt: config, sizes and status, never content."""
    parts = [f"gemini kind={kind}", f"model={model}", f"thinking_level={thinking_level}"]
    if input_bytes is not None:
        parts += [f"input_bytes={input_bytes}", f"mime={mime}"]
    parts += [f"elapsed_ms={int((time.perf_counter() - started) * 1000)}", f"ok={ok}"]
    if finish_reason is not None:
        parts.append(f"finish={finish_reason.value}")
    if usage:
        parts += [f"tokens_{name}={count}" for name, count in usage.items()]
    if code is not None:
        parts.append(f"code={code}")
    logger.info(" ".join(parts))


_client_lock = threading.Lock()
_client: Optional[genai.Client] = None


def _shared_client() -> genai.Client:
    """One client (and one connection pool) for every extractor.

    FastAPI builds a GeminiExtractor per request, so without this each request
    would open its own httpx client just to make one or two calls.
    """
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = genai.Client(
                    api_key=settings.gemini_api_key,
                    http_options=genai_types.HttpOptions(timeout=GEMINI_HTTP_TIMEOUT_MS),
                )
    return _client


def _config_for(thinking_level: str, schema: type[BaseModel]) -> genai_types.GenerateContentConfig:
    return genai_types.GenerateContentConfig(
        # JSON mode: the API guarantees parseable JSON, unlike a prompt-only request;
        # response_schema then holds it to the shape the parser below expects.
        response_mime_type="application/json",
        response_schema=schema,
        thinking_config=genai_types.ThinkingConfig(thinking_level=thinking_level),
        max_output_tokens=GEMINI_MAX_OUTPUT_TOKENS,
        # temperature and media_resolution are left unset on purpose: Gemini 3
        # defaults to temperature 1.0 (lower values can make JSON output loop),
        # and the default media resolution already resolves receipt-sized text.
    )


def _retryable(exc: Exception) -> bool:
    """Timeout, rate limit and server errors are the ones worth one more try."""
    if isinstance(exc, httpx.TimeoutException):
        return True
    return isinstance(exc, genai_errors.APIError) and (
        exc.code in (408, 429) or isinstance(exc, genai_errors.ServerError)
    )


def _error_message(exc: Exception) -> str:
    return getattr(exc, "message", None) or str(exc)


def _error_details(exc: Exception) -> list:
    """The google.rpc details list of an APIError body (ErrorInfo, RetryInfo, ...)."""
    body = getattr(exc, "details", None)
    error = body.get("error", body) if isinstance(body, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    return [item for item in details if isinstance(item, dict)] if isinstance(details, list) else []


def _error_reason(exc: Exception) -> Optional[str]:
    """ErrorInfo.reason (e.g. API_KEY_INVALID) when Google gave one, else the status."""
    for item in _error_details(exc):
        if isinstance(item.get("reason"), str):
            return item["reason"]
    status = getattr(exc, "status", None)
    return status if isinstance(status, str) else None


def _error_retry_after(exc: Exception) -> Optional[int]:
    """Seconds from RetryInfo.retryDelay ("17s"), when Google said how long to wait."""
    for item in _error_details(exc):
        match = re.fullmatch(r"(\d+(?:\.\d+)?)s", str(item.get("retryDelay", "")))
        if match:
            return max(1, round(float(match.group(1))))
    return None


def _wait_before_fallback() -> None:
    """~1s with jitter before the fallback model.

    429/5xx clear up on their own in about that long, and a fixed delay would
    make every caller that hit the same overload retry in lockstep.
    """
    time.sleep(1.0 + random.uniform(0.0, 0.25))


def _finish_reason(response) -> Optional[genai_types.FinishReason]:
    """The first candidate's finish reason, when the response really carries one."""
    candidates = getattr(response, "candidates", None)
    if not candidates:
        return None
    finish = getattr(candidates[0], "finish_reason", None)
    return finish if isinstance(finish, genai_types.FinishReason) else None


def _usage_counts(response) -> Optional[dict[str, int]]:
    """prompt/thoughts/candidate token counts from usage_metadata.

    Ints only, so a stub response in a test never logs a made-up value.
    """
    usage = getattr(response, "usage_metadata", None)
    if usage is None:
        return None
    counts = {}
    for name, attribute in (
        ("prompt", "prompt_token_count"),
        ("thoughts", "thoughts_token_count"),
        ("candidates", "candidates_token_count"),
        ("total", "total_token_count"),
    ):
        value = getattr(usage, attribute, None)
        if isinstance(value, int) and not isinstance(value, bool):
            counts[name] = value
    return counts or None


class GeminiExtractor(
    ImageExtractionStrategy, TextExtractionStrategy, AudioExtractionStrategy, ColumnMappingStrategy
):
    # Counts every Gemini call against the user's daily cap; None = uncapped.
    budget: Optional[AiBudget] = None
    # Picks the key per read (the user's own, or a trial read); None = the app key, uncounted.
    reads: Optional[AiReads] = None

    def __init__(self, budget: Optional[AiBudget] = None, reads: Optional[AiReads] = None):
        self.client = _shared_client()
        self.budget = budget
        self.reads = reads

    def _generate(self, contents, schema, client=None):
        """`client` is a one-off client on the user's own key; None = the shared app-key client."""
        client = client or self.client
        kind, input_bytes, mime = _call_kind(contents)
        models = (GEMINI_MODEL_FOR_OCR, GEMINI_FALLBACK_MODEL)
        for i, model in enumerate(models):
            level = thinking_level_for(model, settings.gemini_thinking_level)
            started = time.perf_counter()
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=_config_for(level, schema),
                )
            except (genai_errors.APIError, httpx.TimeoutException) as exc:
                code = exc.code if isinstance(exc, genai_errors.APIError) else None
                _log_attempt(kind, model, level, input_bytes, mime, started, "error", code=code)
                # 429, 5xx (e.g. 503 "high demand") and a stuck connection clear up on
                # their own: wait briefly, then try the fallback model once; if that is
                # busy too, the client can retry later.
                retryable = _retryable(exc)
                if retryable and i < len(models) - 1:
                    _wait_before_fallback()
                    continue
                raise ExtractionUnavailableError(
                    _error_message(exc),
                    retryable=retryable,
                    status_code=code,
                    reason=_error_reason(exc),
                    retry_after=_error_retry_after(exc),
                ) from exc
            except Exception:
                # One line per attempt for anything else (transport, safety); no retry change.
                _log_attempt(kind, model, level, input_bytes, mime, started, "error")
                raise
            finish = _finish_reason(response)
            usage = _usage_counts(response)
            if finish == genai_types.FinishReason.MAX_TOKENS:
                # Thinking tokens count toward max_output_tokens too, so a truncation
                # is the one response no parser can salvage.
                _log_attempt(
                    kind, model, level, input_bytes, mime, started, "truncated",
                    finish_reason=finish, usage=usage,
                )
                raise ExtractionUnavailableError(
                    f"{model} hit max_output_tokens={GEMINI_MAX_OUTPUT_TOKENS} before finishing",
                    retryable=True,
                )
            if response.text is not None:
                try:
                    # A garbled answer is worth one more try on the other model; the
                    # callers keep _parse_json as the safety net either way.
                    self._parse_json(response.text)
                except ExtractionUnavailableError:
                    _log_attempt(
                        kind, model, level, input_bytes, mime, started, "malformed",
                        finish_reason=finish, usage=usage,
                    )
                    if i < len(models) - 1:
                        _wait_before_fallback()
                        continue
                    raise
            _log_attempt(
                kind, model, level, input_bytes, mime, started, "ok",
                finish_reason=finish, usage=usage,
            )
            return response

    async def _generate_async(self, contents, schema, key: Optional[ResolvedKey] = None):
        """_generate off the event loop: the client call blocks, and extract_slips
        runs several of them at once (asyncio.to_thread hands each to a worker)."""
        if self.budget is not None:
            await self.budget.consume()
        if key is None or key.source != "user":
            return await asyncio.to_thread(self._generate, contents, schema)
        # The user's key gets its own client for this one call; the key is never cached.
        client = genai.Client(
            api_key=key.api_key,
            http_options=genai_types.HttpOptions(timeout=GEMINI_HTTP_TIMEOUT_MS),
        )
        try:
            return await asyncio.to_thread(self._generate, contents, schema, client)
        finally:
            client.close()

    @asynccontextmanager
    async def _read(self, kind: str):
        """One counted read (AiReads.read), or None when this extractor has no AiReads."""
        if self.reads is None:
            yield None
            return
        async with self.reads.read(kind) as lease:
            yield lease

    async def _generate_read(self, lease: Optional[ReadLease], contents, schema):
        return await self._generate_async(contents, schema, lease.key if lease else None)

    async def _generate_for_import(self, contents, schema):
        """Import preview: the user's key if they saved one, else the app key; never a trial read."""
        if self.reads is None:
            return await self._generate_async(contents, schema)
        key = await self.reads.resolve_for_import()
        try:
            return await self._generate_async(contents, schema, key)
        except ExtractionUnavailableError as exc:
            await self.reads.user_key_failed(key, exc)
            raise

    @staticmethod
    def _parse_json(text: str):
        text = text.strip().removeprefix("```json").removesuffix("```").strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise ExtractionUnavailableError(f"AI returned malformed JSON: {e}", retryable=True) from e

    async def extract(self, image_bytes: bytes, mime_type: str, entry_type: EntryType) -> Optional[ExpenseData]:
        image_bytes, mime_type = await asyncio.to_thread(shrink_image, image_bytes, mime_type)
        async with self._read("slip") as lease:
            entry = await self._extract_image(lease, image_bytes, mime_type, entry_type)
            _settle(lease, entry is not None)
            return entry

    async def _extract_image(self, lease, image_bytes, mime_type, entry_type) -> Optional[ExpenseData]:
        response = await self._generate_read(
            lease,
            [
                {"inline_data": {"mime_type": mime_type, "data": image_bytes}},
                image_prompt(entry_type),
            ],
            image_schema(entry_type),
        )
        if response.text is None:  # blocked by Gemini's safety filters
            return None
        raw = self._parse_json(response.text)
        if not isinstance(raw, dict) or not raw.get("is_valid_receipt", False):
            return None
        return _entry(raw)

    async def extract_from_text(self, text: str, entry_type: EntryType) -> List[ExpenseData]:
        async with self._read("text") as lease:
            response = await self._generate_read(
                lease, [text, text_prompt(entry_type)], text_schema(entry_type)
            )
            entries = [] if response.text is None else _entries(self._parse_json(response.text))
            _settle(lease, bool(entries))
            return entries

    async def extract_from_audio(
        self, audio_bytes: bytes, mime_type: str, entry_type: EntryType
    ) -> tuple[List[ExpenseData], str]:
        async with self._read("voice") as lease:
            entries, transcript = await self._extract_audio(lease, audio_bytes, mime_type, entry_type)
            _settle(lease, bool(entries))
            return entries, transcript

    async def _extract_audio(self, lease, audio_bytes, mime_type, entry_type) -> tuple[List[ExpenseData], str]:
        response = await self._generate_read(
            lease,
            [audio_prompt(entry_type), {"inline_data": {"mime_type": mime_type, "data": audio_bytes}}],
            audio_schema(entry_type),
        )
        raw = self._parse_json(response.text or '{"is_valid": false}')
        if not isinstance(raw, dict):
            return [], ""
        transcript = str(raw.get("transcript") or "").strip()
        if not raw.get("is_valid", False):
            return [], transcript
        # "entries" is the documented shape; a stray single "entry" still counts.
        if isinstance(raw.get("entries"), list):
            return _entries(raw["entries"]), transcript
        if isinstance(raw.get("entry"), dict):
            return _entries(raw["entry"]), transcript
        return [], transcript

    # --- ColumnMappingStrategy (import flow) ----------------------------------------

    async def suggest_columns(
        self, headers: List[str], samples: List[List[str]], missing: List[ImportField]
    ) -> Dict[ImportField, Optional[int]]:
        """Which column holds each field the synonyms couldn't place.

        Best-effort by contract: an unusable answer becomes nulls here (and a
        raised error is caught by the service), so the rows — not the request —
        report the missing column.
        """
        if not missing or not headers:
            return {}
        response = await self._generate_for_import(
            [suggest_columns_prompt(headers, samples, missing)],
            suggest_schema(headers, missing),
        )
        if response.text is None:
            return {field: None for field in missing}
        raw = self._parse_json(response.text)
        if not isinstance(raw, dict):
            return {field: None for field in missing}
        placements: Dict[ImportField, Optional[int]] = {}
        for field in missing:
            index = raw.get(field)
            if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(headers):
                placements[field] = index
            else:
                placements[field] = None
        return placements

    async def classify_categories(self, values: List[str], entry_type: EntryType) -> Dict[str, str]:
        """Raw value -> category; the response schema restricts it to the allowed list."""
        if not values:
            return {}
        response = await self._generate_for_import(
            [classify_categories_prompt(values, entry_type)],
            classify_schema(entry_type),
        )
        if response.text is None:
            return {}
        raw = self._parse_json(response.text)
        pairs = raw.get("classifications") if isinstance(raw, dict) else None
        if not isinstance(pairs, list):
            return {}
        return {
            pair["value"]: pair["category"]
            for pair in pairs
            if isinstance(pair, dict)
            and isinstance(pair.get("value"), str)
            and isinstance(pair.get("category"), str)
        }


def _settle(lease: Optional[ReadLease], usable: bool) -> None:
    """Only a usable answer (an amount found) uses up a trial read."""
    if lease is not None:
        lease.usable = usable


def _entry(raw: dict) -> Optional[ExpenseData]:
    """Gemini's JSON as an ExpenseData, or None when there's no usable amount.

    Values the review form must constrain (category, channel) are passed through
    as given; EntryService replaces anything outside the allowed lists.
    """
    amount = raw.get("amount")
    if isinstance(amount, str):
        try:
            amount = float(amount.replace(",", ""))
        except ValueError:
            return None
    if not isinstance(amount, (int, float)) or isinstance(amount, bool) or amount <= 0:
        return None
    try:
        entry_date = date.fromisoformat(str(raw.get("date")))
    except ValueError:
        entry_date = today()
    return ExpenseData(
        date=entry_date,
        amount=amount,
        description=str(raw.get("description") or ""),
        category=str(raw.get("category") or "General"),
        payment_channel=raw.get("payment_channel") if isinstance(raw.get("payment_channel"), str) else None,
        currency=_currency(raw.get("currency")),
    )


def _entries(raw) -> List[ExpenseData]:
    """Gemini's JSON as every usable entry in it; broken items are dropped one by one.

    Accepts the documented `{"entries": [...]}` shape, a bare list, and — when the
    model ignores the array format — a single object, which is what this parser
    used to accept exclusively, so one good item still beats "unreadable".
    """
    if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
        items = raw["entries"]
    elif isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict) and "amount" in raw:
        items = [raw]
    else:
        return []
    entries = []
    for item in items:
        entry = _entry(item) if isinstance(item, dict) else None
        if entry is None:
            # One malformed item must not cost the user the rest of the batch.
            logger.warning("Dropping unparseable extracted item: %r", item)
        else:
            entries.append(entry)
    return entries
