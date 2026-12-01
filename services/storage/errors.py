class StorageWriteError(Exception):
    """Raised when the user's storage backend rejects a write."""


class StorageNotReadyError(Exception):
    """Raised when the user's storage can't be used yet (see storage_status)."""

    def __init__(self, status: str):
        super().__init__(f"Storage is not ready: {status}")
        self.status = status


class RecordNotFoundError(Exception):
    """Raised when no record carries the requested record ID."""


class StorageRateLimitedError(Exception):
    """Raised when the storage backend rate-limits a call (429); the client waits `retry_after`."""

    def __init__(self, retry_after: float | None = None, message: str = "Storage rate limited"):
        super().__init__(message)
        # Seconds the client should wait before trying again, when known.
        self.retry_after = retry_after


class StoragePermissionError(Exception):
    """The user's grant for a storage provider is missing or revoked: they must reconnect it."""

    def __init__(self, message: str = "", provider: str = ""):
        super().__init__(message)
        # "google_sheets" | "notion": the provider the frontend sends the user back to.
        self.provider = provider


class StorageReadError(Exception):
    """A read (or a token refresh) failed on a 5xx, a timeout or the network. Nothing was written."""


class StorageWriteUncertainError(Exception):
    """A write failed on a 5xx, a timeout or the network: it may still have landed."""


class StorageSchemaBrokenError(Exception):
    """A required column/property of the user's storage is gone; offer Repair (409 schema_broken)."""

    def __init__(self, missing: list[str]):
        super().__init__(f"Storage is missing required fields: {', '.join(missing)}")
        self.missing = missing


class StorageIsDefaultError(Exception):
    """The provider can't be disconnected while new entries go to it (409 storage_is_default)."""

    def __init__(self, provider: str):
        super().__init__(f"{provider} is the default storage; switch the default first")
        self.provider = provider


# BatchResult.error for an item whose write got no clear answer (timeout, 5xx):
# it may have landed, so its claim is kept pending instead of released.
WRITE_UNCERTAIN = "write_uncertain"
