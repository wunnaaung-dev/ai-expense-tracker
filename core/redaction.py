"""Keep Gemini API keys out of logs and error bodies.

Gemini SDK errors can echo the request URL, which may carry `key=...`.
"""
import logging
import re

# Legacy "AIza…" keys and the newer AI Studio "AQ.…" auth keys.
_API_KEY = re.compile(r"AIza[0-9A-Za-z_\-]{20,}|\bAQ\.[0-9A-Za-z_\-.]{20,}")
_KEY_PARAM = re.compile(r"([?&]key=)[^&\s\"']+", re.IGNORECASE)

REDACTED = "[REDACTED]"


def redact(text: str) -> str:
    text = _API_KEY.sub(REDACTED, text)
    return _KEY_PARAM.sub(lambda match: match.group(1) + REDACTED, text)


def _redact_arg(arg):
    """Redact one log arg, keeping its type unless it actually carried a key."""
    if arg is None or isinstance(arg, (bool, int, float)):
        return arg
    if isinstance(arg, str):
        return redact(arg)
    try:
        text = str(arg)
    except Exception:
        return arg
    cleaned = redact(text)
    return cleaned if cleaned != text else arg


class RedactingFilter(logging.Filter):
    """Redacts the formatted message and traceback of every record it sees.

    Attach it to handlers, not loggers: a logger's filters skip records that
    propagate up from child loggers.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        # Redact msg and args in place, never collapse args: uvicorn's AccessFormatter
        # unpacks record.args as a 5-tuple and crashes on None.
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_arg(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: _redact_arg(value) for key, value in record.args.items()}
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
