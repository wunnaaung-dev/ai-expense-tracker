from cryptography.fernet import Fernet
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from constants.ai_models import GEMINI_THINKING_LEVEL_ORDER


class Settings(BaseSettings):
    gemini_api_key: str = ""
    gemini_thinking_level: str = "low"
    # Gemini calls per user per Bangkok day (429 ai_quota_exceeded past it).
    ai_daily_call_limit: int = Field(default=150, ge=1)
    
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
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.allowed_origins.split(",") if origin.strip()]


settings = Settings()
