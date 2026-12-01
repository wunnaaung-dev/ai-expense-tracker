"""BodyLimitMiddleware: a declared or streamed body past the limit is a 413."""
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from core.body_limit import DEFAULT_MAX_BYTES, BodyLimitMiddleware
from main import app as real_app


def small_app():
    app = FastAPI()
    app.add_middleware(BodyLimitMiddleware, default=10, limits={"/big": 100})

    @app.post("/echo")
    async def echo(request: Request):
        return {"size": len(await request.body())}

    @app.post("/big")
    async def big(request: Request):
        return {"size": len(await request.body())}

    return TestClient(app)


def chunks(total, size=7):
    sent = 0
    while sent < total:
        piece = min(size, total - sent)
        sent += piece
        yield b"x" * piece


def test_a_declared_length_over_the_limit_is_refused_before_reading():
    response = small_app().post("/echo", content=b"x" * 11)
    assert response.status_code == 413
    assert response.json() == {"code": "request_too_large", "max_bytes": 10}


def test_a_body_at_the_limit_passes():
    assert small_app().post("/echo", content=b"x" * 10).json() == {"size": 10}


def test_a_streamed_body_without_a_length_is_counted_and_cut_off():
    client = small_app()
    response = client.post("/echo", content=chunks(30))
    assert response.status_code == 413
    assert response.json() == {"code": "request_too_large", "max_bytes": 10}
    assert client.post("/echo", content=chunks(10)).json() == {"size": 10}


def test_each_path_has_its_own_limit():
    client = small_app()
    assert client.post("/big", content=b"x" * 100).json() == {"size": 100}
    assert client.post("/big", content=chunks(101)).status_code == 413


def test_the_app_refuses_a_json_body_over_one_megabyte():
    response = TestClient(real_app).post(
        "/api/v1/entries", content=b"x" * (DEFAULT_MAX_BYTES + 1),
        headers={"content-type": "application/json"},
    )
    # Refused before auth or parsing even run.
    assert response.status_code == 413
    assert response.json() == {"code": "request_too_large", "max_bytes": DEFAULT_MAX_BYTES}


def test_the_app_refuses_a_streamed_upload_over_the_extract_limit():
    response = TestClient(real_app).post(
        "/api/v1/entries/extract", content=chunks(25 * 1024 * 1024 + 1, size=1024 * 1024),
        headers={"content-type": "multipart/form-data; boundary=x"},
    )
    assert response.status_code == 413
    assert response.json()["code"] == "request_too_large"
