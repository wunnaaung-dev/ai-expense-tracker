from typing import Literal

# One "read" is one Gemini extraction of a text, one slip photo or one recording.
AiReadKind = Literal["text", "slip", "voice"]
AI_READ_KINDS = ("text", "slip", "voice")

# The lifetime free trial on the app's Gemini key, per user. It never resets.
TRIAL_LIMITS = {"text": 10, "slip": 10, "voice": 3}

KEY_STATUS_ACTIVE = "active"
KEY_STATUS_INVALID = "invalid"
