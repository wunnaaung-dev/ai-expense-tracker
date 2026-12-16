from typing import Literal

from cryptography.fernet import Fernet
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from constants.ai_models import GEMINI_THINKING_LEVEL_ORDER


class Settings(BaseSettings):
    gemini_api_key: str = ""
    gemini_thinking_level: str = "low"
    # Gemini calls per user per Bangkok day (429 ai_quota_exceeded past it).
    ai_daily_call_limit: int = Field(default=150, ge=1)
    # Free-trial Gemini calls across all users per Bangkok day (503 trial_paused past it).
    trial_global_daily_cap: int = Field(default=500, ge=0)
    # The app key's Gemini tier; "free" makes the frontend show the data-use note.
    trial_key_tier: Literal["free", "paid"] = "free"
    # Fernet keys for users' Gemini keys, comma-separated, newest first (MultiFernet
    # rotation). Blank = CREDENTIALS_ENCRYPTION_KEY.
    ai_key_encryption_keys: str = ""

    # In-memory demo sandbox bounds and per-IP live Gemini cap.
    demo_session_ttl_seconds: int = Field(default=7200, ge=60)
    demo_max_sessions: int = Field(default=500, ge=1)
    demo_max_records: int = Field(default=500, ge=1)
    demo_ip_daily_ai_limit: int = Field(default=6, ge=0)

    google_client_id: str = Field(min_length=1)
    google_client_secret: str = Field(min_length=1)
    redirect_uri: str = ""
    
    notion_client_id: str = ""
    notion_client_secret: str = ""
    notion_redirect_uri: str = ""
    
    frontend_url: str = "http://localhost:5173"
    database_url: str = ""
    jwt_secret: str = Field(min_length=32)
    session_secret: str = Field(min_length=32)
    credentials_encryption_key: str = Field(min_length=1)
   
    cookie_secure: bool | None = None
    allowed_origins: str = "http://localhost:5173"
    allowed_origin_regex: str = ""
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator("credentials_encryption_key")
    @classmethod
    def _valid_fernet_key(cls, value: str) -> str:
        try:
            Fernet(value.encode("utf-8"))
        except Exception as exc:
            raise ValueError(
                "CREDENTIALS_ENCRYPTION_KEY must be a valid Fernet key; "
                'generate one with: python -c "from cryptography.fernet import '
                'Fernet; print(Fernet.generate_key().decode())"'
            ) from exc
        return value

    @field_validator("ai_key_encryption_keys")
    @classmethod
    def _valid_ai_key_encryption_keys(cls, value: str) -> str:
        for key in (part.strip() for part in value.split(",")):
            if not key:
                continue
            try:
                Fernet(key.encode("utf-8"))
            except Exception as exc:
                raise ValueError(
                    "AI_KEY_ENCRYPTION_KEYS must be comma-separated valid Fernet keys"
                ) from exc
        return value

    @field_validator("gemini_thinking_level")
    @classmethod
    def _valid_thinking_level(cls, value: str) -> str:
        level = value.strip().lower()
        if level not in GEMINI_THINKING_LEVEL_ORDER:
            raise ValueError(
                "GEMINI_THINKING_LEVEL must be one of: " + ", ".join(GEMINI_THINKING_LEVEL_ORDER)
            )
        return level

    @property
    def secure_cookies(self) -> bool:
        """Cookies are Secure when explicitly asked for, or automatically on https."""
        if self.cookie_secure is not None:
            return self.cookie_secure
        return self.frontend_url.startswith("https://")

    @property
    def ai_key_fernet_keys(self) -> list[str]:
        """Users' Gemini key encryption keys, newest first."""
        keys = [key.strip() for key in self.ai_key_encryption_keys.split(",") if key.strip()]
        return keys or [self.credentials_encryption_key]

    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.allowed_origins.split(",") if origin.strip()]


settings = Settings()
