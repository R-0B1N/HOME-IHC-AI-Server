"""One intake question per turn.

The signed Buyer Step 1 form and the Seller background list name several
items in a single message. Those items are asked one at a time here. A field
already stored on the session is skipped. A question that was asked and not
answered is not asked again.
"""

from typing import Callable, Dict, List, Optional

_EMPTY = {"", "none", "null", "n/a", "not specified", "unknown"}


def _filled(collected: dict, *keys: str) -> bool:
    for key in keys:
        value = collected.get(key)
        if value is None:
            continue
        if str(value).strip().lower() not in _EMPTY:
            return True
    return False


def _line(language: str, en: str, ms: str, zh: str) -> str:
    if language == "ms":
        return ms
    if language == "zh":
        return zh
    return en


# Each step: key, satisfied(collected), texts.
_Step = tuple


def _buyer_steps() -> List[dict]:
    return [
        {
            "key": "listing_link",
            "met": lambda c: bool(c.get("listing_link_answered")) or _filled(c, "property_of_interest"),
            "en": "Do you have a property link or screenshot to send?",
            "ms": "Adakah anda ada pautan hartanah atau tangkapan skrin untuk dihantar?",
            "zh": "您有房产链接或截图可以发给我吗？",
        },
        {
            "key": "location",
            "met": lambda c: _filled(c, "location", "buyer_location"),
            "en": "Which area do you prefer? For example Bentong, Temerloh / Mentakab, or Raub.",
            "ms": "Kawasan mana yang anda minati? Contohnya Bentong, Temerloh / Mentakab, atau Raub.",
            "zh": "您想看哪个地区？例如文冬、淡马鲁 / 文德甲，或劳勿。",
        },
        {
            "key": "property_type",
            "met": lambda c: _filled(c, "property_type", "buyer_property_type"),
            "en": "What type of property are you looking for? Residential, commercial, industrial, or agricultural land.",
            "ms": "Jenis hartanah apa yang anda cari? Kediaman, komersial, perindustrian, atau tanah pertanian.",
            "zh": "您想找哪一类房产？住宅、商业、工业，还是农业地？",
        },
        {
            "key": "budget",
            "met": lambda c: _filled(c, "buyer_budget", "budget") or bool(c.get("buyer_budget_grounded")),
            "en": "What is your budget?",
            "ms": "Berapakah bajet anda?",
            "zh": "您的预算是多少？",
        },
    ]


def _seller_steps() -> List[dict]:
    return [
        {
            "key": "name",
            "met": lambda c: _filled(c, "name"),
            "en": "May I have your full name?",
            "ms": "Boleh saya dapatkan nama penuh anda?",
            "zh": "请问您的全名是？",
        },
        {
            "key": "owner_role",
            "met": lambda c: _filled(c, "ownership_status"),
            "en": "Are you the property owner, or are you representing the owner?",
            "ms": "Adakah anda pemilik hartanah, atau anda mewakili pemilik?",
            "zh": "您是业主本人，还是代表业主？",
        },
        {
            "key": "property_type",
            "met": lambda c: _filled(c, "property_type", "seller_property_type"),
            "en": "Which land or property would you like to sell?",
            "ms": "Tanah atau hartanah mana yang anda ingin jual?",
            "zh": "您想出售哪一块地或哪一间房产？",
        },
        {
            "key": "location",
            "met": lambda c: _filled(c, "location", "seller_location"),
            "en": "Where is the property located?",
            "ms": "Di manakah lokasi hartanah itu?",
            "zh": "房产位于哪里？",
        },
        {
            "key": "asking_price",
            "met": lambda c: _filled(c, "asking_price") or bool(c.get("asking_price_grounded")),
            "en": "What is your expected selling price?",
            "ms": "Berapakah harga jualan yang anda jangkakan?",
            "zh": "您预期的售价是多少？",
        },
        {
            "key": "timeline",
            "met": lambda c: _filled(c, "selling_timeline"),
            "en": "What is your preferred selling timeline?",
            "ms": "Bilakah anda ingin menjual hartanah ini?",
            "zh": "您希望在什么时候出售？",
        },
    ]


def _landlord_steps() -> List[dict]:
    steps = _seller_steps()
    for step in steps:
        if step["key"] == "asking_price":
            step["met"] = lambda c: _filled(c, "rent_budget", "expected_rental", "asking_price") or bool(
                c.get("rent_budget_grounded")
            )
            step["en"] = "What rent do you expect per month?"
            step["ms"] = "Berapakah sewa sebulan yang anda jangkakan?"
            step["zh"] = "您预期的每月租金是多少？"
        if step["key"] == "property_type":
            step["en"] = "Which property would you like to rent out?"
            step["ms"] = "Hartanah mana yang anda ingin sewakan?"
            step["zh"] = "您想出租哪一间房产？"
        if step["key"] == "timeline":
            step["met"] = lambda c: _filled(c, "selling_timeline", "available_from")
            step["en"] = "When is the property available to rent?"
            step["ms"] = "Bilakah hartanah ini boleh disewa?"
            step["zh"] = "房产什么时候可以出租？"
    return steps


def _tenant_steps() -> List[dict]:
    """One question per turn from the seeded Tenant workflow (steps 31–40)."""
    return [
        {
            "key": "name",
            "met": lambda c: _filled(c, "name"),
            "en": "May I know your name?",
            "ms": "Boleh saya tahu nama anda?",
            "zh": "请问您怎么称呼？",
        },
        {
            "key": "location",
            "met": lambda c: _filled(c, "location", "current_location", "buyer_location"),
            "en": "May I know where you are looking to rent? Bentong, Temerloh / Mentakab, or Raub.",
            "ms": "Boleh saya tahu anda ingin menyewa di mana? Bentong, Temerloh / Mentakab, atau Raub.",
            "zh": "请问您想在哪里租房？文冬、淡马鲁 / 文德甲，还是劳勿？",
        },
        {
            "key": "purpose",
            "met": lambda c: _filled(c, "rental_purpose"),
            "en": "What is your purpose for renting?",
            "ms": "Apakah tujuan anda menyewa?",
            "zh": "您租房的用途是什么？",
        },
        {
            "key": "move_in",
            "met": lambda c: _filled(c, "move_in_date"),
            "en": "What is your preferred move-in date?",
            "ms": "Bilakah anda ingin mula menyewa?",
            "zh": "您希望什么时候入住？",
        },
        {
            "key": "budget",
            "met": lambda c: _filled(c, "budget", "rent_budget") or bool(c.get("rent_budget_grounded")),
            "en": "May I know your monthly budget for this rental?",
            "ms": "Boleh saya tahu bajet sewa sebulan anda?",
            "zh": "请问您这个租约的每月预算是多少？",
        },
        {
            "key": "use_type",
            "met": lambda c: _filled(c, "use_type"),
            "en": "Will this rental be for personal use or for a business?",
            "ms": "Sewaan ini untuk kegunaan peribadi atau untuk perniagaan?",
            "zh": "这次租赁是自用，还是公司承租？",
        },
        {
            "key": "property_type",
            "met": lambda c: _filled(c, "property_type"),
            "en": "What type of property do you want to rent? Residential, commercial, industrial, or lease land.",
            "ms": "Jenis hartanah apa yang anda ingin sewa? Kediaman, komersial, perindustrian, atau tanah pajakan.",
            "zh": "您想租哪一类房产？住宅、商业、工业，还是租赁地？",
        },
        {
            "key": "furnishing",
            "met": lambda c: _filled(c, "furnishing"),
            "en": "What furnishing or size do you need?",
            "ms": "Apakah perabot atau keluasan yang anda perlukan?",
            "zh": "您需要怎样的装修或面积？",
        },
        {
            "key": "utilities",
            "met": lambda c: _filled(c, "utilities"),
            "en": "Which utilities do you need, for example 3-phase power, TNB, or water?",
            "ms": "Utiliti apa yang anda perlukan, contohnya kuasa 3 fasa, TNB, atau air?",
            "zh": "您需要哪些公用设施，例如三相电、国能电或水？",
        },
    ]


def _agent_steps() -> List[dict]:
    return [
        {
            "key": "agency",
            "met": lambda c: _filled(c, "company_name"),
            "en": "What is your agency name?",
            "ms": "Apakah nama agensi anda?",
            "zh": "请问您的经纪公司名称是？",
        },
        {
            "key": "agency_card",
            "met": lambda c: bool(c.get("agency_card_answered")) or _filled(c, "agency_card"),
            "en": "May I have your agency name card?",
            "ms": "Boleh saya dapatkan kad nama agensi anda?",
            "zh": "请问可以发我您的公司名片吗？",
        },
        {
            "key": "client_location",
            "met": lambda c: _filled(c, "location", "coverage_area", "buyer_location"),
            "en": "Which area is your client looking in?",
            "ms": "Kawasan mana yang dicari oleh pelanggan anda?",
            "zh": "您的客户想看哪个地区？",
        },
        {
            "key": "client_type",
            "met": lambda c: _filled(c, "property_type", "buyer_property_type"),
            "en": "What type of property is your client looking for?",
            "ms": "Jenis hartanah apa yang dicari oleh pelanggan anda?",
            "zh": "您的客户想找哪一类房产？",
        },
        {
            "key": "client_budget",
            "met": lambda c: _filled(c, "budget", "buyer_budget"),
            "en": "What budget does your client have?",
            "ms": "Berapakah bajet pelanggan anda?",
            "zh": "您的客户预算是多少？",
        },
    ]


def _steps_for(role: str) -> List[dict]:
    role_clean = (role or "buyer").strip().lower()
    if role_clean in {"seller", "owner"}:
        return _seller_steps()
    if role_clean in {"landlord"}:
        return _landlord_steps()
    if role_clean in {"agent", "broker"}:
        return _agent_steps()
    if role_clean in {"tenant", "renter"}:
        return _tenant_steps()
    return _buyer_steps()


def _note_unanswered(collected: dict, last_key: Optional[str]) -> None:
    """An asked question that did not fill its field is not asked again."""
    if not last_key:
        return
    skipped = collected.setdefault("qualification_skipped", [])
    if last_key not in skipped:
        skipped.append(last_key)
    if last_key == "listing_link":
        collected["listing_link_answered"] = True
    elif last_key == "owner_role" and not _filled(collected, "ownership_status"):
        collected["ownership_status"] = "unspecified"
    elif last_key == "timeline" and not _filled(collected, "selling_timeline"):
        collected["selling_timeline"] = "unspecified"
    elif last_key == "agency" and not _filled(collected, "company_name"):
        collected["company_name"] = "unspecified"
    elif last_key in {"ren", "agency_card"} and not _filled(collected, "agency_card", "ren_number"):
        collected["agency_card_answered"] = True


def _with_name(text: str, collected: dict) -> str:
    name = str(collected.get("name") or "").strip()
    if not name or name.lower() in text.lower():
        return text
    return f"{name}, {text[0].lower()}{text[1:]}" if text else text


def next_qualification_question(
    role: str,
    collected: Optional[dict],
    language: str = "en",
    *,
    last_key: Optional[str] = None,
    advance: bool = False,
) -> Optional[str]:
    """The next single question, or None when every step is filled or skipped."""
    collected = collected if isinstance(collected, dict) else {}
    if advance:
        _note_unanswered(collected, last_key)
    skipped = set(collected.get("qualification_skipped") or [])
    for step in _steps_for(role):
        if step["key"] in skipped:
            continue
        if step["met"](collected):
            continue
        from app.services.canned_lines import line

        role_key = (role or "buyer").strip().lower()
        if role_key in {"seller", "owner"}:
            role_key = "seller"
        elif role_key in {"agent", "broker"}:
            role_key = "agent"
        elif role_key in {"tenant", "renter"}:
            role_key = "tenant"
        elif role_key not in {"landlord", "buyer"}:
            role_key = "buyer"
        text = line(
            f"intake.{role_key}.{step['key']}",
            language,
            _line(language, step["en"], step["ms"], step["zh"]),
        )
        return step["key"], _with_name(text or "", collected)
    return None, None


def qualification_turn(
    session: dict,
    collected: dict,
    explicit_category: Optional[str],
    language: str,
    *,
    turn_text: str = "",
) -> Optional[str]:
    """
    Continue the one-question intake.

    Starts when the customer picks a category. Later turns ask the next
    unanswered item until the list is finished.
    """
    if session.get("qualification_done"):
        return None
    role = (explicit_category or collected.get("customer_category") or "").strip().lower()
    if role == "renter":
        role = "tenant"
    from app.services.role_contract import hot_lead_qualified

    if role in {"tenant", "buyer", "seller", "owner", "landlord"} and hot_lead_qualified(
        "seller" if role == "owner" else role,
        collected,
        turn_text or "",
    ):
        session["qualification_active"] = False
        session["qualification_done"] = True
        return None
    starting = (
        bool(explicit_category) or role == "tenant"
    ) and not session.get("qualification_active")
    if not session.get("qualification_active") and not starting:
        return None
    if role not in {"buyer", "seller", "owner", "landlord", "agent", "broker", "tenant"}:
        return None
    last_key = session.get("qualification_last_key")
    key, question = next_qualification_question(
        role,
        collected,
        language,
        last_key=last_key,
        advance=bool(session.get("qualification_active")),
    )
    if not question:
        session["qualification_active"] = False
        session["qualification_done"] = True
        session.pop("qualification_last_key", None)
        return None
    session["qualification_last_key"] = key
    session["qualification_active"] = True
    return question
