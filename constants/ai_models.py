GEMINI_MODEL_FOR_OCR = "gemini-3.6-flash"

GEMINI_FALLBACK_MODEL = "gemini-3.5-flash-lite"


GEMINI_THINKING_LEVELS = {
    GEMINI_MODEL_FOR_OCR: ("minimal", "low", "medium", "high"),
    GEMINI_FALLBACK_MODEL: ("minimal", "low", "medium", "high"),
}

GEMINI_THINKING_LEVEL_ORDER = ("minimal", "low", "medium", "high")


def thinking_level_for(model: str, level: str) -> str:
    """`level` as the closest one `model` supports.

    Settings only allows the four documented levels, but a model that rejects
    one must never see it: the API would answer 400, and a client error is not
    retried, so the whole extraction would fail for a reason that is ours.
    """
    supported = GEMINI_THINKING_LEVELS.get(model, GEMINI_THINKING_LEVEL_ORDER)
    if level in supported:
        return level
    if level not in GEMINI_THINKING_LEVEL_ORDER:
        return supported[0]  # unknown level: the model's least thinking
    wanted = GEMINI_THINKING_LEVEL_ORDER.index(level)
    return min(
        supported,
        key=lambda candidate: abs(GEMINI_THINKING_LEVEL_ORDER.index(candidate) - wanted),
    )


__all__ = [
    "GEMINI_MODEL_FOR_OCR",
    "GEMINI_FALLBACK_MODEL",
    "GEMINI_THINKING_LEVELS",
    "GEMINI_THINKING_LEVEL_ORDER",
    "thinking_level_for",
]
