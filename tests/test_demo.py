"""End-to-end tests for the in-memory Demo Account sandbox and Hybrid AI extraction."""
import io
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import func, select

from constants.ai_reads import DEMO_AI_LIMITS
from constants.storage_providers import DEMO_PROVIDER
from core.config import settings
from core.db import get_db
from core.security import ACCESS_TOKEN_COOKIE, decode_access_token
from main import app
from models.ai_reads import AiTrialDaily, AiTrialUsage, UserApiKey
from models.ai_usage import AiUsage
from models.sessions import UserSession
from models.storage import ExpensesDedup, UserStorageConfig
from models.users import User
from services.auth.auth_service import AuthService
from services.auth.session_service import start_session
from services.demo.store import demo_store
from services.extraction import gemini_extractor


TEXT_OK = '{"entries": [{"date": "2026-12-16", "amount": 120, "description": "Matcha latte", "category": "Food", "currency": "THB", "payment_channel": "Bank"}]}'
TEXT_EMPTY = '{"entries": []}'
SLIP_OK = '{"is_valid_receipt": true, "date": "2026-12-16", "amount": 250, "description": "Cafe slip", "category": "Food", "currency": "THB", "payment_channel": "Bank"}'
VOICE_OK = (
    '{"is_valid": true, "transcript": "coffee 90 baht", "entries": '
    '[{"date": "2026-12-16", "amount": 90, "description": "Coffee", "category": "Food", "currency": "THB", "payment_channel": "Cash"}]}'
)


def _png_bytes(color=(255, 0, 0)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color=color).save(buf, format="PNG")
    return buf.getvalue()


class FakeGemini:
    def __init__(self, answer=TEXT_OK):
        self.answer = answer
        self.calls = 0

    def client(self):
        def generate_content(model, contents, config):
            self.calls += 1
            if isinstance(self.answer, Exception):
                raise self.answer
            return SimpleNamespace(text=self.answer)

        return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content), close=lambda: None)


@pytest.fixture
def gemini(monkeypatch):
    fake = FakeGemini()
    monkeypatch.setattr(gemini_extractor, "_shared_client", lambda: fake.client())
    monkeypatch.setattr(gemini_extractor, "_wait_before_fallback", lambda: None)
    monkeypatch.setattr(settings, "trial_global_daily_cap", 100000)
    return fake


@pytest.fixture
def client_factory(session_factory):
    async def override_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    clients = []

    def make_client(ip: str = "203.81.64.12") -> TestClient:
        c = TestClient(app, client=(ip, 50000))
        clients.append(c)
        return c

    try:
        yield make_client
    finally:
        for c in clients:
            c.close()
        app.dependency_overrides.clear()


# --- 1. Session lifecycle, isolation & zero Postgres writes ----------------------------


async def test_demo_start_sets_cookie_respects_tz_and_touches_no_postgres_tables(client_factory, db):
    c_mmk = client_factory("198.51.100.1")
    r = c_mmk.post("/api/v1/auth/demo?tz=Asia/Yangon")
    assert r.status_code == 200
    body = r.json()
    assert body["is_demo"] is True
    assert body["demo_expires_at"] is not None
    assert body["default_currency"] == "MMK"
    assert body["default_storage_provider"] == DEMO_PROVIDER
    assert body["google_connected"] is False
    assert body["notion_connected"] is False
    assert body["id"] < 0
    assert ACCESS_TOKEN_COOKIE in c_mmk.cookies

    me = c_mmk.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["is_demo"] is True
    assert me.json()["default_currency"] == "MMK"

    c_thb = client_factory("198.51.100.2")
    r_thb = c_thb.post("/api/v1/auth/demo?tz=Asia/Bangkok")
    assert r_thb.status_code == 200
    assert r_thb.json()["default_currency"] == "THB"
    assert r_thb.json()["id"] != body["id"]

    # Zero Postgres rows created for demo users.
    for model in (User, UserSession, UserStorageConfig, ExpensesDedup, AiUsage, AiTrialUsage, UserApiKey):
        count = (await db.execute(select(func.count()).select_from(model))).scalar_one()
        assert count == 0, f"Unexpected DB rows in {model.__tablename__}"


def test_demo_sessions_are_isolated_and_logout_revokes(client_factory):
    visitor_a = client_factory("198.51.100.10")
    visitor_b = client_factory("198.51.100.11")
    visitor_a.post("/api/v1/auth/demo")
    visitor_b.post("/api/v1/auth/demo")

    # Visitor A adds a unique expense and changes settings.
    saved = visitor_a.post(
        "/api/v1/entries",
        json={
            "type": "expense",
            "amount": 777.0,
            "currency": "THB",
            "date": "2026-12-16",
            "category": "Food",
            "description": "Visitor-A-Only-Taco",
            "payment_channel": "Cash",
            "source": "manual",
        },
    )
    assert saved.status_code == 201
    visitor_a.patch("/api/v1/settings", json={"week_start": "sunday", "default_payment_channel": "Bank"})

    # Visitor A sees their entry and updated settings.
    a_list = visitor_a.get("/api/v1/expense?search=Visitor-A-Only-Taco").json()
    assert a_list["totalElements"] == 1
    assert visitor_a.get("/api/v1/settings").json()["week_start"] == "sunday"

    # Visitor B is completely unaffected.
    b_list = visitor_b.get("/api/v1/expense?search=Visitor-A-Only-Taco").json()
    assert b_list["totalElements"] == 0
    assert visitor_b.get("/api/v1/settings").json()["week_start"] == "monday"

    # Logout ends Visitor A's session even if the old token is replayed.
    old_token = visitor_a.cookies.get(ACCESS_TOKEN_COOKIE)
    assert visitor_a.post("/api/auth/logout").status_code == 204
    assert visitor_a.get("/api/auth/me").status_code == 401
    visitor_a.cookies.set(ACCESS_TOKEN_COOKIE, old_token)
    assert visitor_a.get("/api/auth/me").status_code == 401

    # Visitor B is still active.
    assert visitor_b.get("/api/auth/me").status_code == 200


def test_demo_expired_session_returns_401(client_factory):
    c = client_factory("198.51.100.12")
    r = c.post("/api/v1/auth/demo")
    assert r.status_code == 200
    demo_id = decode_access_token(c.cookies.get(ACCESS_TOKEN_COOKIE))["sid"]
    session = demo_store.get(demo_id)
    assert session is not None
    session.user.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    me = c.get("/api/auth/me")
    assert me.status_code == 401
    assert me.json()["detail"] == "Demo session ended"


def test_demo_start_is_rate_limited_per_ip(client_factory):
    ip = "198.51.100.20"
    for _ in range(10):
        c = client_factory(ip)
        assert c.post("/api/v1/auth/demo").status_code == 200
    r = client_factory(ip).post("/api/v1/auth/demo")
    assert r.status_code == 429
    assert r.json()["code"] == "too_many_requests"
    # Different IP is unaffected.
    assert client_factory("198.51.100.21").post("/api/v1/auth/demo").status_code == 200


def test_demo_reset_restores_seed_clears_dedup_and_preserves_ai_quota(client_factory, gemini):
    c = client_factory("198.51.100.30")
    c.post("/api/v1/auth/demo")
    initial_total = c.get("/api/v1/expense?page_size=100").json()["totalElements"]
    assert initial_total > 15

    # Spend 1 live text AI read.
    ex = c.post("/api/v1/entries/extract", data={"type": "expense", "mode": "text", "text": "matcha 120 baht"})
    assert ex.status_code == 200
    assert c.get("/api/v1/ai/status").json()["remaining"]["text"] == DEMO_AI_LIMITS["text"] - 1

    # Save a sample slip (adds record + dedup hash).
    slip_draft = c.post("/api/v1/demo/samples/slip_kbank_coffee/extract").json()["drafts"][0]
    save_r = c.post(
        "/api/v1/entries",
        json={
            "type": slip_draft["type"],
            "amount": slip_draft["amount"],
            "currency": slip_draft["currency"],
            "date": slip_draft["date"],
            "category": slip_draft["category"],
            "description": slip_draft["description"],
            "payment_channel": slip_draft["payment_channel"],
            "source": slip_draft["source"],
            "slip_hash": slip_draft["slip_hash"],
        },
    )
    assert save_r.status_code == 201
    assert c.post("/api/v1/demo/samples/slip_kbank_coffee/extract").json()["status"] == "duplicate"

    # Reset restores original records and clears dedup, but keeps consumed AI quota.
    assert c.post("/api/v1/auth/demo/reset").status_code == 204
    assert c.get("/api/v1/expense?page_size=100").json()["totalElements"] == initial_total
    assert c.post("/api/v1/demo/samples/slip_kbank_coffee/extract").json()["status"] == "draft"
    assert c.get("/api/v1/ai/status").json()["remaining"]["text"] == DEMO_AI_LIMITS["text"] - 1


# --- 2. Full product surface: dashboard, insights, CRUD, export, import ----------------


def test_demo_dashboard_insights_crud_export_and_record_limit(client_factory, monkeypatch):
    c = client_factory("198.51.100.40")
    c.post("/api/v1/auth/demo?tz=Asia/Bangkok")

    # Dashboard & Insights are rich immediately from seeded data.
    dash = c.get("/api/v1/dashboard?period=month")
    assert dash.status_code == 200
    dash_data = dash.json()
    assert dash_data["totals"]["expense"]["current"] > 0
    assert dash_data["totals"]["income"]["current"] > 0
    assert len(dash_data["spending_flow"]["days"]) == 7
    assert dash_data["spending_flow"]["peak"] is not None

    ins = c.get("/api/v1/insights?period=month&months=3")
    assert ins.status_code == 200
    ins_data = ins.json()
    assert len(ins_data["monthly"]["months"]) == 3
    assert len(ins_data["highlights"]) > 0

    summary = c.get("/api/v1/insights/summary")
    assert summary.status_code == 200
    currencies = {item["currency"] for item in summary.json()["currencies"]}
    assert {"THB", "USD", "MMK"} <= currencies

    # Create with client_id replay, PATCH, DELETE.
    cid = str(uuid.uuid4())
    payload = {
        "type": "expense",
        "amount": 150.5,
        "currency": "THB",
        "date": "2026-12-16",
        "category": "Food",
        "description": "Demo replay meal",
        "payment_channel": "Bank",
        "source": "manual",
        "client_id": cid,
    }
    created = c.post("/api/v1/entries", json=payload)
    assert created.status_code == 201
    assert created.json()["replayed"] is False
    record_id = created.json()["entry"]["id"]

    replayed = c.post("/api/v1/entries", json=payload)
    assert replayed.status_code == 201
    assert replayed.json()["replayed"] is True
    assert replayed.json()["entry"]["id"] == record_id

    updated = c.patch(f"/api/v1/expense/{record_id}", json={"amount": 199.0, "category": "Shopping"})
    assert updated.status_code == 200
    assert updated.json()["entry"]["amount"] == 199.0
    assert updated.json()["entry"]["category"] == "Shopping"

    assert c.delete(f"/api/v1/expense/{record_id}").status_code == 204
    assert c.patch(f"/api/v1/expense/{record_id}", json={"amount": 10.0}).status_code == 404

    # Export CSV & XLSX work cleanly.
    count_r = c.get("/api/v1/export/count")
    assert count_r.status_code == 200
    assert count_r.json()["count"] > 20
    csv_r = c.get("/api/v1/export?format=csv")
    assert csv_r.status_code == 200
    assert "text/csv" in csv_r.headers["content-type"]
    xlsx_r = c.get("/api/v1/export?format=xlsx")
    assert xlsx_r.status_code == 200
    assert "spreadsheetml" in xlsx_r.headers["content-type"]

    # Record cap enforcement.
    monkeypatch.setattr(settings, "demo_max_records", count_r.json()["count"])
    over = c.post(
        "/api/v1/entries",
        json={
            "type": "expense",
            "amount": 10.0,
            "currency": "THB",
            "date": "2026-12-16",
            "category": "Food",
            "description": "Over cap",
            "payment_channel": "Cash",
            "source": "manual",
        },
    )
    assert over.status_code == 403
    assert over.json()["code"] == "demo_record_limit_reached"


def test_demo_csv_import_uses_zero_gemini_calls_and_dedups(client_factory, gemini):
    c = client_factory("198.51.100.41")
    c.post("/api/v1/auth/demo")

    csv_body = (
        "Date,Amount,Description,Category,Currency,Payment\n"
        "2026-12-10,120,Street noodles,Food,THB,Cash\n"
        "2026-12-11,450,WeirdCustomBucket,WeirdCustomBucket,THB,Bank\n"
    ).encode("utf-8")

    preview = c.post(
        "/api/v1/import/preview",
        files={"file": ("demo.csv", csv_body, "text/csv")},
    )
    assert preview.status_code == 200
    assert gemini.calls == 0  # NoOpColumnMappingStrategy: 0 Gemini calls!
    rows = preview.json()["rows"]
    assert len(rows) == 2
    assert rows[0]["status"] == "valid"
    assert rows[1]["draft"]["category"] == "General"  # fallback without AI

    commit_entries = [
        {**row["draft"], "occurrence": row["occurrence"]}
        for row in rows
    ]
    committed = c.post("/api/v1/import/commit", json={"entries": commit_entries})
    assert committed.status_code == 201
    assert committed.json()["summary"]["success"] == 2

    # Re-preview detects both rows as already imported.
    re_preview = c.post(
        "/api/v1/import/preview",
        files={"file": ("demo.csv", csv_body, "text/csv")},
    )
    assert re_preview.status_code == 200
    assert re_preview.json()["summary"]["duplicate"] == 2


# --- 3. Hybrid AI extraction (samples + live session/IP/global caps) -------------------


def test_demo_samples_zero_quota_and_exact_text_match(client_factory, gemini):
    c = client_factory("198.51.100.50")
    c.post("/api/v1/auth/demo")

    catalog = c.get("/api/v1/demo/samples")
    assert catalog.status_code == 200
    samples = catalog.json()["samples"]
    modes = {s["mode"] for s in samples}
    assert modes == {"text", "slip", "voice"}

    # Extract each kind via /demo/samples/{id}/extract at 0 Gemini cost.
    for sample_id in ("text_thb_lunch", "slip_kbank_coffee", "voice_evening"):
        r = c.post(f"/api/v1/demo/samples/{sample_id}/extract")
        assert r.status_code == 200
        assert r.json()["status"] == "draft"
        assert len(r.json()["drafts"]) >= 1

    # Unknown sample -> 404 demo_sample_not_found.
    missing = c.post("/api/v1/demo/samples/does_not_exist/extract")
    assert missing.status_code == 404
    assert missing.json()["code"] == "demo_sample_not_found"

    # Pasting exact sample text into /entries/extract also runs at 0 Gemini cost.
    text_sample = next(s for s in samples if s["id"] == "text_mmk_daily")
    r_exact = c.post(
        "/api/v1/entries/extract",
        data={"type": "expense", "mode": "text", "text": text_sample["preview_text"]},
    )
    assert r_exact.status_code == 200
    assert r_exact.json()["status"] == "draft"
    assert len(r_exact.json()["drafts"]) == 2
    assert gemini.calls == 0

    status_data = c.get("/api/v1/ai/status").json()
    assert status_data["limits"] == DEMO_AI_LIMITS
    assert status_data["remaining"] == DEMO_AI_LIMITS
    assert status_data["mode"] == "trial"


def test_demo_live_ai_caps_refund_ip_quota_and_global_pause(client_factory, gemini, monkeypatch):
    ip = "198.51.100.60"
    c = client_factory(ip)
    c.post("/api/v1/auth/demo")

    # Unreadable live call refunds quota.
    gemini.answer = TEXT_EMPTY
    r_unreadable = c.post("/api/v1/entries/extract", data={"type": "expense", "mode": "text", "text": "hello world"})
    assert r_unreadable.status_code == 200
    assert r_unreadable.json()["status"] == "unreadable"
    assert c.get("/api/v1/ai/status").json()["remaining"]["text"] == DEMO_AI_LIMITS["text"]

    # Consume all 3 text reads.
    gemini.answer = TEXT_OK
    for i in range(DEMO_AI_LIMITS["text"]):
        r = c.post("/api/v1/entries/extract", data={"type": "expense", "mode": "text", "text": f"lunch {i} 80 baht"})
        assert r.status_code == 200
        assert r.json()["status"] == "draft"

    # 4th text read hits 402 trial_exhausted.
    r4 = c.post("/api/v1/entries/extract", data={"type": "expense", "mode": "text", "text": "one more 50 baht"})
    assert r4.status_code == 402
    assert r4.json()["code"] == "trial_exhausted"
    assert r4.json()["kind"] == "text"
    assert r4.json()["remaining"]["text"] == 0

    # Slip (2) and voice (1) still work in the same session up to their own caps.
    gemini.answer = SLIP_OK
    for idx, color in enumerate([(10, 0, 0), (20, 0, 0)]):
        r_slip = c.post(
            "/api/v1/entries/extract",
            data={"type": "expense", "mode": "slip"},
            files=[("file", (f"s{idx}.png", _png_bytes(color), "image/png"))],
        )
        assert r_slip.status_code == 200
        assert r_slip.json()["status"] == "draft"

    gemini.answer = VOICE_OK
    r_voice = c.post(
        "/api/v1/entries/extract",
        data={"type": "expense", "mode": "voice", "duration_seconds": "5"},
        files={"file": ("v.webm", b"fake-audio-bytes", "audio/webm")},
    )
    assert r_voice.status_code == 200
    assert r_voice.json()["status"] == "draft"

    # Total live calls for this IP is now 3 + 2 + 1 = 6 == DEMO_IP_DAILY_AI_LIMIT.
    # Starting a BRAND NEW demo session from the SAME IP still has 0 live reads left!
    c2 = client_factory(ip)
    c2.post("/api/v1/auth/demo")
    status2 = c2.get("/api/v1/ai/status").json()
    assert status2["remaining"] == {"text": 0, "slip": 0, "voice": 0}
    assert status2["mode"] == "none"
    gemini.answer = TEXT_OK
    blocked = c2.post("/api/v1/entries/extract", data={"type": "expense", "mode": "text", "text": "fresh session 99"})
    assert blocked.status_code == 402
    assert blocked.json()["code"] == "trial_exhausted"

    # Canned samples STILL work even when IP live quota is exhausted!
    assert c2.post("/api/v1/demo/samples/text_thb_lunch/extract").status_code == 200

    # Global trial cap pauses live demo AI on another IP too, while canned samples keep working.
    monkeypatch.setattr(settings, "trial_global_daily_cap", 0)
    c3 = client_factory("198.51.100.61")
    c3.post("/api/v1/auth/demo")
    paused = c3.post("/api/v1/entries/extract", data={"type": "expense", "mode": "text", "text": "custom 100"})
    assert paused.status_code == 503
    assert paused.json()["code"] == "trial_paused"
    assert c3.post("/api/v1/demo/samples/voice_evening/extract").status_code == 200


# --- 4. Restrictions, storage status, sessions & real-account boundary -----------------


def test_demo_restricted_endpoints_and_storage_providers(client_factory):
    c = client_factory("198.51.100.70")
    c.post("/api/v1/auth/demo")

    # Storage providers shows demo as ready without DB queries.
    providers = c.get("/api/v1/storage/providers")
    assert providers.status_code == 200
    pdata = providers.json()
    assert pdata["default_storage_provider"] == DEMO_PROVIDER
    demo_entry = next(p for p in pdata["providers"] if p["provider"] == DEMO_PROVIDER)
    assert demo_entry["connected"] is True
    assert demo_entry["status"] == "ready"

    # Sessions returns single synthetic current session.
    sessions = c.get("/api/auth/sessions")
    assert sessions.status_code == 200
    assert len(sessions.json()) == 1
    assert sessions.json()[0]["current"] is True

    # Account-level & storage-mutating endpoints return 403 demo_restricted.
    restricted_calls = [
        ("PUT", "/api/v1/ai/key", {"json": {"api_key": "AIzaSyUSERkey0123456789abcdefghijklmnopq", "consent": True}}),
        ("DELETE", "/api/v1/ai/key", {}),
        ("DELETE", "/api/auth/me", {}),
        ("GET", "/api/auth/google/connect", {}),
        ("GET", "/api/auth/notion/connect", {}),
        ("DELETE", "/api/auth/sessions/other-session-id", {}),
        ("POST", "/api/auth/sessions/revoke-others", {}),
        ("PUT", "/api/v1/storage/default", {"json": {"provider": "notion"}}),
        ("PUT", "/api/v1/storage/notion", {"json": {"token": "secret_xxx"}}),
        ("GET", "/api/v1/storage/notion/pages", {}),
        ("POST", "/api/v1/storage/notion/setup", {"json": {}}),
        ("DELETE", "/api/v1/storage/notion", {}),
        ("POST", "/api/v1/storage/provision", {}),
        ("POST", "/api/v1/storage/repair", {}),
        ("GET", "/api/v1/storage", {}),
        ("GET", "/api/v1/storage/status", {}),
    ]
    for method, path, kwargs in restricted_calls:
        resp = c.request(method, path, **kwargs)
        assert resp.status_code == 403, f"{method} {path} returned {resp.status_code}: {resp.text}"
        assert resp.json()["code"] == "demo_restricted", f"{method} {path} returned {resp.json()}"


async def test_real_user_cannot_call_demo_only_endpoints_and_keeps_is_demo_false(client_factory, db):
    user = await AuthService(db).get_or_create_google_user(
        {"sub": "real-sub-1", "email": "real@example.com", "name": "Real User", "picture": None}
    )
    token = await start_session(db, user.id, None)

    c = client_factory("198.51.100.80")
    c.cookies.set(ACCESS_TOKEN_COOKIE, token)

    me = c.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["is_demo"] is False
    assert me.json()["demo_expires_at"] is None

    r_reset = c.post("/api/v1/auth/demo/reset")
    assert r_reset.status_code == 403
    assert r_reset.json()["code"] == "demo_only"

    r_sample = c.post("/api/v1/demo/samples/text_thb_lunch/extract")
    assert r_sample.status_code == 403
    assert r_sample.json()["code"] == "demo_only"


def test_real_oauth_login_revokes_prior_demo_session(client_factory, monkeypatch):
    from core.oauth import oauth

    c = client_factory("198.51.100.90")
    c.post("/api/v1/auth/demo")
    demo_token = c.cookies.get(ACCESS_TOKEN_COOKIE)
    demo_id = decode_access_token(demo_token)["sid"]
    assert demo_store.get(demo_id) is not None

    async def fake_notion_token(request):
        return {
            "access_token": "notion-secret-token",
            "bot_id": "bot-1",
            "workspace_id": "ws-1",
            "workspace_name": "My Workspace",
            "owner": {
                "type": "user",
                "user": {
                    "id": "notion-user-upgrade-1",
                    "name": "Upgraded User",
                    "avatar_url": None,
                    "person": {"email": "upgraded@example.com"},
                },
            },
        }

    monkeypatch.setattr(oauth.notion, "authorize_access_token", fake_notion_token)
    cb = c.get("/api/auth/notion/callback", follow_redirects=False)
    assert cb.status_code == 302
    assert "status=success" in cb.headers["location"]

    # Prior demo session was freed immediately and the cookie now belongs to the real user.
    assert demo_store.get(demo_id) is None
    me = c.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["is_demo"] is False
    assert me.json()["name"] == "Upgraded User"
    assert me.json()["notion_connected"] is True
