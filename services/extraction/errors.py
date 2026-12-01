from typing import Optional


class ExtractionUnavailableError(Exception):
    """Raised when the AI provider rejects or can't serve an extraction request."""

    def __init__(
        self,
        message: str,
        retryable: bool,
        status_code: Optional[int] = None,
        reason: Optional[str] = None,
        retry_after: Optional[int] = None,
    ):
        super().__init__(message)
        self.retryable = retryable
        # Gemini's HTTP code and error reason/status (e.g. API_KEY_INVALID), when it gave
        # one: AiReads uses them to tell a bad user key from a busy one.
        self.status_code = status_code
        self.reason = reason
        self.retry_after = retry_after



class AiQuotaExceededError(Exception):
    """The user's daily Gemini calls are used up (429 ai_quota_exceeded)."""

    def __init__(self, limit: int, resets_at):
        super().__init__(f"Daily AI limit of {limit} calls reached")
        self.limit = limit
        self.resets_at = resets_at  # aware datetime: the next Bangkok midnight


# --- AI reads: free trial and the user's own Gemini key --------------------------------


class TrialExhaustedError(Exception):
    """No free reads of this kind left and no own key (402 trial_exhausted)."""

    def __init__(self, kind: str, remaining: dict[str, int]):
        super().__init__(f"No free {kind} reads left")
        self.kind = kind
        self.remaining = remaining


class TrialPausedError(Exception):
    """The app key's daily trial cap across all users is used up (503 trial_paused)."""


class AiKeyInvalidError(Exception):
    """The user's Gemini key was rejected by Google; never falls back to the trial (409)."""


class AiKeyRateLimitedError(Exception):
    """Google rate-limited the user's own key (429 user_key_rate_limited)."""

    def __init__(self, retry_after: Optional[int] = None):
        super().__init__("Your Gemini key is rate-limited")
        self.retry_after = retry_after


class ConsentRequiredError(Exception):
    """PUT /ai/key without `consent: true` (422 consent_required)."""


class AiKeyFormatError(Exception):
    """The pasted key doesn't look like a Gemini key (422 invalid_key_format)."""


class AiKeyRejectedError(Exception):
    """Google refused the pasted key; nothing was stored (422 key_rejected)."""


class AiKeyCheckUnavailableError(Exception):
    """Google couldn't be asked about the key (timeout/5xx); nothing was stored (503)."""
