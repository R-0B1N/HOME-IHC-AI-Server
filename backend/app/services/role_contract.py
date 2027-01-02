"""
Role, price, and handover contract for customer turns.

A shop price or availability question is buyer interest, or ambiguous when
buy versus rent was not chosen. It does not become a seller because a photo
arrived, a classifier said so, or the reply model talked like one.

Seller evidence is an explicit owner offer, a first-person sell statement,
or the customer's own title document. A price the customer asks about is
not their asking price and not their budget.
"""

import re
from typing import Any, Dict, List, Optional

TOWNS = (
    "bentong",
    "raub",
    "karak",
    "temerloh",
    "mentakab",
    "kuantan",
    "bukit tinggi",
    "janda baik",
    "cheroh",
    "tras",
    "lanchang",
    "maran",
    "triang",
    "kota bharu",
    "kuala lipis",
    "jerantut",
)

TYPE_WORDS = (
    ("shop lot", "Shop"),
    ("shophouse", "Shop"),
    ("shop-house", "Shop"),
    ("shop", "Shop"),
    ("kedai", "Shop"),
    ("店面", "Shop"),
    ("铺位", "Shop"),
    ("酒楼", "Commercial"),
    ("residence", "Residence"),
    ("residential", "Residential"),
    ("house", "House"),
    ("rumah", "House"),
    ("land", "Land"),
    ("tanah", "Land"),
    ("土地", "Land"),
    ("房子", "House"),
    ("房屋", "House"),
    ("店", "Shop"),
    ("地", "Land"),
    ("factory", "Factory"),
    ("warehouse", "Industrial"),
    ("durian", "Agricultural"),
    ("orchard", "Agricultural"),
)

PLACEHOLDER_VALUES = {
    "",
    "property inquiry",
    "to be advised",
    "pahang (to be advised)",
    "not specified",
    "general inquiry",
    "n/a",
    "none",
    "null",
    "unknown",
    "to be discussed in meeting",
    "commercial / residential / land",
}

# Listing questions. These are about someone else's property.
_LISTING_QUESTION = re.compile(
    r"("
    r"\bis it (?:still )?available\b"
    r"|\bstill available\b"
    r"|\bhow much\b"
    r"|\bwhat(?:'s| is) the (?:price|rent)\b"
    r"|\bis it for (?:rent|sale)\b"
    r"|\bis (?:the |this |that |it )?(?:house|property|land|unit|home)\b.{0,40}\bfor sale\b"
    r"|\bfor rent\s*\?"
    r"|\bfor sale\s*\?"
    r"|\bberapa\b"
    r"|多少"
    r"|租金"
    r"|还在"
    r"|出售吗"
    r"|有卖吗"
    r"|卖吗"
    r")",
    re.IGNORECASE,
)

_EXPLICIT_SELLER = re.compile(
    r"("
    r"\bi (?:want|wish|would like|wanna|'m going) to sell\b"
    r"|\bi(?:'m| am) selling\b"
    r"|\bi am (?:a |the )?(?:seller|owner)\b"
    r"|\bi(?:'m| am) (?:a |the )?(?:seller|owner)\b"
    r"|\bthis is my (?:land|property|house|shop|lot)\b"
    r"|\bmy (?:own )?(?:land|property|house|shop|lot)\b"
    r"|\bi have land\b"
    r"|\bi have (?:a |the |1 |one )?(?:\d+\s+)?residence\b"
    r"|\bsend u the piece of land\b"
    r"|\bnak jual\b"
    r"|\bsaya (?:nak |hendak )?jual\b"
    r"|放盘"
    r"|想卖"
    r"|要卖"
    r"|我要卖"
    r"|我有一间"
    r"|酒楼出售"
    r"|委托出售"
    r")",
    re.IGNORECASE,
)

_EXPLICIT_BUY = re.compile(
    r"("
    r"\bi (?:want|wish|would like|wanna) to buy\b"
    r"|\bi(?:'m| am) buying\b"
    r"|\bto buy\b"
    r"|\bnak beli\b"
    r"|\bmahu beli\b"
    r"|\bmembeli\b"
    r"|\bbeli\b"
    r"|\bsaya (?:nak |hendak )?beli\b"
    r"|想买"
    r"|要买"
    r"|我要买"
    r"|购买"
    r"|买"
    r")",
    re.IGNORECASE,
)

_EXPLICIT_LANDLORD = re.compile(
    r"("
    r"\b(?:rent|lease) out\b"
    r"|\bto let (?:my|our|the)\b"
    r"|\bsewakan\b"
    r"|\bnak sewa(?:kan)? keluar\b"
    r"|\b(?:rumah|rumah saya|saya punya|milik saya)\b.{0,40}\b(?:untuk )?disewakan\b"
    r"|\brumah saya\b.{0,30}(?:\b(?:nak|untuk)\s+)?(?:disewa(?:kan)?|sewa)\b"
    r"|\bsaya ada\b.{0,24}\b(?:rumah|kedai|hartanah)\b.{0,24}(?:\b(?:nak|untuk)\s+)?(?:disewa(?:kan)?|sewa)\b"
    r"|\b(?:saya punya|milik saya)\b.{0,40}\b(?:untuk )?disewa(?:kan)?\b"
    r"|(?:我有|我的|我家).{0,12}(?:店屋|店面|公寓|单位|房子|房|屋|店|地).{0,12}(?:出租|租出去|招租)"
    r"|租出去"
    r"|招租"
    r"|出租我"
    r"|我要出租"
    r")",
    re.IGNORECASE,
)

_OWNER_RENT_STATEMENT = re.compile(
    r"(?:房子|店屋|店面|单位|房)出租[，,。\s]*月租\s*(?:RM)?\d",
    re.IGNORECASE,
)

_LANDLORD_RENT = re.compile(
    r"(?:expected rent|rent(?:al)? (?:is|of)|sewa sebulan|每月租金|预期租金"
    r"|asking\s+(?:rm|myr)?\s*[\d.,]+"
    r"|(?:rm|myr)\s*[\d.,]+\s*(?:a|per)\s*month)",
    re.IGNORECASE,
)

_EXPLICIT_RENTER = re.compile(
    r"("
    r"\bi (?:want|wish|would like|wanna) to rent\b"
    r"|\bi(?:'m| am) (?:looking to )?rent(?:ing)?\b"
    r"|\bwant to rent\b"
    r"|\blooking for .{0,40} to rent\b"
    r"|\bto rent\b"
    r"|\bnak sewa\b"
    r"|\bsaya (?:nak |hendak )?sewa\b"
    r"|\bmenyewa\b"
    r"|\buntuk disewa\b"
    r"|\bdisewa\b"
    r"|\bcari rumah sewa\b"
    r"|\bsewa\b"
    r"|想租"
    r"|要租"
    r"|我要租"
    r"|租房"
    r"|出租"
    r"|租(?!金)"
    r")",
    re.IGNORECASE,
)

# Phase 0 seller phrases. Gated by SELLER_PHRASE_ENABLED so the older
# first-person patterns stay the only match when the flag is off.
_PHASE0_SELLER = re.compile(
    r"("
    r"\b(?:help|assist)(?:\s+\w+){0,4}\s+to\s+sell(?:e|ing)?\b"
    r"|\bsell(?:e|ing)?\s+(?:my|our|his|her|their|the|this)\b"
    r"|\bnak\s+jual\s+(?:rumah|tanah|hartanah)\b"
    r")",
    re.IGNORECASE,
)

_OWN_ASKING = re.compile(
    r"(?:"
    r"asking price"
    r"|selling price"
    r"|my (?:asking |selling )?price"
    r"|i(?:'m| am) asking"
    r"|expected (?:selling )?price"
    r"|harga jualan"
    r"|售价"
    r"|叫价"
    r"|预期售价"
    r")",
    re.IGNORECASE,
)

_OWN_BUDGET = re.compile(
    r"(?:my budget|budget is|bajet saya|我的预算|预算是)",
    re.IGNORECASE,
)

# A bare "budget" / "bajet" / "预算" only counts when an amount follows.
# "my budget" and "budget is" stay in _OWN_BUDGET. Rent-specific phrases stay
# in _OWN_RENT_BUDGET. Listing questions still do not qualify unless one of
# these own-budget anchors is present.
_BARE_OWN_BUDGET = re.compile(
    r"(?:"
    r"\b(?:budget|bajet)\b\s*(?:of|around|about|is|:)?\s*(?=(?:rm|myr)\b|\d)"
    r"|预算\s*(?:是|为|大约)?\s*(?=(?:rm|myr)|\d|五十|五十万|[一二三四五六七八九十]+万)"
    r")",
    re.IGNORECASE,
)

_OWN_RENT_BUDGET = re.compile(
    r"(?:rent budget|rental budget|monthly budget|i can pay|租金预算|预算租金)",
    re.IGNORECASE,
)

_MONEY = re.compile(
    r"(?:rm|myr)\s*\d[\d,.]*(?:\s*(?:k|juta|million|mil|ribu|万))?"
    r"|\d[\d,.]*(?:\s*(?:k|juta|million|mil|ribu|万))"
    r"|\d[\d,.]*\s*万",
    re.IGNORECASE,
)

_TITLE_DOC_MARKERS = ("geran", "hakmilik", "borang", "pelan", "grant", "title")


def _clean(text: str) -> str:
    return text or ""


def is_placeholder(value: Any) -> bool:
    return str(value or "").strip().lower() in PLACEHOLDER_VALUES


def is_title_document(document_extract: Optional[dict]) -> bool:
    """A parsed land title or building plan the customer sent as their own document."""
    if not isinstance(document_extract, dict) or not document_extract:
        return False
    dtype = str(document_extract.get("document_type") or "").lower()
    if any(marker in dtype for marker in _TITLE_DOC_MARKERS):
        return True
    if document_extract.get("lot_numbers") or document_extract.get("title_numbers"):
        return True
    return False


def is_listing_question(text: str) -> bool:
    return bool(_LISTING_QUESTION.search(_clean(text)))


def _selling_price_offer(text: str) -> bool:
    """'Selling price: RM …' is the customer's own price. 'What is the selling price?' is not."""
    if not re.search(r"\bselling price\b", text or "", re.IGNORECASE):
        return False
    if "?" in text or "？" in text:
        return False
    if re.search(r"\b(?:what|how much|berapa|多少)\b", text or "", re.IGNORECASE):
        return False
    return True


def _phase0_seller_phrase(text: str) -> bool:
    from app.services.phase0_flags import seller_phrase_enabled

    if not seller_phrase_enabled():
        return False
    if _PHASE0_SELLER.search(text or ""):
        return True
    return _selling_price_offer(text)


def is_explicit_seller_statement(text: str) -> bool:
    """First-person offer or ownership. A question about someone else's listing is not this."""
    raw = _clean(text)
    if not raw:
        return False
    phase0 = _phase0_seller_phrase(raw)
    if is_listing_question(raw) and not _EXPLICIT_SELLER.search(raw) and not phase0:
        return False
    if _EXPLICIT_SELLER.search(raw):
        return True
    if re.search(r"\b(?:saya punya|milik saya|tanah saya|rumah saya)\b", raw, re.IGNORECASE) and re.search(
        r"\b(?:untuk dijual|for sale|dijual)\b", raw, re.IGNORECASE
    ):
        return True
    if phase0 and not (is_listing_question(raw) and not _PHASE0_SELLER.search(raw)):
        return True
    # "出售" as an offer, not "这间店出售吗" / "is this for sale?"
    if "出售" in raw and not re.search(r"(这|那|你们|店).{0,8}出售吗|出售吗", raw):
        if "吗" in raw and re.search(r"(这|那|你们|店面|铺)", raw):
            return False
        if re.search(r"(酒楼|厂房|我|自己|放盘).{0,12}出售|出售.{0,12}(酒楼|厂房)", raw):
            return True
    return False


def is_explicit_buy(text: str) -> bool:
    raw = _clean(text)
    if _EXPLICIT_BUY.search(raw):
        return True
    looking = re.search(r"\bcari\b.{0,40}\b(?:tanah|rumah|kedai)\b", raw, re.IGNORECASE)
    priced = re.search(r"\b(?:bajet|budget|harga)\b|(?:rm|myr)\s*\d|\d+\s*k\b", raw, re.IGNORECASE)
    return bool(looking and priced)


def is_explicit_landlord(text: str) -> bool:
    """The customer is offering their own place for rent. 'I want to rent a shop' is not this."""
    raw = _clean(text)
    if not raw or re.search(r"\bsell\b|\bjual\b|出售", raw, re.IGNORECASE):
        return False
    if _EXPLICIT_LANDLORD.search(raw):
        return True
    if re.search(r"吗|？|\?|多少", raw):
        return False
    return bool(_OWNER_RENT_STATEMENT.search(raw))


def own_landlord_rent(text: str) -> Optional[str]:
    """Rent the owner expects to receive. A tenant's 'how much is the rent?' is not this."""
    if is_listing_question(text) and not _LANDLORD_RENT.search(_clean(text)):
        return None
    return _money_near(text, _LANDLORD_RENT)


def category_evidence(text: str) -> Optional[str]:
    """
    Category the customer's own words support.

    A classifier label is not evidence. Landlord phrases win over a bare
    rent/sewa/租 mention so 'rent out' is not read as a tenant request.
    """
    raw = _clean(text)
    if not raw:
        return None
    try:
        from app.services.customer_classification import is_explicit_agent

        if is_explicit_agent(raw):
            return "agent"
    except Exception:
        pass
    if is_explicit_landlord(raw) or re.search(
        r"\brent out\b|\bnak sewakan\b|我要出租|想出租",
        raw,
        re.IGNORECASE,
    ):
        return "landlord"
    if is_explicit_seller_statement(raw):
        return "seller"
    listing = is_listing_question(raw) or bool(re.search(r"租金|多少钱|how much", raw, re.IGNORECASE))
    rent_seek = is_explicit_renter(raw) or bool(re.search(
        r"\buntuk disewa\b|\bdisewa\b|\bmenyewa\b|\bcari rumah sewa\b|租房|出租|租(?!金)",
        raw,
        re.IGNORECASE,
    ))
    if rent_seek or (
        not listing and re.search(r"\brent\b|\bsewa\b|租|\blooking to rent\b", raw, re.IGNORECASE)
    ):
        if re.search(r"\bis it for rent\b", raw, re.IGNORECASE) and not rent_seek:
            return None
        if re.search(r"\bfor rent\s*\?", raw, re.IGNORECASE) and not rent_seek and not re.search(
            r"\b(?:any|houses?|looking|want|need)\b", raw, re.IGNORECASE
        ):
            return None
        return "tenant"
    rent_words = re.search(r"\b(?:rent|rental|lease|leasing|sewa|sewaan|pajak)\b|租|出租|租房", raw, re.IGNORECASE)
    search_buy = re.search(
        r"(?:looking for|searching for|\blooking\b|\bwant\b|\bneed\b|interested in|\bcari\b|\bmencari\b|\bnak\b|\bmahu\b|找|想要)"
        r".{0,48}"
        r"(?:land|tanah|house|rumah|shop|kedai|lot|orchard|kebun|dusun|地|房|店)",
        raw,
        re.IGNORECASE,
    )
    if search_buy and not rent_words:
        return "buyer"
    price_words = re.search(
        r"\b(?:budget|bajet|harga|murah|cheap|price)\b|预算|便宜",
        raw,
        re.IGNORECASE,
    )
    property_noun = re.search(
        r"\b(?:land|tanah|house|rumah|shop|kedai|lot|orchard|agricultural)\b|地|房|店",
        raw,
        re.IGNORECASE,
    )
    owned = _owner_price_context(raw)
    sell_words = _sell_words(raw)
    if price_words and property_noun and not rent_words and not owned and not sell_words:
        return "buyer"
    if sell_words and not re.search(r"\buntuk dijual\b|\bfor sale\b|卖吗|有没有卖", raw, re.IGNORECASE):
        return "seller"
    if is_explicit_buy(raw) or re.search(
        r"\bpersonal buyer\b|\bpembeli peribadi\b|个人买家|\bi am a buyer\b|\bi'm a buyer\b|我是买家"
        r"|\buntuk dijual\b|\bfor sale\b|asking price|harga jualan"
        r"|\b(?:nak|mahu)\b.{0,24}\btanah\b"
        r"|卖吗|有没有卖",
        raw,
        re.IGNORECASE,
    ):
        return "buyer"
    if (
        not _owner_price_context(raw)
        and not _sell_words(raw)
        and re.search(r"\bharga\b", raw, re.IGNORECASE)
        and re.search(r"\b(?:tanah|rumah|kedai|durian)\b", raw, re.IGNORECASE)
    ):
        return "buyer"
    return None


def _owner_price_context(text: str) -> bool:
    """Ownership wording that must not turn a price question into a buyer lock."""
    raw = _clean(text)
    return bool(re.search(
        r"\b(?:saya punya|milik saya|tanah saya|rumah saya|kami punya)\b"
        r"|\bsaya ada\b.{0,24}\b(?:tanah|rumah|kedai|lot)\b"
        r"|\b(?:my|our|mine)\b.{0,24}\b(?:land|house|shop|lot|property|rumah|tanah|kedai)\b"
        r"|\bi have (?:a|an|some)\b.{0,16}\b(?:land|house|shop|lot|property)\b"
        r"|(?:我的|我有|我家).{0,12}(?:地|房|店|屋)",
        raw,
        re.IGNORECASE,
    ))


def _sell_words(text: str) -> bool:
    raw = _clean(text)
    return bool(re.search(
        r"\b(?:sell|selling|jual|menjual|dijual|boleh jual)\b|卖|出售",
        raw,
        re.IGNORECASE,
    ))


def is_explicit_renter(text: str) -> bool:
    """The customer wants to rent a place. 'Is it for rent?' is a listing question."""
    raw = _clean(text)
    if re.search(r"\bis it for rent\b", raw, re.IGNORECASE) and not _EXPLICIT_RENTER.search(raw):
        return False
    return bool(_EXPLICIT_RENTER.search(raw))


def stated_towns(text: str) -> List[str]:
    low = _clean(text).lower()
    found = []
    for town in TOWNS:
        if re.search(rf"\b{re.escape(town)}\b", low):
            found.append(town.title())
    chinese = {
        "文冬": "Bentong",
        "加叻": "Karak",
        "劳勿": "Raub",
        "勿洞": "Raub",
        "淡马鲁": "Temerloh",
        "淘律洛": "Temerloh",
        "文德甲": "Mentakab",
        "文德甫": "Mentakab",
        "关丹": "Kuantan",
    }
    for needle, town in chinese.items():
        if needle in (text or "") and town not in found:
            found.append(town)
    return found


def stated_type(text: str) -> Optional[str]:
    raw = _clean(text).lower()
    for needle, label in TYPE_WORDS:
        if needle in raw:
            return label
    return None


def _money_near(text: str, anchor: re.Pattern) -> Optional[str]:
    raw = _clean(text)
    match = anchor.search(raw)
    if not match:
        return None
    window = raw[match.start():match.start() + 80]
    money = _MONEY.search(window)
    if not money:
        # Amount may sit just before the anchor: "RM 500,000 asking price"
        before = raw[max(0, match.start() - 40):match.end()]
        money = _MONEY.search(before)
    if not money:
        return None
    return money.group(0).strip()


def own_asking_price(text: str) -> Optional[str]:
    """A price the customer states as their own listing price. A number alone is not this."""
    if is_listing_question(text) and not _OWN_ASKING.search(_clean(text)):
        return None
    return _money_near(text, _OWN_ASKING)


def _has_own_budget_anchor(text: str) -> bool:
    raw = _clean(text)
    return bool(_OWN_BUDGET.search(raw) or _BARE_OWN_BUDGET.search(raw))


def _has_own_rent_budget_anchor(text: str) -> bool:
    raw = _clean(text)
    return bool(_OWN_RENT_BUDGET.search(raw) or _has_own_budget_anchor(raw))


def _first_money(text: str, *anchors: re.Pattern) -> Optional[str]:
    for anchor in anchors:
        amount = _money_near(text, anchor)
        if amount:
            return amount
    return None


def own_buyer_budget(text: str) -> Optional[str]:
    """The customer's own buy budget. An asked listing price is not this."""
    if is_listing_question(text) and not _has_own_budget_anchor(text):
        return None
    found = _first_money(text, _OWN_BUDGET, _BARE_OWN_BUDGET)
    if found:
        return _normalize_budget(found)
    chinese_amount = _chinese_ringgit(text)
    if chinese_amount:
        return chinese_amount
    malay = re.search(r"\bsetengah\s+juta\b", _clean(text), re.IGNORECASE)
    if malay:
        return "RM500,000"
    juta = re.search(r"(\d+(?:\.\d+)?)\s*juta\b", _clean(text), re.IGNORECASE)
    if juta:
        return f"RM{int(float(juta.group(1)) * 1_000_000):,}"
    raw = _clean(text)
    # A short answer to the budget question: "Around RM 800k".
    bare = re.search(
        r"\b(?:around|about|approximately)?\s*(?:rm|myr)\s*[\d.,]+\s*(?:k|ribu)?\b"
        r"|\b\d[\d.,]*\s*(?:k|ribu|万)\b"
        r"|\d+\s*万",
        raw,
        re.IGNORECASE,
    )
    if bare and len(raw.split()) <= 8 and not is_listing_question(raw):
        return _normalize_budget(bare.group(0))
    return None


_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _chinese_number(token: str) -> int:
    token = (token or "").strip()
    if not token:
        return 0
    if token.isdigit():
        return int(token)
    total = 0
    if "亿" in token:
        left, right = token.split("亿", 1)
        total += (_chinese_number(left) or 1) * 100000000
        token = right
    if "万" in token:
        left, right = token.split("万", 1)
        total += (_chinese_number(left) or 1) * 10000
        token = right
    if "千" in token:
        left, right = token.split("千", 1)
        total += (_chinese_number(left) or 1) * 1000
        token = right
    if "百" in token:
        left, right = token.split("百", 1)
        total += (_chinese_number(left) or 1) * 100
        token = right
    if token:
        if token == "十":
            total += 10
        elif token.startswith("十"):
            total += 10 + _CN_DIGITS.get(token[1:], 0)
        elif "十" in token:
            left, right = token.split("十", 1)
            total += _CN_DIGITS.get(left, 1) * 10 + (_CN_DIGITS.get(right, 0) if right else 0)
        else:
            total += _CN_DIGITS.get(token, 0)
    return total


def _chinese_ringgit(text: str) -> Optional[str]:
    """五十万令吉, 50万, and 1.2百万 are the customer's own buy budget."""
    raw = _clean(text)
    match = re.search(r"(\d+(?:\.\d+)?)\s*百万", raw)
    if match:
        return f"RM{int(float(match.group(1)) * 1_000_000):,}"
    match = re.search(r"(?:rm\s*)?(\d+(?:\.\d+)?)\s*万", raw, re.IGNORECASE)
    if match:
        return f"RM{int(float(match.group(1)) * 10000):,}"
    match = re.search(r"([一二两三四五六七八九十百千万亿]+)", raw)
    if not match or not re.search(r"[万千百亿]", match.group(1)):
        if not re.search(r"令吉|马币|预算", raw):
            return None
        if not match:
            return None
    if not match:
        return None
    value = _chinese_number(match.group(1))
    if value <= 0:
        return None
    if value < 1000 and re.search(r"万|令吉|马币|预算", raw):
        # A bare Chinese count without a unit is not a ringgit amount.
        if not re.search(r"[万千百亿]", match.group(1)):
            return None
    return f"RM{value:,}"


def _normalize_budget(raw: str) -> str:
    """Turn 500k, 500 ribu, and 50万 into a full ringgit amount."""
    text = (raw or "").strip()
    match = re.search(r"(\d[\d,.]*)\s*(k|ribu|juta|million|mil|万)?", text, re.IGNORECASE)
    if not match:
        return text
    number = match.group(1).replace(",", "")
    try:
        amount = float(number)
    except ValueError:
        return text
    unit = (match.group(2) or "").lower()
    if unit in {"k", "ribu"}:
        amount *= 1000
    elif unit in {"juta", "million", "mil"}:
        amount *= 1_000_000
    elif unit == "万":
        amount *= 10000
    if amount >= 1000 and amount == int(amount):
        return f"RM{int(amount):,}"
    return text


def own_rent_budget(text: str) -> Optional[str]:
    """The customer's own rent budget. An asked listing rent is not this.

    Rent-specific phrases still count. "my budget", "budget is", and a bare
    "budget" followed by an amount count too, the same way they do for buyers.
    """
    if is_listing_question(text) and not _has_own_rent_budget_anchor(text):
        return None
    return _first_money(text, _OWN_RENT_BUDGET, _OWN_BUDGET, _BARE_OWN_BUDGET)


def assess_turn(text: str, document_extract: Optional[dict] = None) -> Dict[str, Any]:
    """
    Evidence from the customer text and their own title document.

    role is seller, buyer, renter, ambiguous, or none.
    A photo is not an input. Classifier output is not an input.
    """
    raw = _clean(text)
    title = is_title_document(document_extract)
    seller = title or is_explicit_seller_statement(raw)
    landlord = is_explicit_landlord(raw)
    if landlord:
        seller = False
    buyer = is_explicit_buy(raw)
    renter = is_explicit_renter(raw)
    listing = is_listing_question(raw)

    if seller and not (listing and not is_explicit_seller_statement(raw)):
        role = "seller"
    elif landlord and not seller:
        role = "landlord"
    elif buyer and not seller:
        role = "buyer"
    elif renter and not seller and not buyer:
        role = "renter"
    elif listing or (not seller and not buyer and not renter and listing):
        role = "ambiguous"
    else:
        role = "none"
        if listing:
            role = "ambiguous"

    # Seller evidence wins over a listing question only when the offer is explicit.
    if seller:
        role = "seller"
    elif landlord:
        role = "landlord"
    elif buyer:
        role = "buyer"
    elif renter:
        role = "renter"
    elif listing:
        role = "ambiguous"

    towns = stated_towns(raw)
    return {
        "role": role,
        "seller_explicit": role == "seller",
        "title_document": title,
        "towns": towns,
        "property_type": stated_type(raw),
        "asking_price": own_asking_price(raw) if role == "seller" else None,
        "expected_rent": own_landlord_rent(raw) if role == "landlord" else None,
        "buyer_budget": own_buyer_budget(raw) if role == "buyer" else None,
        "rent_budget": own_rent_budget(raw) if role == "renter" else None,
        "listing_question": listing and role != "seller",
    }


def public_intent_label(intent: str) -> str:
    """Renter and tenant share the tenant label and the tenant nurture copy."""
    cleaned = (intent or "").strip().lower()
    if cleaned in {"renter", "tenant"}:
        return "tenant"
    return cleaned


def seller_is_earned(session: Optional[dict], collected: Optional[dict] = None) -> bool:
    session = session or {}
    collected = collected or session.get("collected_data") or {}
    if session.get("seller_evidence") == "explicit":
        return True
    if collected.get("seller_evidence") == "explicit":
        return True
    return False


def apply_role_evidence(session: dict, collected: dict, text: str, document_extract: Optional[dict] = None) -> Dict[str, Any]:
    """
    Write role, town, and grounded prices from customer evidence.

    An unearned seller flag is cleared when this turn is buyer, renter, or
    ambiguous. An earned seller track is kept when they also ask a buying
    question, but the active category follows the new evidence.
    """
    assessment = assess_turn(text, document_extract)
    earned = seller_is_earned(session, collected)
    role = assessment["role"]
    held = str(collected.get("customer_category") or session.get("current_agent") or "").strip().lower()
    if role in {"none", ""} and held in {"agent", "broker", "landlord", "tenant", "renter"}:
        role = "tenant" if held in {"tenant", "renter"} else held

    if assessment["towns"]:
        joined = " and ".join(assessment["towns"])
        current = collected.get("location")
        if not current or is_placeholder(current):
            collected["location"] = joined
        elif all(town.lower() not in str(current).lower() for town in assessment["towns"]):
            collected["location"] = joined

    if assessment["property_type"] and (
        not collected.get("property_type") or is_placeholder(collected.get("property_type"))
    ):
        collected["property_type"] = assessment["property_type"]

    if assessment["asking_price"]:
        collected["asking_price"] = assessment["asking_price"]
        collected["asking_price_grounded"] = True

    held_agent = str(collected.get("customer_category") or session.get("current_agent") or "").strip().lower() in {"agent", "broker"}
    if role == "seller" and held_agent and not is_explicit_seller_statement(text):
        role = "agent"
    if role == "seller":
        collected["customer_category"] = "seller"
        collected["seller_evidence"] = "explicit"
        session["seller_evidence"] = "explicit"
        track = session.setdefault("seller_track", {})
        track["status"] = "active"
        session["current_agent"] = "SELLER"
    elif role == "landlord":
        collected["customer_category"] = "landlord"
        session["current_agent"] = "LANDLORD"
        session.setdefault("landlord_track", {})["status"] = "active"
        rent = assessment.get("expected_rent") or own_landlord_rent(text)
        if rent:
            collected["expected_rent"] = rent
            collected["expected_rent_grounded"] = True
            collected["expected_rental"] = rent
        if not earned:
            _clear_unearned_seller(session, collected)
    elif role == "buyer":
        collected["customer_category"] = "buyer"
        session.setdefault("buyer_track", {})["status"] = "active"
        session["current_agent"] = "BUYER"
        if not earned:
            _clear_unearned_seller(session, collected)
    elif role == "renter":
        collected["customer_category"] = "tenant"
        session.setdefault("renter_track", {})["status"] = "active"
        session["current_agent"] = "RENTER"
        if not earned:
            _clear_unearned_seller(session, collected)
    elif role == "ambiguous":
        existing = str(collected.get("customer_category") or "").lower()
        if existing in {"renter", "tenant"} and not is_explicit_buy(text):
            collected["customer_category"] = "tenant"
            session["current_agent"] = "RENTER"
        elif not earned:
            collected["customer_category"] = "ambiguous"
            session["current_agent"] = "AMBIGUOUS"
            _clear_unearned_seller(session, collected)
    elif role == "none" and not earned:
        existing = str(collected.get("customer_category") or "").lower()
        if existing in {"renter", "tenant"}:
            collected["customer_category"] = "tenant"
            session["current_agent"] = "RENTER"
        elif existing in {"seller", "owner"}:
            _clear_unearned_seller(session, collected)

    _ground_customer_budget(collected, text, role, assessment)

    # Drop prices the model may already have copied from a question.
    if not collected.get("asking_price_grounded") and not own_asking_price(text):
        if collected.get("asking_price") and is_listing_question(text):
            collected.pop("asking_price", None)
    if not collected.get("buyer_budget_grounded") and is_listing_question(text):
        collected.pop("buyer_budget", None)
    if role != "seller" and not earned:
        collected.pop("is_owner", None)

    return assessment


def _ground_customer_budget(collected: dict, text: str, role: str, assessment: dict) -> None:
    """Record a budget the customer stated as their own.

    This turn's buyer or renter evidence wins. A later turn that only states
    the amount still counts when the session is already a buyer or a
    renter/tenant. Listing questions do not, unless they also use an
    own-budget anchor.
    """
    if assessment.get("buyer_budget"):
        collected["buyer_budget"] = assessment["buyer_budget"]
        collected["buyer_budget_grounded"] = True
    if assessment.get("rent_budget"):
        collected["rent_budget"] = assessment["rent_budget"]
        collected["rent_budget_grounded"] = True

    category = str(collected.get("customer_category") or "").lower()
    if not collected.get("buyer_budget_grounded") and (role == "buyer" or category == "buyer"):
        amount = own_buyer_budget(text)
        if amount:
            collected["buyer_budget"] = amount
            collected["buyer_budget_grounded"] = True
    if not collected.get("rent_budget_grounded") and (
        role == "renter" or category in {"renter", "tenant"}
    ):
        amount = own_rent_budget(text)
        if amount:
            collected["rent_budget"] = amount
            collected["rent_budget_grounded"] = True


def _clear_unearned_seller(session: dict, collected: dict) -> None:
    session.pop("seller_evidence", None)
    collected.pop("seller_evidence", None)
    track = session.get("seller_track")
    if isinstance(track, dict):
        track["status"] = "inactive"
    if str(collected.get("customer_category") or "").lower() == "seller":
        collected.pop("customer_category", None)
    if str(session.get("current_agent") or "").upper() == "SELLER":
        session["current_agent"] = None


def grounded_town(collected: dict, text: str = "") -> Optional[str]:
    for key in ("location", "seller_location", "buyer_location", "current_location"):
        value = collected.get(key)
        if value and not is_placeholder(value):
            towns = stated_towns(str(value)) or [str(value).strip()]
            if towns and not is_placeholder(towns[0]):
                return towns[0] if stated_towns(str(value)) else str(value).strip()
    towns = stated_towns(text)
    return towns[0] if towns else None


def grounded_type(collected: dict, text: str = "") -> Optional[str]:
    for key in ("property_type", "seller_property_type", "buyer_property_type"):
        value = collected.get(key)
        if value and not is_placeholder(value):
            return str(value).strip()
    return stated_type(text)


def hot_lead_qualified(role: str, collected: dict, text: str = "") -> bool:
    """
    Automatic HOT LEAD. Ambiguous buy/rent never qualifies.
    A price the customer only asks about does not count.
    """
    role_clean = (role or "").strip().lower()
    collected = collected or {}
    if role_clean in {"ambiguous", "none", ""}:
        return False
    # Property details, from the signed Seller workflow, are a property type
    # plus a location. A seller handover also needs their asking price.
    # A landlord handover also needs the rent they expect. Intent alone does not.
    town = grounded_town(collected, text)
    ptype = grounded_type(collected, text)
    if not town or not ptype:
        return False
    if role_clean in {"seller", "owner"}:
        if collected.get("seller_evidence") != "explicit" and not is_explicit_seller_statement(text):
            return False
        return bool(collected.get("asking_price_grounded") or own_asking_price(text))
    if role_clean == "landlord":
        return bool(
            collected.get("expected_rent_grounded")
            or collected.get("rent_budget_grounded")
            or own_landlord_rent(text)
        )
    if role_clean == "buyer":
        # Nick, 1 Jan 2027: keep this rule. A buyer hands over once town,
        # property type, and their own budget are known. Budget alone does not.
        return bool(collected.get("buyer_budget_grounded") or own_buyer_budget(text))
    if role_clean in {"renter", "tenant"}:
        if collected.get("tenant_intake_handed_over"):
            return False
        from app.services.qualification_questions import tenant_intake_complete

        return tenant_intake_complete(collected)
    return False


_PROMISE_SENTENCE = re.compile(
    r"[^.!?\n]*("
    r"ah tuck|阿tuck|ah tat|阿tat|012-?966\s*3589|\+60129663589"
    r"|right away|immediately contact|contact you shortly"
    r"|will (?:shortly )?contact you|will reach out"
    r"|senior (?:property |commercial )?(?:specialist|lead|agent)"
    r"|专员将|马上联系|立刻"
    r")[^.!?\n]*[.!]?",
    re.IGNORECASE,
)


UNVERIFIED_REPLY_FALLBACK = (
    "Thanks for the details. I am still checking this for you here. "
    "Could you tell me a little more about what you need?"
)


_SIGNED_HANDOVER_KEEP = re.compile(
    r"assigned agent will contact you as soon as possible"
    r"|ejen yang ditugaskan akan menghubungi anda secepat mungkin"
    r"|负责的经纪会尽快联系",
    re.IGNORECASE,
)
_SANITIZE_SENTENCE = re.compile(r"(?<=[.!?。！？])\s+")


def sanitize_unverified_reply(text: str) -> str:
    """Remove specialist-contact promises when nobody was actually assigned.

    The signed handover sentence is kept. The photo-turn guard still removes
    it when no handover actually happened.
    """
    if not text:
        return text
    # The opening name card names Irene as a Senior Property Agent. That title
    # is not a handover promise, and the URL contains dots the promise pattern
    # would otherwise cut at.
    if "mecard.my" in text or "digital name card" in text.lower() or "kad nama digital" in text.lower() or "电子名片" in text:
        return text
    if not _SIGNED_HANDOVER_KEEP.search(text):
        cleaned = _PROMISE_SENTENCE.sub("", text)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
        if cleaned:
            return cleaned
        return UNVERIFIED_REPLY_FALLBACK
    kept = []
    for part in _SANITIZE_SENTENCE.split(text.strip()):
        piece = part.strip()
        if not piece:
            continue
        if _SIGNED_HANDOVER_KEEP.search(piece):
            kept.append(piece)
            continue
        if _PROMISE_SENTENCE.search(piece):
            continue
        kept.append(piece)
    cleaned = " ".join(kept).strip()
    if cleaned:
        return cleaned
    return UNVERIFIED_REPLY_FALLBACK


_UNEARNED_FOLLOWUP = re.compile(
    r"will check|follow up|get back to you|akan semak|follow up dengan(?: anda)?|跟进",
    re.IGNORECASE,
)

_FOLLOWUP_SENTENCE = re.compile(r"(?<=[.!?。！？])\s+")


def filter_unearned_followup(
    text: str,
    *,
    handover_happened: bool,
    photo_no_match: bool = False,
    language: str = "en",
) -> str:
    """Drop 'follow up soon' / 'check and get back' unless a handover was armed.

    A photo no-match that did not actually hand over is replaced with the
    team-member sentence. Every other unearned promise uses the generic fallback.
    """
    if handover_happened or not text or not _UNEARNED_FOLLOWUP.search(text):
        return text
    from app.services.agent_logic import _SIGN_FOLLOWUP

    # The canned unmatched-sign reply is earned by this path. Malay "akan semak"
    # must stay even when the handover flag was not passed in.
    stripped = text.strip()
    if photo_no_match and any(stripped.startswith(canned) for canned in _SIGN_FOLLOWUP.values()):
        return text
    kept = []
    for part in _FOLLOWUP_SENTENCE.split(stripped):
        if part.strip() and not _UNEARNED_FOLLOWUP.search(part):
            kept.append(part.strip())
    cleaned = " ".join(kept).strip()
    if cleaned:
        return cleaned
    if photo_no_match:
        return _SIGN_FOLLOWUP.get(language or "en", _SIGN_FOLLOWUP["en"])
    return UNVERIFIED_REPLY_FALLBACK
