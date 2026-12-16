from starlette.responses import Response

from core.config import settings
from core.security import ACCESS_TOKEN_COOKIE, ACCESS_TOKEN_MAX_AGE

COOKIE_SAMESITE = "lax"

def _cookie_kwargs() -> dict:
    # Host-only (no domain): the browser sees the API on the frontend host via the Vercel rewrite.
    return {
        "path": "/",
        "httponly": True,
        "secure": settings.secure_cookies,
        "samesite": COOKIE_SAMESITE,
    }

def set_auth_cookie(response: Response, token: str, max_age: int = ACCESS_TOKEN_MAX_AGE) -> None:
    response.set_cookie(
        key=ACCESS_TOKEN_COOKIE,
        value=token,
        max_age=max_age,
        **_cookie_kwargs(),
    )
