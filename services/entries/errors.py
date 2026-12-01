class DuplicateEntryError(Exception):
    """Raised when a slip is saved that was already saved (e.g. from another tab)."""


class FileTooLargeError(Exception):
    """An uploaded slip photo or voice recording is over its limit (413 file_too_large)."""

    def __init__(self, max_bytes: int, filename: str):
        super().__init__(f"{filename} is larger than the {max_bytes} byte limit")
        self.max_bytes = max_bytes
        self.filename = filename


class TextTooLongError(Exception):
    """The text sent for mode=text is over its limit (422 text_too_long)."""

    def __init__(self, limit: int):
        super().__init__(f"text is longer than {limit} characters")
        self.max = limit


class AudioTooLongError(Exception):
    """A voice recording is longer than its limit, or its length wasn't sent (422 audio_too_long)."""

    def __init__(self, max_seconds: int):
        super().__init__(f"recording is longer than {max_seconds} seconds")
        self.max_seconds = max_seconds
