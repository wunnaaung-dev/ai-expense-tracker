"""Realistic sample ledger seeded into each new demo sandbox.

All dates are anchored relative to `core.clock.today()` (Bangkok time) so the
Dashboard's 7-day spending flow, current/previous period comparisons, Insights
highlights, and 3-month report are always populated regardless of visit date.
"""
import uuid
from datetime import timedelta
from typing import List, Tuple

from core import clock
from schemas.expense import Currency, EntryType, ExpenseData, ExpenseSource, PaymentChannel

# (days_ago, type, amount_thb, amount_mmk, category, description, payment_channel, source)
_PRIMARY_TEMPLATE: List[Tuple[int, EntryType, float, float, str, str, PaymentChannel, ExpenseSource]] = [
    # --- Last 7 days (populates Dashboard 7-day spending flow & current week) ---
    (0, "expense", 65.0, 4500.0, "Food", "Iced latte at neighborhood cafe", "Bank", "slip"),
    (0, "expense", 95.0, 6500.0, "Food", "Pad kra pao & Thai tea lunch", "Cash", "text"),
    (1, "expense", 47.0, 5000.0, "Transportation", "Morning BTS / Grab commute", "Bank", "voice"),
    (1, "expense", 340.0, 24000.0, "Food", "Dinner with friends", "Bank", "slip"),
    (2, "expense", 1290.0, 95000.0, "Shopping", "Running shoes & socks", "Bank", "slip"),
    (2, "expense", 180.0, 12000.0, "Food", "Grocery fruit & snacks", "Cash", "text"),
    (3, "expense", 590.0, 42000.0, "Utilities", "Home fiber internet bill", "Bank", "slip"),
    (4, "expense", 260.0, 18000.0, "Entertainment", "Cinema tickets & popcorn", "Bank", "text"),
    (5, "expense", 120.0, 8500.0, "Transportation", "Airport rail & taxi", "Cash", "voice"),
    (5, "income", 4500.0, 320000.0, "Freelance", "Landing page UI milestone", "Bank", "manual"),
    (6, "expense", 420.0, 29000.0, "Health", "Pharmacy vitamins & clinic", "Bank", "slip"),

    # --- Days 7..13 (prior 7-day baseline for spending_flow change_pct) ---
    (7, "expense", 145.0, 9500.0, "Food", "Ramen bowl lunch", "Bank", "slip"),
    (8, "expense", 85.0, 6000.0, "Transportation", "Grab bike to coworking", "Bank", "text"),
    (9, "expense", 780.0, 56000.0, "Shopping", "USB-C hub & desk lamp", "Bank", "slip"),
    (10, "expense", 210.0, 15000.0, "Food", "Weekend brunch", "Cash", "voice"),
    (11, "expense", 450.0, 32000.0, "Utilities", "Mobile postpaid plan", "Bank", "manual"),
    (12, "expense", 190.0, 13500.0, "Entertainment", "Streaming & music bundle", "Bank", "manual"),
    (13, "expense", 310.0, 22000.0, "Food", "Supermarket weekly restock", "Bank", "slip"),

    # --- Rest of current ~30 days ---
    (15, "income", 38000.0, 2600000.0, "Salary", "Monthly salary", "Bank", "manual"),
    (16, "expense", 5000.0, 350000.0, "Saving", "Monthly emergency fund transfer", "Bank", "manual"),
    (18, "expense", 1650.0, 118000.0, "Utilities", "Electricity & water bill", "Bank", "slip"),
    (20, "expense", 480.0, 34000.0, "Food", "Hotpot dinner", "Bank", "slip"),
    (22, "expense", 350.0, 25000.0, "Health", "Gym monthly pass", "Bank", "manual"),
    (24, "expense", 220.0, 16000.0, "Transportation", "Fuel & toll top-up", "Cash", "text"),
    (26, "income", 620.0, 45000.0, "Refund", "Online order cashback refund", "Bank", "manual"),
    (28, "expense", 640.0, 46000.0, "Shopping", "Household essentials", "Bank", "slip"),

    # --- Previous month (~32..58 days ago, fuels MoM highlights & monthly report) ---
    (33, "expense", 390.0, 28000.0, "Food", "Team lunch", "Bank", "slip"),
    (36, "expense", 520.0, 38000.0, "Transportation", "Intercity van & taxi", "Cash", "text"),
    (40, "expense", 1580.0, 112000.0, "Utilities", "Electricity & internet bills", "Bank", "slip"),
    (43, "expense", 920.0, 65000.0, "Entertainment", "Concert ticket", "Bank", "slip"),
    (45, "income", 38000.0, 2600000.0, "Salary", "Monthly salary", "Bank", "manual"),
    (46, "expense", 5000.0, 350000.0, "Saving", "Monthly emergency fund transfer", "Bank", "manual"),
    (49, "expense", 740.0, 52000.0, "Food", "Weekly groceries & coffee beans", "Bank", "slip"),
    (52, "expense", 490.0, 35000.0, "Shopping", "Books & stationery", "Cash", "text"),
    (55, "income", 3200.0, 230000.0, "Freelance", "Logo refresh project", "Bank", "manual"),

    # --- Two months ago (~62..74 days ago, fills 3-month Insights trend) ---
    (63, "expense", 1490.0, 105000.0, "Utilities", "Electricity & fiber bills", "Bank", "slip"),
    (66, "expense", 680.0, 48000.0, "Food", "Groceries & dining", "Bank", "text"),
    (69, "expense", 410.0, 29000.0, "Transportation", "Commute & Grab rides", "Cash", "voice"),
    (72, "income", 36000.0, 2500000.0, "Salary", "Monthly salary", "Bank", "manual"),
    (74, "expense", 4500.0, 320000.0, "Saving", "Monthly emergency fund transfer", "Bank", "manual"),
]

# Secondary-currency entries so currency filters & multi-currency summary donut have data.
# (days_ago, type, currency, amount, category, description, payment_channel, source)
_USD_ENTRIES: List[Tuple[int, EntryType, Currency, float, str, str, PaymentChannel, ExpenseSource]] = [
    (3, "expense", "USD", 19.99, "Utilities", "Cloud hosting subscription", "Bank", "manual"),
    (11, "expense", "USD", 12.50, "Entertainment", "Indie game purchase", "Bank", "slip"),
    (19, "income", "USD", 350.00, "Freelance", "Remote consulting invoice", "Bank", "manual"),
    (41, "expense", "USD", 20.00, "Utilities", "Domain renewal", "Bank", "manual"),
]

_ALT_CURRENCY_ENTRIES: dict[Currency, List[Tuple[int, EntryType, Currency, float, str, str, PaymentChannel, ExpenseSource]]] = {
    # When primary is THB, add a couple of MMK entries; when MMK, add a couple of THB entries.
    "THB": [
        (4, "expense", "MMK", 15000.0, "Food", "Tea shop & mohinga treat", "Cash", "text"),
        (17, "expense", "MMK", 45000.0, "Shopping", "Gift parcel sent home", "Bank", "slip"),
    ],
    "MMK": [
        (4, "expense", "THB", 240.0, "Food", "Bangkok street food dinner", "Cash", "text"),
        (17, "expense", "THB", 890.0, "Shopping", "Duty-free skincare", "Bank", "slip"),
    ],
}


def build_seed_records(primary_currency: Currency) -> List[ExpenseData]:
    """Build a fresh seeded ledger for one demo session, relative to today (Bangkok)."""
    today = clock.today()
    records: List[ExpenseData] = []
    use_mmk = primary_currency == "MMK"

    for days_ago, entry_type, amount_thb, amount_mmk, category, description, channel, source in _PRIMARY_TEMPLATE:
        amount = amount_mmk if use_mmk else amount_thb
        records.append(
            ExpenseData(
                id=str(uuid.uuid4()),
                date=today - timedelta(days=days_ago),
                amount=amount,
                description=description,
                category=category,
                type=entry_type,
                payment_channel=channel,
                source=source,
                currency=primary_currency,
            )
        )

    extras = list(_USD_ENTRIES) + list(_ALT_CURRENCY_ENTRIES.get(primary_currency, []))
    for days_ago, entry_type, currency, amount, category, description, channel, source in extras:
        records.append(
            ExpenseData(
                id=str(uuid.uuid4()),
                date=today - timedelta(days=days_ago),
                amount=amount,
                description=description,
                category=category,
                type=entry_type,
                payment_channel=channel,
                source=source,
                currency=currency,
            )
        )

    return records
