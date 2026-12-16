NOTION_PROVIDER = "notion"
GOOGLE_SHEETS_PROVIDER = "google_sheets"
# In-memory sandbox provider for demo sessions (never persisted to Postgres).
DEMO_PROVIDER = "demo"

STORAGE_PROVIDERS = (NOTION_PROVIDER, GOOGLE_SHEETS_PROVIDER)

__all__ = ["NOTION_PROVIDER", "GOOGLE_SHEETS_PROVIDER", "DEMO_PROVIDER", "STORAGE_PROVIDERS"]
