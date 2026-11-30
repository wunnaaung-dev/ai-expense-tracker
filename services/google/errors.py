from constants.storage_providers import GOOGLE_SHEETS_PROVIDER
from services.storage.errors import StoragePermissionError

# Google's reason when the Drive/Sheets API is off in our Cloud project: a server config
# problem, not the user's grant, so reconsent or retries can't fix it.
SERVICE_DISABLED = "SERVICE_DISABLED"
SERVICE_DISABLED_HINT = (
    " -> Enable the Google Drive API and Google Sheets API in the Google Cloud project"
    " that owns GOOGLE_CLIENT_ID, then retry."
)


# GoogleApiError.error_reason when no response came back at all (timeout, connection error).
TRANSPORT_ERROR = "TRANSPORT_ERROR"


class GoogleApiError(Exception):
    """Raised when a Google Sheets/Drive API call returns an error status."""

    def __init__(self, status: int, reason: str = "", error_reason: str = "", headers=None):
        # reason: Google's human-readable message; error_reason: its machine code (e.g. SERVICE_DISABLED).
        code = f" ({error_reason})" if error_reason else ""
        super().__init__(f"Google API error {status}{code}: {reason}")
        self.status = status
        self.reason = reason
        self.error_reason = error_reason
        # The response headers, so a 429's Retry-After survives to the retry logic.
        self.headers = headers

    @property
    def retry_after(self) -> float | None:
        """Seconds Google asked us to wait (Retry-After), when it sent a usable one."""
        if self.headers is None:
            return None
        try:
            return float(self.headers.get("Retry-After"))
        except (TypeError, ValueError):
            return None


class GooglePermissionError(StoragePermissionError):
    """Raised when the user's Google grant is missing, revoked or lacks the Drive scope."""

    def __init__(self, message: str = ""):
        super().__init__(message, provider=GOOGLE_SHEETS_PROVIDER)
