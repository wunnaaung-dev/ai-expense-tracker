"""Column and value mapping: synonym dictionaries and per-cell resolution.

Everything here is pure — the AI calls happen in `import_service`, which
passes their results back in as plain dicts. Headers and cell values are
compared in the normalized form `normalize()` produces (lowercase, punctuation
dropped, spaces collapsed), so "Transaction-Date" and "transaction date" match
and Burmese/Thai text passes through untouched.
"""
import re
from typing import Dict, Iterable, List, Optional, Tuple

from constants.categories import CATEGORIES_BY_TYPE
from constants.currencies import CURRENCIES
from constants.payment_channels import PAYMENT_CHANNELS
from schemas.expense import EntryType
from schemas.imports import ImportField, ImportHeader, MappingSource
from services.importer.errors import ImportInvalidMappingError

# --- normalization ---------------------------------------------------------------

_PUNCTUATION = re.compile(r"[^\w]+", re.UNICODE)


def normalize(value) -> str:
    """Lowercase, drop punctuation, collapse spaces: the key every rule is written in."""
    text = "" if value is None else str(value)
    return " ".join(_PUNCTUATION.sub(" ", text.lower()).split())


# --- header synonyms (section 5.1) -----------------------------------------------

_SYNONYM_WORDS: Dict[ImportField, Tuple[str, ...]] = {
    "date": (
        "date", "day", "transaction date", "transaction day", "purchase date", "posted date",
        "ရက်စွဲ", "ရက်", "နေ့စွဲ", "วันที่", "วัน",
    ),
    "amount": (
        "amount", "price", "cost", "total", "total amount", "grand total", "value", "paid",
        "ငွေ", "ပမာဏ", "ငွေပမာဏ", "ကျသင့်ငွေ", "จำนวนเงิน", "ราคา", "ยอด", "ยอดเงิน",
    ),
    "description": (
        "description", "note", "notes", "item", "item name", "details", "detail", "memo",
        "remark", "merchant", "shop",
        "အကြောင်းအရာ", "မှတ်ချက်", "ပစ္စည်း", "รายการ", "รายละเอียด", "หมายเหตุ",
    ),
    "category": (
        "category", "type of expense", "group", "class",
        "အမျိုးအစား", "หมวด", "หมวดหมู่", "ประเภทค่าใช้จ่าย",
    ),
    "type": ("type", "in/out", "income/expense", "ဝင်/ထွက်", "ประเภท"),
    "currency": ("currency", "ငွေကြေး", "สกุลเงิน"),
    "payment_channel": (
        "payment", "payment method", "payment type", "channel", "paid by", "paid with",
        "method", "pay by",
        "ငွေပေးချေမှု", "ช่องทาง", "ช่องทางชำระ", "วิธีชำระ",
    ),
}

# Normalized header -> field, in declaration order, so a word appearing under
# two fields resolves to the first.
HEADER_FIELD: Dict[str, ImportField] = {}
for _field, _words in _SYNONYM_WORDS.items():
    for _word in _words:
        HEADER_FIELD.setdefault(normalize(_word), _field)


def field_for_header(cell) -> Optional[ImportField]:
    """Which field a header cell names, or None when nothing recognizes it."""
    if cell is None:
        return None
    return HEADER_FIELD.get(normalize(cell))


# --- value words -------------------------------------------------------------------

EXPENSE_TYPE_WORDS = {
    normalize(w)
    for w in ("expense", "expenses", "out", "spent", "spending", "debit", "expenditure",
              "ထွက်", "အထွက်", "ရာ", "จ่าย", "รายจ่าย", "ค่าใช้จ่าย")
}
INCOME_TYPE_WORDS = {
    normalize(w)
    for w in ("income", "incomes", "in", "earned", "credit", "received",
              "ဝင်", "အဝင်", "ရ", "รับ", "รายรับ", "รายได้")
}

CHANNEL_CASH = {normalize(w) for w in ("cash", "notes", "ငွေသား", "เงินสด")}
CHANNEL_BANK = {
    normalize(w)
    for w in (
        "bank", "transfer", "card", "credit card", "debit card", "online transfer",
        "kbank", "scb", "bbl", "ktb", "kbz", "aya", "cb", "kpay", "kbzpay", "wave",
        "wavepay", "promptpay", "true money", "truemoney",
        "โอน", "โอนเงิน", "บัตร", "บัตรเครดิต", "บัตรเดบิต", "ဘဏ်",
        "ငွေလွှဲ", "ဘဏ်လဲ", "ငွေပေးချေမှု",
    )
}

# Category synonyms, EN/MY/TH. Checked only after the allowed-list exact match,
# and the winner still has to be in CATEGORIES_BY_TYPE[entry_type] (so "salary"
# on an expense row falls through to General instead of failing validation).
CATEGORY_SYNONYMS: Dict[str, str] = {}
_CATEGORY_SYNONYM_WORDS: Dict[str, str] = {
    # Food
    "Food": ("food", "meal", "lunch", "dinner", "breakfast", "brunch", "restaurant",
             "cafe", "coffee", "snack", "drink", "drinks", "groceries", "grocery",
             "food court", "takeaway",
             "အစား", "အစားအစာ", "စားသောက်", "စားသောက်ဆိုင်", "ဟင်း", "ညစာ",
             "နေ့လယ်စာ", "မနက်စာ", "ကော်ဖီ", "အအေး",
             "อาหาร", "ข้าว", "มื้อ", "มื้อกลางวัน", "มื้อเย็น", "อาหารเช้า", "กาแฟ",
             "เครื่องดื่ม", "ของกิน", "ของชำ"),
    # Transportation
    "Transportation": ("transport", "transportation", "taxi", "grab", "bts", "mrt", "train",
                       "bus", "subway", "metro", "fuel", "gas", "petrol", "parking", "toll",
                       "motorcycle", "boat", "flight", "fare",
                       "ကား", "ဘတ်စ်ကား", "သယ်ယူပို့ဆောင်ရေး", "စီး", "လမ်းခရီး",
                       "รถ", "รถยนต์", "รถเมล์", "แท็กซี่", "มอเตอร์ไซค์", "รถไฟ", "รถไฟฟ้า",
                       "เติมน้ำมัน", "น้ำมัน", "ค่าเดินทาง", "ค่ารถ", "ขนส่ง"),
    # Utilities
    "Utilities": ("utilities", "utility", "electricity", "electric", "water bill",
                  "internet", "phone bill", "mobile", "broadband",
                  "မီး", "ဖုန်း", "အင်တာနက်",
                  "ค่าน้ำ", "ค่าไฟ", "ค่าไฟฟ้า", "ค่าโทรศัพท์", "อินเทอร์เน็ต"),
    # Shopping
    "Shopping": ("shopping", "clothes", "clothing", "shoes", "shoe", "bag", "cosmetics",
                 "lazada", "shopee", "amazon",
                 "ဈေးဝယ်", "အဝတ်", "ဖိနပ်",
                 "เสื้อผ้า", "ช้อปปิ้ง", "กระเป๋า", "เครื่องสำอาง"),
    # Entertainment
    "Entertainment": ("entertainment", "movie", "movies", "game", "games", "music",
                      "concert", "netflix", "spotify",
                      "ရုပ်ရှင်", "ဂိမ်း", "ဖျော်ဖြေ", "ရှိုး",
                      "หนัง", "เกม", "ภาพยนตร์", "คอนเสิร์ต"),
    # Health
    "Health": ("health", "medical", "medicine", "doctor", "hospital", "pharmacy", "clinic",
               "gym", "dentist",
               "ကျန်းမာရေး", "ဆေး", "ဆေးခန်း", "ဆေးရုံ",
               "สุขภาพ", "ยา", "โรงพยาบาล", "คลินิก", "ฟิตเนส"),
    # Saving / investment
    "Saving": ("saving", "savings", "deposit", "စုဆောင်း", "ออมทรัพย์", "ฝากเงิน"),
    "Investment": ("investment", "investments", "stock", "stocks", "crypto",
                   "ရင်းနှီးမြှုပ်နှံမှု", "ရင်းနှီး", "การลงทุน", "หุ้น"),
    # Income-side
    "Salary": ("salary", "wages", "wage", "payslip", "လစာ", "လစာငွေ", "เงินเดือน"),
    "Freelance": ("freelance", "freelancing", "အလွတ်တန်း"),
    "Business": ("business", "sales", "စီးပွားရေး", "ธุรกิจ"),
    "Gift": ("gift", "present", "လက်ဆောင်", "ของขวัญ"),
    "Refund": ("refund", "refunds", "ပြန်အမ်း", "คืนเงิน"),
}
CATEGORY_SYNONYMS = {
    normalize(word): category
    for category, words in _CATEGORY_SYNONYM_WORDS.items()
    for word in words
}


# --- resolution ---------------------------------------------------------------------

def resolve_type(raw, user_map: Dict[str, str]) -> Optional[EntryType]:
    """expense/income from a cell, or None when nothing recognizes it (spec5.2)."""
    key = normalize(raw)
    if not key:
        return None
    override = user_map.get(key)
    if override in ("expense", "income"):
        return override
    if key in EXPENSE_TYPE_WORDS:
        return "expense"
    if key in INCOME_TYPE_WORDS:
        return "income"
    return None


def looks_like_type_column(samples: Iterable[str]) -> bool:
    """A `type` header only maps when its values look like expense/income words."""
    return any(resolve_type(sample, {}) is not None for sample in samples)


def resolve_channel(raw, user_map: Dict[str, str]) -> Optional[str]:
    """Cash/Bank from a cell; None when the value is unrecognized (caller warns)."""
    key = normalize(raw)
    if not key:
        return None
    override = user_map.get(key)
    if override in PAYMENT_CHANNELS:
        return override
    if key in CHANNEL_CASH:
        return "Cash"
    if key in CHANNEL_BANK:
        return "Bank"
    return None


def match_category(raw, entry_type: EntryType, user_map: Dict[str, str]) -> Optional[str]:
    """The category from the local rules alone: user override -> exact -> synonym.

    None means "ask the AI" (an empty cell means "use the default" and never
    reaches here). Every candidate must be allowed for `entry_type`, so a value
    that only fits the other type falls through instead of failing validation.
    """
    key = normalize(raw)
    if not key:
        return None
    allowed = CATEGORIES_BY_TYPE[entry_type]
    exact = next(
        (c for c in allowed if c.casefold() == str(raw).strip().casefold()),
        None,
    )
    for candidate in (user_map.get(key), exact, CATEGORY_SYNONYMS.get(key)):
        if candidate in allowed:
            return candidate
    return None


def _word(token: str) -> re.Pattern:
    """A latin token bounded by non-letters, so "ks" matches "5000ks" but not "cookies"."""
    return re.compile(rf"(?<![a-z]){re.escape(token)}(?![a-z])")


# Checked in order: a cell carrying several signals takes the first match
# (e.g. "$100k" is USD, not MMK). Symbols/Thai/Burmese match as substrings,
# latin words with letter boundaries so "ks" hits "5000ks" but not "cookies".
_CURRENCY_SIGNALS: Tuple[Tuple[str, Tuple[re.Pattern, ...]], ...] = (
    ("THB", (_word("thb"), _word("baht"), re.compile("฿|บาท"))),
    ("USD", (_word("usd"), _word("dollar"), re.compile(r"\$"))),
    ("MMK", (_word("mmk"), _word("kyat"), _word("ks"), _word("k"),
             re.compile("ကျပ်"))),
)


def detect_currency(text) -> Optional[str]:
    """A currency signal inside a cell (symbol, suffix or word), on the raw text."""
    if text is None:
        return None
    lowered = str(text).lower()
    for currency, patterns in _CURRENCY_SIGNALS:
        if any(pattern.search(lowered) for pattern in patterns):
            return currency
    return None


def resolve_currency(column_raw, amount_signal: Optional[str], user_map: Dict[str, str],
                     default: str) -> str:
    """Currency column override -> column signal -> amount-cell signal -> user default."""
    key = normalize(column_raw)
    override = user_map.get(key) if key else None
    if override in CURRENCIES:
        return override
    if column_raw is not None and str(column_raw).strip():
        found = detect_currency(column_raw)
        if found:
            return found
    if amount_signal in CURRENCIES:
        return amount_signal
    return default


# --- column auto-mapping (section 5) -------------------------------------------------

def map_columns(headers: List[ImportHeader], mapping) -> Tuple[Dict[ImportField, Optional[int]],
                                                               Dict[ImportField, MappingSource],
                                                               List[ImportField]]:
    """User overrides, then synonyms, for every field the user didn't set.

    Returns (columns, mapping_source, fields still missing that the AI should
    be asked about: the required date/amount plus description).
    """
    width = len(headers)
    for field, index in mapping.columns.items():
        if index is not None and not (0 <= index < width):
            raise ImportInvalidMappingError(
                f"{field} maps to column {index}, but the file has {width} columns"
            )

    columns: Dict[ImportField, Optional[int]] = {}
    sources: Dict[ImportField, MappingSource] = {field: "none" for field in _SYNONYM_WORDS}
    claimed: set = set()

    for field, index in mapping.columns.items():  # the user always wins
        if index is not None:
            columns[field] = index
            sources[field] = "user"
            claimed.add(index)

    for field in _SYNONYM_WORDS:  # declaration order; a claimed column is never reused
        if field in columns or field in mapping.columns:
            # A field the user mentioned is theirs: an explicit null means "not
            # mapped", which must stop the synonyms from mapping it anyway.
            continue
        for header in headers:
            if header.index in claimed or field_for_header(header.name) != field:
                continue
            if field == "type" and not looks_like_type_column(header.samples):
                continue  # a "Type" header whose values aren't expense/income words
            columns[field] = header.index
            sources[field] = "synonym"
            claimed.add(header.index)
            break

    # Fields the user never mentioned that still have no column.
    ai_missing = [
        field for field in ("date", "amount", "description")
        if field not in mapping.columns and field not in columns
    ]
    return columns, sources, ai_missing
