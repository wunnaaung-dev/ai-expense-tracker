"""The Gemini request config: thinking level, response schema, limits and retry.

Every test mocks the genai client; nothing here reaches the API.
"""

from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from pydantic import BaseModel

from constants.ai_models import (
    GEMINI_FALLBACK_MODEL,
    GEMINI_MODEL_FOR_OCR,
    GEMINI_THINKING_LEVELS,
    thinking_level_for,
)
from core.config import settings
from schemas.expense import ExpenseData
from services.extraction import gemini_extractor
from services.extraction.errors import ExtractionUnavailableError
from services.extraction.gemini_extractor import (
    GEMINI_MAX_OUTPUT_TOKENS,
    GeminiExtractor,
    audio_schema,
    image_schema,
    text_schema,
)

IMAGE_SAMPLE = (
    '{"is_valid_receipt": true, "date": "2026-10-22", "amount": 18.5, '
    '"description": "lunch", "category": "Food", "currency": "THB", '
    '"payment_channel": "Cash"}'
)
TEXT_SAMPLE = (
    '{"entries": [{"date": "2026-10-22", "amount": 18, "description": "garlic", '
    '"category": "Food", "currency": "THB", "payment_channel": "Cash"}]}'
)
AUDIO_SAMPLE = (
    '{"is_valid": true, "transcript": "lunch 120", '
    '"entries": [{"date": "2026-10-22", "amount": 18, "description": "lunch", '
    '"category": "Food", "currency": "THB", "payment_channel": "Cash"}]}'
)


def _extractor(*outcomes):
    """A GeminiExtractor whose client only ever returns/raises `outcomes`."""
    extractor = GeminiExtractor.__new__(GeminiExtractor)
    extractor.client = MagicMock()
    extractor.client.models.generate_content.side_effect = list(outcomes)
    return extractor


def _response(text, finish_reason=None, usage_metadata=None):
    response = MagicMock(text=text)
    response.candidates = [SimpleNamespace(finish_reason=finish_reason)]
    response.usage_metadata = usage_metadata
    return response


def _server_error():
    return genai_errors.ServerError(
        503, {"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}}
    )


def _calls(extractor):
    return extractor.client.models.generate_content.call_args_list


async def test_config_carries_thinking_schema_and_limit(monkeypatch):
    monkeypatch.setattr(settings, "gemini_thinking_level", "low")
    extractor = _extractor(_response('{"entries": []}'))

    await extractor.extract_from_text("lunch 120", "expense")

    config = _calls(extractor)[0].kwargs["config"]
    assert isinstance(config, genai_types.GenerateContentConfig)
    assert config.response_mime_type == "application/json"
    assert isinstance(config.thinking_config, genai_types.ThinkingConfig)
    assert config.thinking_config.thinking_level == genai_types.ThinkingLevel.LOW
    assert config.max_output_tokens == GEMINI_MAX_OUTPUT_TOKENS == 4096
    assert isinstance(config.response_schema, type) and issubclass(config.response_schema, BaseModel)
    # Left unset on purpose: Gemini 3 defaults to temperature 1.0 and the
    # default media resolution already resolves receipt-sized text.
    assert config.temperature is None
    assert config.media_resolution is None


@pytest.mark.parametrize("level", ["minimal", "low", "medium", "high"])
async def test_fallback_model_gets_a_supported_thinking_level(monkeypatch, level):
    monkeypatch.setattr(settings, "gemini_thinking_level", level)
    extractor = _extractor(_server_error(), _response('{"entries": []}'))

    await extractor.extract_from_text("lunch 120", "expense")

    calls = _calls(extractor)
    assert [call.kwargs["model"] for call in calls] == [GEMINI_MODEL_FOR_OCR, GEMINI_FALLBACK_MODEL]
    for call, model in zip(calls, (GEMINI_MODEL_FOR_OCR, GEMINI_FALLBACK_MODEL)):
        sent = call.kwargs["config"].thinking_config.thinking_level.value.lower()
        assert sent == thinking_level_for(model, level)
        assert sent in GEMINI_THINKING_LEVELS[model]


def test_unsupported_thinking_level_maps_to_the_closest_supported(monkeypatch):
    # Both shipped models take every level, so the mapping is exercised on a
    # stand-in that only takes two of them.
    monkeypatch.setitem(GEMINI_THINKING_LEVELS, "gemini-test-only", ("low", "medium"))
    assert thinking_level_for("gemini-test-only", "low") == "low"
    assert thinking_level_for("gemini-test-only", "minimal") == "low"
    assert thinking_level_for("gemini-test-only", "high") == "medium"


async def test_max_tokens_finish_raises_the_retryable_error():
    usage = SimpleNamespace(
        prompt_token_count=900,
        thoughts_token_count=120,
        candidates_token_count=3,
        total_token_count=1023,
    )
    extractor = _extractor(
        _response('{"entries": []}', finish_reason=genai_types.FinishReason.MAX_TOKENS, usage_metadata=usage)
    )

    with pytest.raises(ExtractionUnavailableError) as info:
        await extractor.extract_from_text("lunch 120", "expense")

    assert info.value.retryable is True
    # Thinking tokens count toward the limit too, so the same config on the
    # fallback model would truncate the same way: no point spending a call.
    assert extractor.client.models.generate_content.call_count == 1


async def test_timeout_on_the_primary_calls_the_fallback_once(monkeypatch):
    wait = MagicMock()
    monkeypatch.setattr(gemini_extractor, "_wait_before_fallback", wait)
    extractor = _extractor(
        httpx.ReadTimeout("timed out"),
        _response('{"entries": [{"date": "2026-10-22", "amount": 18, "description": "garlic"}]}'),
    )

    items = await extractor.extract_from_text("garlic 18", "expense")

    assert [item.amount for item in items] == [18]
    assert [call.kwargs["model"] for call in _calls(extractor)] == [
        GEMINI_MODEL_FOR_OCR,
        GEMINI_FALLBACK_MODEL,
    ]
    wait.assert_called_once()


async def test_timeout_on_both_models_is_the_retryable_error(monkeypatch):
    monkeypatch.setattr(gemini_extractor, "_wait_before_fallback", MagicMock())
    extractor = _extractor(httpx.ReadTimeout("timed out"), httpx.ReadTimeout("timed out"))

    with pytest.raises(ExtractionUnavailableError) as info:
        await extractor.extract_from_text("lunch 120", "expense")

    assert info.value.retryable is True
    assert extractor.client.models.generate_content.call_count == 2


async def test_image_sample_json_parses_into_the_same_result():
    # The schema accepts exactly the shape the image prompt asks for.
    image_schema("expense").model_validate_json(IMAGE_SAMPLE)
    extractor = _extractor(_response(IMAGE_SAMPLE))

    item = await extractor.extract(b"png-bytes", "image/png", "expense")

    assert item == ExpenseData(
        date=date(2026, 10, 22),
        amount=18.5,
        description="lunch",
        category="Food",
        currency="THB",
        payment_channel="Cash",
    )


async def test_image_false_receipt_still_fits_the_schema():
    image_schema("expense").model_validate_json('{"is_valid_receipt": false}')
    extractor = _extractor(_response('{"is_valid_receipt": false}'))

    assert await extractor.extract(b"png-bytes", "image/png", "expense") is None


async def test_text_sample_json_parses_into_the_same_result():
    text_schema("expense").model_validate_json(TEXT_SAMPLE)
    extractor = _extractor(_response(TEXT_SAMPLE))

    items = await extractor.extract_from_text("garlic 18", "expense")

    assert items == [
        ExpenseData(
            date=date(2026, 10, 22),
            amount=18.0,
            description="garlic",
            category="Food",
            currency="THB",
            payment_channel="Cash",
        )
    ]


async def test_audio_sample_json_parses_into_the_same_result():
    audio_schema("expense").model_validate_json(AUDIO_SAMPLE)
    extractor = _extractor(_response(AUDIO_SAMPLE))

    items, transcript = await extractor.extract_from_audio(b"wav-bytes", "audio/wav", "expense")

    assert transcript == "lunch 120"
    assert [item.amount for item in items] == [18]


def test_audio_schema_accepts_the_rejection_shape_too():
    rejected = audio_schema("expense").model_validate_json('{"is_valid": false, "transcript": "noise"}')
    assert rejected.is_valid is False


async def test_attempt_log_carries_the_config_and_token_counts(caplog, monkeypatch):
    monkeypatch.setattr(settings, "gemini_thinking_level", "low")
    usage = SimpleNamespace(
        prompt_token_count=100,
        thoughts_token_count=50,
        candidates_token_count=12,
        total_token_count=162,
    )
    extractor = _extractor(
        _response('{"entries": []}', finish_reason=genai_types.FinishReason.STOP, usage_metadata=usage)
    )

    with caplog.at_level("INFO"):
        await extractor.extract_from_text("lunch 120", "expense")

    lines = [
        record.getMessage()
        for record in caplog.records
        if record.name == "services.extraction.gemini_extractor"
    ]
    assert len(lines) == 1
    for fragment in (
        f"model={GEMINI_MODEL_FOR_OCR}",
        "thinking_level=low",
        "finish=STOP",
        "tokens_prompt=100",
        "tokens_thoughts=50",
        "tokens_candidates=12",
        "ok=ok",
    ):
        assert fragment in lines[0]
