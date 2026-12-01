class ExtractionUnavailableError(Exception):
    """Raised when the AI provider rejects or can't serve an extraction request."""

    def __init__(self, message: str, retryable: bool):
        super().__init__(message)
        self.retryable = retryable



class AiQuotaExceededError(Exception):
    """The user's daily Gemini calls are used up (429 ai_quota_exceeded)."""

    def __init__(self, limit: int, resets_at):
        super().__init__(f"Daily AI limit of {limit} calls reached")
        self.limit = limit
        self.resets_at = resets_at  # aware datetime: the next Bangkok midnight
