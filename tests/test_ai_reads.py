"""AI reads: the lifetime free trial and the user's own Gemini key (BYOK)."""
import asyncio
import io
import logging
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from google.genai import errors as genai_errors
from PIL import Image
from sqlalchemy import func, select

from core.config import settings
from core.crypto import encrypt_ai_key
from core.db import get_db
from core.dependencies import get_google_http_client
from core.redaction import RedactingFilter, redact
from core.security import get_current_user
from main import app
from models.ai_reads import AiTrialDaily, AiTrialUsage, UserApiKey
from models.storage import ExpensesDedup
from models.users import User
from services.auth.auth_service import AuthService
from services.dedup.hash_checker import DuplicateChecker
from services.extraction import gemini_extractor
from services.extraction.ai_reads import AiReads, reset_reservations
from services.extraction.errors import TrialExhaustedError
from services.extraction.gemini_extractor import GeminiExtractor

USER_KEY = "AIzaSyUSERkey0123456789abcdefghijklmnopq"
OTHER_KEY = "AIzaSyOTHERkey0123456789abcdefghijklmno"
AQ_KEY = "AQ.Ab8RN6LnewAuthKey0123456789abcdefghijklmnopqrstuvwxyz"
APP_KEY = "app-key"

TEXT_OK = '{"entries": [{"date": "2026-12-01", "amount": 50, "description": "lunch", "category": "Food"}]}'
TEXT_NONE = '{"entries": []}'
SLIP_OK = '{"is_valid_receipt": true, "date": "2026-12-01", "amount": 50, "description": "shop", "category": "Food"}'
VOICE_OK = (
    '{"is_valid": true, "transcript": "lunch 50", "entries": '
    '[{"date": "2026-12-01", "amount": 50, "description": "lunch", "category": "Food"}]}'
)


def api_error(code: int, status: str, reason=None, retry_delay=None) -> genai_errors.APIError:
    details = []
    if reason:
        details.append({"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason})
    if retry_delay:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry_delay})
    body = {"error": {"code": code, "message": f"{status} for key={USER_KEY}", "status": status, "details": details}}
    cls = genai_errors.ServerError if code >= 500 else genai_errors.ClientError
    return cls(code, body)


class FakeGemini:
    """Stands in for both the shared app-key client and the per-call user-key clients."""

    def __init__(self, answer=TEXT_OK):
        self.answer = answer
        self.keys = []  # the api key of every generate_content call, in order

    def client(self, api_key):
        def generate_content(model, contents, config):
            self.keys.append(api_key)
            if isinstance(self.answer, Exception):
                raise self.answer
            return SimpleNamespace(text=self.answer)

        return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content), close=lambda: None)


@pytest.fixture
def gemini(monkeypatch):
    fake = FakeGemini()
    monkeypatch.setattr(gemini_extractor, "_shared_client", lambda: fake.client(APP_KEY))
    monkeypatch.setattr(gemini_extractor.genai, "Client", lambda api_key, http_options=None: fake.client(api_key))
    monkeypatch.setattr(gemini_extractor, "_wait_before_fallback", lambda: None)
    monkeypatch.setattr(settings, "trial_global_daily_cap", 100000)
    return fake


async def make_user(db, sub="g-reads") -> User:
    user = User(google_sub=sub, default_storage_provider="google_sheets")
    db.add(user)
    await db.commit()
    return user


async def set_used(db, user_id, **used):
    for kind, count in used.items():
        db.add(AiTrialUsage(user_id=user_id, kind=kind, used=count, reserved=0))
    await db.commit()


async def save_user_key(db, user_id, key=USER_KEY, status="active"):
    ciphertext, version = encrypt_ai_key(key)
    db.add(UserApiKey(user_id=user_id, ciphertext=ciphertext, last4=key[-4:], key_version=version, status=status))
    await db.commit()


async def usage(db, user_id) -> dict:
    rows = (await db.execute(
        select(AiTrialUsage.kind, AiTrialUsage.used, AiTrialUsage.reserved).where(AiTrialUsage.user_id == user_id)
    )).all()
    return {kind: (used, reserved) for kind, used, reserved in rows}


@pytest.fixture
async def user(db):
    return await make_user(db)


def google_check(status_code=200):
    """A Google key-check endpoint that answers `status_code` and records the key header."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status_code, json={"models": []})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


@pytest.fixture
def http(db, user, gemini):
    async def override_db():
        yield db

    check_client, check_requests = google_check()
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_google_http_client] = lambda: holder.client
    holder = SimpleNamespace(client=check_client, requests=check_requests)
    yield SimpleNamespace(client=TestClient(app), google=holder)
    app.dependency_overrides.clear()


def extract_text(http, text="lunch 50"):
    return http.client.post("/api/v1/entries/extract", data={"type": "expense", "mode": "text", "text": text})


def png(color=(255, 0, 0), size=(8, 8)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="PNG")
    return out.getvalue()


def extract_slips(http, *images):
    files = [("file", (f"slip{i}.png", data, "image/png")) for i, data in enumerate(images)]
    return http.client.post("/api/v1/entries/extract", data={"type": "expense", "mode": "slip"}, files=files)


# --- status ----------------------------------------------------------------------------


async def test_a_new_user_has_the_full_trial(http):
    body = http.client.get("/api/v1/ai/status").json()
    assert body == {
        "limits": {"text": 10, "slip": 10, "voice": 3},
        "remaining": {"text": 10, "slip": 10, "voice": 3},
        "mode": "trial",
        "key": None,
        "trial_key_tier": "free",
    }


async def test_mode_is_none_when_every_free_read_is_used_and_no_key(db, user, http):
    await set_used(db, user.id, text=10, slip=10, voice=3)
    assert http.client.get("/api/v1/ai/status").json()["mode"] == "none"


# --- counting --------------------------------------------------------------------------


async def test_a_usable_text_read_uses_one_trial_read_on_the_app_key(db, user, http, gemini):
    response = extract_text(http)
    assert response.json()["status"] == "draft"
    assert await usage(db, user.id) == {"text": (1, 0)}
    assert gemini.keys == [APP_KEY]
    assert http.client.get("/api/v1/ai/status").json()["remaining"]["text"] == 9


async def test_an_unreadable_result_refunds_the_read(db, user, http, gemini):
    gemini.answer = TEXT_NONE
    assert extract_text(http).json()["status"] == "unreadable"
    assert await usage(db, user.id) == {"text": (0, 0)}


async def test_a_gemini_failure_refunds_the_read(db, user, http, gemini):
    gemini.answer = api_error(503, "UNAVAILABLE")
    response = extract_text(http)
    assert response.status_code == 503
    assert response.json()["code"] == "extraction_unavailable"
    assert await usage(db, user.id) == {"text": (0, 0)}


async def test_a_duplicate_slip_never_touches_the_trial(db, user, http, gemini):
    image = png()
    db.add(ExpensesDedup(user_id=user.id, hash=DuplicateChecker.compute_hash_sync(image)))
    await db.commit()
    assert extract_slips(http, image).json()["status"] == "duplicate"
    assert await usage(db, user.id) == {}
    assert gemini.keys == []


async def test_a_used_up_kind_is_402_with_what_is_left(db, user, http, gemini):
    await set_used(db, user.id, voice=3, text=9)
    response = http.client.post(
        "/api/v1/entries/extract",
        data={"type": "expense", "mode": "voice", "duration_seconds": "5"},
        files={"file": ("v.webm", b"audio", "audio/webm")},
    )
    assert response.status_code == 402
    assert response.json() == {
        "code": "trial_exhausted", "kind": "voice", "remaining": {"text": 1, "slip": 10, "voice": 0},
    }
    assert gemini.keys == []


async def test_photos_past_the_last_slip_read_are_reported_per_file(db, user, http, gemini):
    gemini.answer = SLIP_OK
    await set_used(db, user.id, slip=9)
    body = extract_slips(http, png((1, 2, 3)), png((4, 5, 6))).json()
    assert body["status"] == "draft"
    assert len(body["drafts"]) == 1
    assert sorted(f["status"] for f in body["files"]) == ["draft", "trial_exhausted"]
    assert await usage(db, user.id) == {"slip": (10, 0)}


async def test_a_slip_request_with_no_read_left_is_402(db, user, http, gemini):
    await set_used(db, user.id, slip=10)
    response = extract_slips(http, png())
    assert response.status_code == 402
    assert response.json()["code"] == "trial_exhausted"


async def test_twenty_parallel_slips_with_one_read_left_get_exactly_one(db, user, gemini):
    gemini.answer = SLIP_OK
    await set_used(db, user.id, slip=9)
    extractor = GeminiExtractor(reads=AiReads(db, user.id))
    outcomes = await asyncio.gather(
        *(extractor.extract(b"img", "image/png", "expense") for _ in range(20)),
        return_exceptions=True,
    )
    assert sum(isinstance(o, TrialExhaustedError) for o in outcomes) == 19
    assert sum(o is not None and not isinstance(o, Exception) for o in outcomes) == 1
    assert len(gemini.keys) == 1
    assert await usage(db, user.id) == {"slip": (10, 0)}


async def test_past_the_global_daily_cap_the_trial_pauses(db, user, http, monkeypatch):
    monkeypatch.setattr(settings, "trial_global_daily_cap", 1)
    assert extract_text(http).status_code == 200
    response = extract_text(http)
    assert response.status_code == 503
    assert response.json() == {"code": "trial_paused"}
    assert await usage(db, user.id) == {"text": (1, 0)}  # the paused read was handed back


async def test_reservations_left_by_a_crash_are_reset(db, user):
    db.add(AiTrialUsage(user_id=user.id, kind="text", used=2, reserved=3))
    await db.commit()
    await reset_reservations(db)
    assert await usage(db, user.id) == {"text": (2, 0)}


# --- the user's own key ----------------------------------------------------------------


async def test_an_active_user_key_is_used_and_the_trial_never_changes(db, user, http, gemini):
    await save_user_key(db, user.id)
    assert extract_text(http).json()["status"] == "draft"
    assert gemini.keys == [USER_KEY]
    assert await usage(db, user.id) == {}
    row = await db.get(UserApiKey, user.id)
    await db.refresh(row)
    assert row.last_used_at is not None


async def test_an_invalid_user_key_is_409_marks_it_and_never_falls_back(db, user, http, gemini):
    await save_user_key(db, user.id)
    gemini.answer = api_error(400, "INVALID_ARGUMENT", reason="API_KEY_INVALID")
    response = extract_text(http)
    assert response.status_code == 409
    assert response.json() == {"code": "user_key_invalid"}
    assert gemini.keys == [USER_KEY]  # one call, on the user's key; never the app key
    row = await db.get(UserApiKey, user.id)
    await db.refresh(row)
    assert row.status == "invalid" and row.last_error_at is not None
    assert await usage(db, user.id) == {}

    # Once marked, Gemini isn't called at all and the trial still isn't used.
    assert extract_text(http).status_code == 409
    assert gemini.keys == [USER_KEY]
    assert http.client.get("/api/v1/ai/status").json()["mode"] == "own_key_invalid"


async def test_a_rate_limited_user_key_is_429_and_stays_active(db, user, http, gemini):
    await save_user_key(db, user.id)
    gemini.answer = api_error(429, "RESOURCE_EXHAUSTED", retry_delay="17s")
    response = extract_text(http)
    assert response.status_code == 429
    assert response.json() == {"code": "user_key_rate_limited", "retry_after": 17}
    assert response.headers["retry-after"] == "17"
    assert set(gemini.keys) == {USER_KEY}
    row = await db.get(UserApiKey, user.id)
    await db.refresh(row)
    assert row.status == "active"
    assert await usage(db, user.id) == {}


async def test_import_mapping_uses_the_user_key_and_never_a_trial_read(db, user, gemini):
    await save_user_key(db, user.id)
    gemini.answer = '{"classifications": [{"value": "noodles", "category": "Food"}]}'
    extractor = GeminiExtractor(reads=AiReads(db, user.id))
    assert await extractor.classify_categories(["noodles"], "expense") == {"noodles": "Food"}
    assert gemini.keys == [USER_KEY]
    assert await usage(db, user.id) == {}


async def test_import_mapping_without_a_key_uses_the_app_key_uncounted(db, user, gemini):
    gemini.answer = '{"classifications": []}'
    extractor = GeminiExtractor(reads=AiReads(db, user.id))
    await extractor.classify_categories(["noodles"], "expense")
    assert gemini.keys == [APP_KEY]
    assert await usage(db, user.id) == {}


# --- PUT / DELETE /ai/key --------------------------------------------------------------


async def test_save_then_delete_key_brings_the_old_trial_counts_back(db, user, http, gemini):
    await set_used(db, user.id, text=3, voice=3)
    response = http.client.put("/api/v1/ai/key", json={"api_key": USER_KEY, "consent": True})
    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "own_key"
    assert body["key"]["last4"] == USER_KEY[-4:] and body["key"]["status"] == "active"
    assert http.google.requests[0].headers["x-goog-api-key"] == USER_KEY
    assert "key=" not in str(http.google.requests[0].url)

    # Voice works on the user's key while the trial is paused.
    gemini.answer = VOICE_OK
    voice = http.client.post(
        "/api/v1/entries/extract",
        data={"type": "expense", "mode": "voice", "duration_seconds": "5"},
        files={"file": ("v.webm", b"audio", "audio/webm")},
    )
    assert voice.json()["status"] == "draft"
    assert gemini.keys == [USER_KEY]
    assert await usage(db, user.id) == {"text": (3, 0), "voice": (3, 0)}

    body = http.client.delete("/api/v1/ai/key").json()
    assert body["mode"] == "trial"
    assert body["key"] is None
    assert body["remaining"] == {"text": 7, "slip": 10, "voice": 0}
    assert await db.get(UserApiKey, user.id) is None


async def test_replacing_a_key_resets_it_to_active(db, user, http):
    await save_user_key(db, user.id, status="invalid")
    body = http.client.put("/api/v1/ai/key", json={"api_key": OTHER_KEY, "consent": True}).json()
    assert body["mode"] == "own_key"
    assert body["key"]["last4"] == OTHER_KEY[-4:]


async def test_put_key_accepts_the_new_aq_auth_key_format(db, user, http):
    body = http.client.put("/api/v1/ai/key", json={"api_key": AQ_KEY, "consent": True}).json()
    assert body["mode"] == "own_key"
    assert body["key"]["last4"] == AQ_KEY[-4:]
    assert len(http.google.requests) == 1


def test_redact_strips_aq_auth_keys():
    assert "AQ." not in redact(f"failed with key {AQ_KEY} today")


@pytest.mark.parametrize("payload, code", [
    ({"api_key": "AQ.short", "consent": True}, "invalid_key_format"),
    ({"api_key": USER_KEY}, "consent_required"),
    ({"api_key": USER_KEY, "consent": False}, "consent_required"),
    ({"api_key": "sk-not-a-gemini-key-0123456789", "consent": True}, "invalid_key_format"),
    ({"api_key": "AIzashort", "consent": True}, "invalid_key_format"),
])
async def test_put_key_rejects_without_consent_or_a_bad_shape(db, user, http, payload, code):
    response = http.client.put("/api/v1/ai/key", json=payload)
    assert response.status_code == 422
    assert response.json() == {"code": code}
    assert USER_KEY not in response.text
    assert http.google.requests == []
    assert await db.get(UserApiKey, user.id) is None


@pytest.mark.parametrize("google_status, http_status, code", [
    (400, 422, "key_rejected"),
    (403, 422, "key_rejected"),
    (500, 503, "key_check_unavailable"),
])
async def test_a_key_google_refuses_is_never_stored(db, user, http, google_status, http_status, code):
    http.google.client, http.google.requests = google_check(google_status)
    response = http.client.put("/api/v1/ai/key", json={"api_key": USER_KEY, "consent": True})
    assert response.status_code == http_status
    assert response.json() == {"code": code}
    assert await db.get(UserApiKey, user.id) is None


# --- secrets ---------------------------------------------------------------------------


async def test_the_key_is_encrypted_and_never_in_a_response(db, user, http):
    responses = [
        http.client.put("/api/v1/ai/key", json={"api_key": USER_KEY, "consent": True}),
        http.client.get("/api/v1/ai/status"),
    ]
    row = await db.get(UserApiKey, user.id)
    assert USER_KEY not in row.ciphertext and row.last4 == USER_KEY[-4:]
    responses.append(http.client.delete("/api/v1/ai/key"))
    assert all(USER_KEY not in r.text for r in responses)


async def test_a_gemini_error_body_never_echoes_the_key(db, user, http, gemini):
    gemini.answer = api_error(503, "UNAVAILABLE")
    response = extract_text(http)
    assert USER_KEY not in response.text
    assert "[REDACTED]" in response.json()["message"]


def test_redact_strips_keys_and_key_params():
    text = f"GET https://x.googleapis.com/v1/models?key={USER_KEY}&alt=json failed; also key AIzaSyAnother0123456789abcdefgh"
    cleaned = redact(text)
    assert "AIza" not in cleaned
    assert "&alt=json" in cleaned
    assert redact("https://x.test/?key=plain-secret") == "https://x.test/?key=[REDACTED]"


def test_the_redaction_filter_strips_a_key_from_a_logged_exception():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(RedactingFilter())
    logger = logging.getLogger("test_ai_reads.redaction")
    logger.addHandler(handler)
    try:
        try:
            raise RuntimeError(f"400 for url ...?key={USER_KEY}")
        except RuntimeError:
            logger.exception("Gemini failed with %s", USER_KEY)
    finally:
        logger.removeHandler(handler)
    output = stream.getvalue()
    assert USER_KEY not in output
    assert "Gemini failed with [REDACTED]" in output
    assert "RuntimeError" in output


def test_the_redaction_filter_keeps_uvicorn_access_log_args():
    from uvicorn.logging import AccessFormatter

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False))
    handler.addFilter(RedactingFilter())
    logger = logging.getLogger("test_ai_reads.access")
    logger.propagate = False
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        logger.info('%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "GET", "/api/auth/me", "1.1", 401)
        logger.info('%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "GET", f"/x?key={USER_KEY}", "1.1", 200)
    finally:
        logger.removeHandler(handler)
        logger.propagate = True
    lines = stream.getvalue().splitlines()
    assert lines[0] == '1.2.3.4:5 - "GET /api/auth/me HTTP/1.1" 401 Unauthorized'
    assert USER_KEY not in lines[1]
    assert "/x?key=[REDACTED]" in lines[1]


async def test_delete_account_removes_trial_counts_and_the_key(db, user):
    await set_used(db, user.id, text=2)
    await save_user_key(db, user.id)
    await AuthService(db).delete_account(user)
    for model in (AiTrialUsage, UserApiKey):
        assert (await db.execute(select(func.count()).select_from(model))).scalar_one() == 0


# --- Postgres: real row-level concurrency ----------------------------------------------

from tests.test_provisioning_concurrency import TEST_DATABASE_URL, pg_session_factory  # noqa: E402,F401


@pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL not set")
async def test_twenty_requests_on_separate_sessions_take_the_last_read_once(pg_session_factory, gemini):
    gemini.answer = SLIP_OK
    async with pg_session_factory() as session:
        user_id = (await make_user(session)).id
        await set_used(session, user_id, slip=9)

    async def one_request():
        async with pg_session_factory() as session:
            return await GeminiExtractor(reads=AiReads(session, user_id)).extract(b"img", "image/png", "expense")

    outcomes = await asyncio.gather(*(one_request() for _ in range(20)), return_exceptions=True)
    assert sum(isinstance(o, TrialExhaustedError) for o in outcomes) == 19
    assert len(gemini.keys) == 1
    async with pg_session_factory() as session:
        assert await usage(session, user_id) == {"slip": (10, 0)}


# --- input caps ------------------------------------------------------------------------


def test_a_large_slip_photo_is_shrunk_to_1600px_and_odd_formats_pass_through():
    from services.extraction.image_resize import shrink_image

    data, mime = shrink_image(png(size=(3200, 1000)), "image/png")
    assert mime == "image/jpeg"
    assert Image.open(io.BytesIO(data)).size == (1600, 500)

    small = png(size=(800, 600))
    assert shrink_image(small, "image/png") == (small, "image/png")
    assert shrink_image(b"heic-bytes", "image/heic") == (b"heic-bytes", "image/heic")
