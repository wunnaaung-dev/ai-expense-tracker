CURRENCIES = ("THB", "MMK", "USD")

# Records written before currencies existed are THB; also the initial users.default_currency.
DEFAULT_CURRENCY = "THB"

# A new user's default_currency from the device time zone the login start sends (never stored).
CURRENCY_BY_TIMEZONE = {
    "Asia/Yangon": "MMK",
    "Asia/Rangoon": "MMK",  # legacy alias some devices still report
    "Asia/Bangkok": "THB",
}


def currency_for_timezone(tz: str | None) -> str:
    return CURRENCY_BY_TIMEZONE.get(tz or "", DEFAULT_CURRENCY)
