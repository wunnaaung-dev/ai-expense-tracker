"""Keep Gemini API keys out of logs and error bodies.

Gemini SDK errors can echo the request URL, which may carry `key=...`.
"""
import logging
import re

_API_KEY = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")
_KEY_PARAM = re.compile(r"([?&]key=)[^&\s\"']+", re.IGNORECASE)

REDACTED = "[REDACTED]"


def redact(text: str) -> str:
    text = _API_KEY.sub(REDACTED, text)
    return _KEY_PARAM.sub(lambda match: match.group(1) + REDACTED, text)


class RedactingFilter(logging.Filter):
    """Redacts the formatted message and traceback of every record it sees.

    Attach it to handlers, not loggers: a logger's filters skip records that
    propagate up from child loggers.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        record.msg = redact(message)
        record.args = None
        if record.exc_info:
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact(record.exc_text)
        return True


def install_redaction() -> None:
    """Add the filter to the root and uvicorn handlers (once each)."""
    for name in (None, "uvicorn", "uvicorn.error", "uvicorn.access"):
        for handler in logging.getLogger(name).handlers:
            if not any(isinstance(f, RedactingFilter) for f in handler.filters):
                handler.addFilter(RedactingFilter())
