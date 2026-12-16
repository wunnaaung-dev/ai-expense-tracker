from typing import Literal

# One "read" is one Gemini extraction of a text, one slip photo or one recording.
AiReadKind = Literal["text", "slip", "voice"]
AI_READ_KINDS = ("text", "slip", "voice")

# The lifetime free trial on the app's Gemini key, per user. It never resets.
TRIAL_LIMITS = {"text": 10, "slip": 10, "voice": 3}

# Live Gemini reads per demo session (also bounded per IP per Bangkok day).
DEMO_AI_LIMITS = {"text": 3, "slip": 2, "voice": 1}

KEY_STATUS_ACTIVE = "active"
KEY_STATUS_INVALID = "invalid"
