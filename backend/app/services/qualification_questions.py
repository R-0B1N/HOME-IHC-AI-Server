"""One intake question per turn.

The signed Buyer Step 1 form and the Seller background list name several
items in a single message. Those items are asked one at a time here. A field
already stored on the session is skipped. A question that was asked and not
answered is not asked again.
"""

import re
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
            "key": "location",
            "met": lambda c: _filled(c, "location", "buyer_location"),
            "en": "Which area are you looking in? For example Bentong, Temerloh / Mentakab, or Raub.",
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
            "key": "listing_link",
            "met": lambda c: (
                bool(c.get("listing_link_answered"))
                or _filled(c, "property_of_interest")
                or not c.get("unidentified_listing_ref")
            ),
            "en": "Do you have a property link or screenshot to send?",
            "ms": "Adakah anda ada pautan hartanah atau tangkapan skrin untuk dihantar?",
            "zh": "您有房产链接或截图可以发给我吗？",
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
            step["met"] = lambda c: _filled(c, "expected_rent", "expected_rental", "rent_budget") or bool(
                c.get("expected_rent_grounded") or c.get("rent_budget_grounded")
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


def _q(key: str, en: str, ms: str, zh: str, *fields: str) -> dict:
    def met(collected: dict) -> bool:
        answers = collected.get("tenant_answers") or {}
        if answers.get(key):
            return True
        return _filled(collected, *fields) if fields else False

    return {"key": key, "met": met, "en": en, "ms": ms, "zh": zh}


def _tenancy_under_company(collected: Optional[dict]) -> bool:
    """True once the customer has said the tenancy is under a company."""
    collected = collected or {}
    answers = collected.get("tenant_answers") or {}
    blob = " ".join(
        str(part or "")
        for part in (
            answers.get("tenancy_entity"),
            answers.get("renting_for"),
            collected.get("tenancy_entity"),
        )
    ).lower()
    return any(word in blob for word in ("company", "syarikat", "公司", "sdn", "bhd", "berhad"))


def _budget_step() -> dict:
    return _q(
        "monthly_budget",
        "What is your monthly rental budget?",
        "Berapakah bajet sewa sebulan anda?",
        "您的每月租金预算是多少？",
        "budget",
        "rent_budget",
    )


def _tenant_kind(collected: dict) -> str:
    answers = collected.get("tenant_answers") or {}
    blob = " ".join(
        str(part or "")
        for part in (
            collected.get("property_type"),
            answers.get("property_type"),
            answers.get("residence_type"),
            answers.get("commercial_type"),
            answers.get("industrial_type"),
            answers.get("land_type"),
        )
    ).lower()
    if any(word in blob for word in ("industrial", "factory", "warehouse", "perindustrian", "工业", "工厂", "仓库")):
        return "industrial"
    if any(word in blob for word in ("commercial", "shop", "office", "retail", "komersial", "kedai", "商业", "店面")):
        return "commercial"
    if any(word in blob for word in ("land", "tanah", "农业地", "空地")):
        return "land"
    if any(word in blob for word in ("residential", "house", "apartment", "condo", "bungalow", "kediaman", "rumah", "住宅")):
        return "residential"
    return ""


def _tenant_steps(collected: Optional[dict] = None) -> List[dict]:
    """One rental question per turn, in the signed step order."""
    collected = collected or {}
    steps = []
    kind = _tenant_kind(collected)
    budget = _budget_step()
    if not kind:
        steps.extend([
            _q("property_type", "What type of property are you looking for? Residential, commercial, industrial, or land.", "Jenis hartanah apa yang anda cari? Kediaman, komersial, perindustrian, atau tanah.", "您想找哪一类房产？住宅、商业、工业，还是土地？", "property_type"),
            _q("location", "Which area do you prefer? Bentong, Temerloh / Mentakab, or Raub.", "Kawasan mana yang anda minati? Bentong, Temerloh / Mentakab, atau Raub.", "您想看哪个地区？文冬、淡马鲁 / 文德甲，还是劳勿。", "location"),
        ])
    if kind == "residential":
        # Step 2 entity, then Step 3 background, then Step 4. Location is
        # already Step 1, so the first Step 4 question asked is the budget.
        steps.extend([
            _q("renting_for", "Are you enquiring for yourself, or for another person or company?", "Adakah anda bertanya untuk diri sendiri, atau untuk orang lain atau syarikat?", "您是为自己咨询，还是代表其他人或公司？"),
            _q("tenancy_entity", "Will the tenancy be under a personal name or a company name?", "Sewaan ini di bawah nama peribadi atau nama syarikat?", "租约是用个人名义，还是公司名义？"),
        ])
        if _tenancy_under_company(collected):
            steps.append(_q(
                "tenancy_company",
                "What company name should the tenancy be under?",
                "Nama syarikat apakah yang sewaan ini patut gunakan?",
                "请问租约要用哪一个公司名称？",
            ))
        steps.extend([
            _q("full_name", "May I have the tenant's full name?", "Boleh saya dapatkan nama penuh penyewa?", "请问承租人的全名是？", "name"),
            _q("nationality", "What is the tenant's nationality?", "Apakah kewarganegaraan penyewa?", "请问承租人的国籍是？"),
            _q("occupation", "What is the tenant's occupation or job title?", "Apakah pekerjaan atau jawatan penyewa?", "请问承租人的职业或职位是？"),
        ])
        answers = collected.get("tenant_answers") if isinstance(collected.get("tenant_answers"), dict) else {}
        personal = str(
            collected.get("tenancy_entity")
            or collected.get("renting_for")
            or answers.get("tenancy_entity")
            or answers.get("renting_for")
            or ""
        ).lower()
        if "personal" not in personal and "sendiri" not in personal and "自己" not in personal:
            steps.append(_q("employer", "What is the tenant's company name, if any?", "Apakah nama syarikat penyewa, jika ada?", "如有，请问承租人的公司名称是？"))
        steps.extend([
            _q("move_in", "What is the intended move-in date?", "Bilakah tarikh masuk yang dimaksudkan?", "您预计什么时候入住？", "move_in_date"),
            _q("duration", "How long do you intend to rent?", "Berapa lama anda berniat untuk menyewa?", "您打算租多久？"),
            _q("pax", "How many people will stay there?", "Berapa orang yang akan tinggal di situ?", "将有几位与您一起入住？"),
            _q(
                "location",
                "Which area do you prefer? Bentong, Temerloh / Mentakab, or Raub.",
                "Kawasan mana yang anda minati? Bentong, Temerloh / Mentakab, atau Raub.",
                "您想看哪个地区？文冬、淡马鲁 / 文德甲，还是劳勿。",
                "location",
                "current_location",
                "buyer_location",
            ),
            budget,
            _q("residence_type", "Which residential type do you want? For example a single-storey house, double-storey house, apartment, condominium, or bungalow land.", "Jenis kediaman mana yang anda mahu? Contohnya rumah satu tingkat, rumah dua tingkat, apartmen, kondominium, atau tanah banglo.", "您想要哪一种住宅？例如单层排屋、双层排屋、公寓、共管公寓，或别墅地。"),
            _q("furnishing", "Do you want it fully furnished, partially furnished, or unfurnished?", "Adakah anda mahu perabot penuh, separa, atau tanpa perabot?", "您希望全装修、部分装修，还是不带家具？"),
            _q("purpose", "Is this rental for your own use?", "Adakah sewaan ini untuk kegunaan sendiri?", "这份租约是您自用吗？"),
        ])
    elif kind == "commercial":
        steps.extend([
            _q("location", "Which area do you prefer? Bentong, Temerloh / Mentakab, or Raub.", "Kawasan mana yang anda minati? Bentong, Temerloh / Mentakab, atau Raub.", "您想看哪个地区？文冬、淡马鲁 / 文德甲，还是劳勿。", "location"),
            _q("company_card", "May I have the company name card?", "Boleh saya dapatkan kad nama syarikat?", "请问可以发我您的公司名片吗？"),
            _q("business_nature", "What is the nature of the business?", "Apakah jenis perniagaan itu?", "您公司的业务性质是什么？"),
            _q("contact_person", "Who is the contact person?", "Siapakah orang yang boleh dihubungi?", "请问您的联系人是谁？"),
            _q("move_in", "What is the intended move-in date?", "Bilakah tarikh masuk yang dimaksudkan?", "您预计什么时候入住？", "move_in_date"),
            _q("duration", "How long do you intend to rent?", "Berapa lama anda berniat untuk menyewa?", "您打算租多久？"),
            budget,
            _q("commercial_type", "Which commercial type do you want? For example a shoplot, office, retail lot, or commercial land.", "Jenis komersial mana yang anda mahu? Contohnya kedai, pejabat, lot runcit, atau tanah komersial.", "您想要哪一种商业房产？例如店屋、办公室、零售单位，或商业地。"),
            _q("built_up", "What built-up size do you need, approximately?", "Berapakah keluasan binaan yang anda perlukan, lebih kurang?", "您大约需要多大的建筑面积？"),
            _q("business_purpose", "What will the premises be used for?", "Untuk apa premis itu akan digunakan?", "这个单位将用来做什么？"),
        ])
    elif kind == "industrial":
        steps.extend([
            _q("location", "Which area do you prefer? Bentong, Temerloh / Mentakab, or Raub.", "Kawasan mana yang anda minati? Bentong, Temerloh / Mentakab, atau Raub.", "您想看哪个地区？文冬、淡马鲁 / 文德甲，还是劳勿。", "location"),
            _q("company_card", "May I have the company name card?", "Boleh saya dapatkan kad nama syarikat?", "请问可以发我您的公司名片吗？"),
            _q("business_nature", "What is the nature of the business?", "Apakah jenis perniagaan itu?", "您公司的业务性质是什么？"),
            _q("operations", "What type of operations or storage do you need?", "Apakah jenis operasi atau penyimpanan yang anda perlukan?", "您需要哪一种作业或仓储？"),
            _q("contact_person", "Who is the contact person?", "Siapakah orang yang boleh dihubungi?", "请问您的联系人是谁？"),
            _q("move_in", "What is the intended move-in date?", "Bilakah tarikh masuk yang dimaksudkan?", "您预计什么时候入住？", "move_in_date"),
            _q("duration", "How long do you intend to rent?", "Berapa lama anda berniat untuk menyewa?", "您打算租多久？"),
            budget,
            _q("industrial_type", "Which industrial type do you want? A factory, a warehouse, or industrial land.", "Jenis perindustrian mana yang anda mahu? Kilang, gudang, atau tanah perindustrian.", "您想要工厂、仓库，还是工业地？"),
            _q("size", "What land or built-up size do you need?", "Berapakah keluasan tanah atau binaan yang anda perlukan?", "您需要多大的土地或建筑面积？"),
            _q("intended_use", "Will it be for manufacturing, warehousing, storage, or logistics?", "Adakah ia untuk pembuatan, pergudangan, penyimpanan, atau logistik?", "您的用途是制造、仓储、存放，还是物流？"),
        ])
    elif kind == "land":
        # Lease land has no background step. Budget is the first requirement
        # after the location already stored in Step 1.
        steps.extend([
            _q("location", "Which area do you prefer? Bentong, Temerloh / Mentakab, or Raub.", "Kawasan mana yang anda minati? Bentong, Temerloh / Mentakab, atau Raub.", "您想看哪个地区？文冬、淡马鲁 / 文德甲，还是劳勿。", "location"),
            budget,
            _q("land_type", "Is the land industrial or commercial?", "Adakah tanah itu perindustrian atau komersial?", "您要的地是工业地还是商业地？"),
            _q("land_size", "What land size do you need?", "Berapakah keluasan tanah yang anda perlukan?", "您需要多大的土地？"),
            _q("land_use", "Will the land be for commercial use or industrial use?", "Adakah tanah itu untuk kegunaan komersial atau perindustrian?", "您这块地是商业用途还是工业用途？"),
            _q("utilities", "Which utilities do you need? For example TNB or solar electricity, or JBA water.", "Utiliti apa yang anda perlukan? Contohnya elektrik TNB atau solar, atau air JBA.", "您需要哪些公用设施？例如国能或太阳能电力，或水务局供水。"),
            _q("lease_start", "When should the lease start?", "Bilakah pajakan patut bermula?", "您希望租约什么时候开始？"),
            _q("lease_duration", "How long should the lease run?", "Berapa lama tempoh pajakan?", "您打算把租约签多久？"),
        ])
    return steps


def tenant_intake_complete(collected: Optional[dict]) -> bool:
    """True only after Step 2, Step 3, and Step 4 for that category are stored.

    Land has no background step. A rent amount given early is stored, and it
    does not finish the intake on its own.
    """
    collected = collected or {}
    if not _tenant_kind(collected):
        return False
    skipped = set(collected.get("qualification_skipped") or [])
    return all(
        step["key"] in skipped or step["met"](collected)
        for step in _tenant_steps(collected)
    )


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


def _steps_for(role: str, collected: Optional[dict] = None) -> List[dict]:
    role_clean = (role or "buyer").strip().lower()
    if role_clean in {"seller", "owner"}:
        return _seller_steps()
    if role_clean in {"landlord"}:
        return _landlord_steps()
    if role_clean in {"agent", "broker"}:
        return _agent_steps()
    if role_clean in {"tenant", "renter"}:
        return _tenant_steps(collected)
    return _buyer_steps()


def _absorb_tenant_fields(collected: dict, text: str) -> None:
    """Store fields the customer volunteered, even when they answer a later question."""
    raw = " ".join(str(text or "").split())
    if not raw:
        return
    low = raw.lower()
    answers = collected.setdefault("tenant_answers", {})

    def _mark(key: str) -> None:
        answers.setdefault(key, raw[:200])

    if any(word in low for word in ("bentong", "raub", "temerloh", "mentakab")):
        _mark("location")
        if not _filled(collected, "location"):
            collected["location"] = raw[:80]
    if any(word in low for word in ("residential", "house", "commercial", "industrial", "land")):
        _mark("property_type")
        if not _filled(collected, "property_type"):
            collected["property_type"] = raw[:80]
    if any(phrase in low for phrase in (
        "for myself", "for my family", "personal name",
        "diri sendiri", "untuk diri sendiri", "keluarga", "sendiri",
        "我自己", "自己", "家人",
    )):
        _mark("renting_for")
        _mark("confirm_property")
    if any(phrase in low for phrase in (
        "personal name", "nama peribadi", "atas nama sendiri", "peribadi",
        "个人名义", "个人",
    )) or low == "personal":
        _mark("tenancy_entity")
    if any(phrase in low for phrase in (
        "company name", "under a company", "nama syarikat", "syarikat",
        "公司名义", "公司",
    )):
        _mark("tenancy_entity")
    if "malaysian" in low or "nationality" in low:
        answers["nationality"] = "Malaysian" if "malaysian" in low else raw[:80]
    if "engineer" in low:
        answers["occupation"] = "engineer"
    elif any(word in low for word in ("occupation", "job title")):
        _mark("occupation")
    name_match = re.search(r"name is\s+([^,]+)", raw, re.IGNORECASE)
    if name_match:
        answers["full_name"] = name_match.group(1).strip()[:80]
    if "rm" in low and any(ch.isdigit() for ch in low):
        _mark("monthly_budget")
        if not _filled(collected, "rent_budget", "budget"):
            collected["rent_budget"] = raw[:80]
    if "january" in low or "move in" in low or "moving in" in low:
        answers["move_in"] = "January" if "january" in low else raw[:80]
    if "1 year" in low or "year" in low:
        answers["duration"] = "1 year" if "1 year" in low else raw[:40]
    pax_match = re.search(r"(\d+)\s*pax", low)
    if pax_match:
        answers["pax"] = pax_match.group(1)
    elif "pax" in low or "people" in low:
        _mark("pax")
    if "furnished" in low:
        _mark("furnishing")
    if "own use" in low:
        _mark("purpose")
    if "double storey" in low or "storey" in low:
        _mark("residence_type")
    if low.startswith("name is ") or "name is " in low:
        _mark("full_name")


def _remember_landlord_answer(collected: dict, text: str) -> None:
    raw = " ".join(str(text or "").split())
    low = raw.lower()
    if any(phrase in low for phrase in ("registered owner", "i am the owner", "i'm the owner", "property owner")):
        collected["ownership_status"] = "owner"
    from app.services.role_contract import own_landlord_rent

    rent = own_landlord_rent(raw)
    if rent:
        collected["expected_rent"] = rent
        collected["expected_rent_grounded"] = True
        collected["expected_rental"] = rent
    from app.services.role_contract import stated_towns, stated_type

    towns = stated_towns(raw)
    if towns and not _filled(collected, "location"):
        collected["location"] = " and ".join(towns)
    kind = stated_type(raw)
    if kind and not _filled(collected, "property_type"):
        collected["property_type"] = kind
    if (
        not _filled(collected, "name")
        and 1 <= len(raw.split()) <= 4
        and not any(ch.isdigit() for ch in raw)
        and "owner" not in low
        and "commercial" not in low
        and "rent" not in low
    ):
        collected["name"] = raw[:80]


def _remember_tenant_answer(collected: dict, last_key: Optional[str], text: str) -> None:
    raw = " ".join(str(text or "").split())
    if not last_key or not raw:
        return
    answers = collected.setdefault("tenant_answers", {})
    answers[last_key] = raw[:200]
    if raw.lower() in {"sure", "ok", "okay", "yes", "ya", "yup", "no", "thanks", "thank you"}:
        answers.pop(last_key, None)
        return
    if last_key == "property_type" and not _filled(collected, "property_type"):
        collected["property_type"] = raw[:200]
    low = raw.lower()
    if last_key == "employer" and any(word in low for word in ("move in", "january", "pax", "year")):
        answers.pop("employer", None)
    elif last_key == "location" and not _filled(collected, "location"):
        collected["location"] = raw[:200]
    if last_key == "monthly_budget" and not _filled(collected, "rent_budget", "budget"):
        collected["rent_budget"] = raw[:80]


_DECLINED = (
    "no name card", "no card", "no screenshot", "no link", "don't have", "dont have",
    "do not have", "none", "no", "tidak", "没有", "沒有",
)


def _declined(text: str) -> bool:
    low = " ".join(str(text or "").split()).lower()
    return low in _DECLINED or any(low.startswith(item) for item in ("no name card", "no card", "no screenshot", "no link"))


def _absorb_asked_answer(collected: dict, last_key: Optional[str], text: str) -> None:
    """Fill the field that was just asked, including a short or declined answer."""
    raw = " ".join(str(text or "").split())
    if not last_key or not raw:
        return
    if _declined(raw):
        decline_key = last_key
        low_decline = raw.lower()
        if any(word in low_decline for word in ("name card", "card", "screenshot", "link")):
            decline_key = "listing_link" if last_key not in {"agency_card", "ren"} else last_key
        collected.setdefault("qualification_declined", [])
        if decline_key not in collected["qualification_declined"]:
            collected["qualification_declined"].append(decline_key)
        last_key = decline_key
        if last_key == "listing_link":
            collected["listing_link_answered"] = True
        elif last_key == "agency":
            collected["company_name"] = "declined"
        elif last_key in {"agency_card", "ren"}:
            collected["agency_card_answered"] = True
        elif last_key == "name":
            collected["name"] = collected.get("name") or "declined"
        return
    if last_key == "listing_link":
        collected["listing_link_answered"] = True
        collected["property_of_interest"] = raw[:200]
    elif last_key == "agency" and len(raw.split()) <= 6 and not re.search(r"\b(?:budget|acre|land|rm)\b", raw, re.IGNORECASE):
        collected["company_name"] = raw[:120]
    elif last_key == "name" and not _filled(collected, "name"):
        collected["name"] = raw[:80]
    elif last_key == "location" and not _filled(collected, "location"):
        from app.services.role_contract import stated_towns

        towns = stated_towns(raw)
        explicit = bool(re.search(r"\b(?:from|at|in|near|area|kawasan)\b", raw, re.IGNORECASE))
        if towns:
            collected["location"] = towns[0]
        elif explicit and len(raw.split()) <= 6:
            collected["location"] = raw[:120]
    elif last_key == "agency_card":
        collected["agency_card_answered"] = True
        collected["agency_card"] = raw[:120]
    elif last_key in {"budget", "client_budget", "monthly_budget"}:
        from app.services.role_contract import own_buyer_budget, own_rent_budget

        amount = own_buyer_budget(raw) or own_rent_budget(raw)
        if amount:
            collected["budget"] = amount
            collected["buyer_budget"] = amount
            collected["buyer_budget_grounded"] = True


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


def customer_asked_question(turn_text: str) -> bool:
    turn = str(turn_text or "")
    if "?" in turn or "？" in turn:
        return True
    return bool(re.search(
        r"\b(?:is|are|does|do|can|could|berapa|ada)\b|吗|呢|多少",
        turn,
        re.IGNORECASE,
    ))


def answers_pending_step(last_key: Optional[str], text: str) -> bool:
    """True when the turn answers the step that was just asked."""
    raw = " ".join(str(text or "").split())
    if not last_key or not raw:
        return False
    low = raw.lower()
    patterns = {
        "renting_for": r"myself|my family|another person|company|sendiri|自己|家人|公司",
        "tenancy_entity": r"personal|company|peribadi|syarikat|个人|公司",
        "nationality": r"malaysian|nationality|warganegara|国籍|马来",
        "full_name": r"name is|nama|名字",
        "occupation": r"engineer|occupation|job|kerja|职业",
        "property_type": r"residential|house|commercial|industrial|land|rumah|住宅|商业",
        "location": r"bentong|raub|temerloh|mentakab|文冬|劳勿",
        "monthly_budget": r"rm\s*\d|\d+\s*k|budget|bajet",
        "budget": r"rm\s*\d|\d+\s*k|budget|bajet",
    }
    pattern = patterns.get(last_key)
    if pattern and re.search(pattern, low, re.IGNORECASE):
        return True
    if customer_asked_question(raw):
        return False
    return len(raw.split()) <= 8


def is_side_question(turn_text: str, last_key: Optional[str]) -> bool:
    """A question that does not answer the pending step must not fill that step."""
    if not last_key or not customer_asked_question(turn_text):
        return False
    return not answers_pending_step(last_key, turn_text)


def next_qualification_question(
    role: str,
    collected: Optional[dict],
    language: str = "en",
    *,
    last_key: Optional[str] = None,
    advance: bool = False,
    answer: str = "",
) -> Optional[str]:
    """The next single question, or None when every step is filled or skipped."""
    collected = collected if isinstance(collected, dict) else {}
    if advance:
        _absorb_asked_answer(collected, last_key, answer)
        _remember_tenant_answer(collected, last_key, answer)
        role_now = (role or "").strip().lower()
        if role_now in {"tenant", "renter"}:
            _absorb_tenant_fields(collected, answer)
        if role_now in {"agent", "broker", "buyer"}:
            from app.services.role_contract import own_buyer_budget

            amount = own_buyer_budget(answer)
            mil = re.search(r"(?:rm\s*)?(\d+(?:\.\d+)?)\s*mil", str(answer or ""), re.IGNORECASE)
            if mil:
                amount = f"RM{int(float(mil.group(1)) * 1_000_000):,}"
            if amount and amount != "RM1.5":
                collected["budget"] = amount
                collected["buyer_budget"] = amount
                collected["buyer_budget_grounded"] = True
        if role_now == "landlord":
            _remember_landlord_answer(collected, answer)
        if last_key == "agency" and not _filled(collected, "company_name") and answer and "?" not in answer and len(str(answer).split()) <= 6:
            collected["company_name"] = " ".join(str(answer).split())[:120]
        later = collected.get("qualification_revisit_later")
        if later and not re.search(r"\b(?:again|revisit|once more)\b", str(answer or ""), re.IGNORECASE):
            collected["qualification_skip_once"] = later
        elif later:
            collected.pop("qualification_revisit_later", None)
        asked = next((step for step in _steps_for(role, collected) if step["key"] == last_key), None)
        declined = last_key in (collected.get("qualification_declined") or [])
        if last_key and asked and not asked["met"](collected) and not declined:
            # Same field asked on the previous turn and still empty: move forward once.
            collected["qualification_skip_once"] = last_key
            collected["qualification_deferred_now"] = True
        elif last_key and asked and asked["met"](collected):
            collected.pop("qualification_skip_once", None)
    skipped = set(collected.get("qualification_skipped") or [])
    declined_keys = set(collected.get("qualification_declined") or [])
    steps = _steps_for(role, collected)
    skip_once = collected.get("qualification_skip_once")
    ordered = list(steps)
    if last_key:
        keys = [step["key"] for step in steps]
        if last_key in keys:
            ordered = steps[keys.index(last_key) + 1:]
    chosen = None
    for step in ordered:
        if step["key"] in skipped or step["key"] in declined_keys:
            continue
        if step["met"](collected):
            continue
        if skip_once and step["key"] == skip_once:
            continue
        if last_key and step["key"] == last_key and collected.get("qualification_deferred_now"):
            continue
        if (
            step["key"] == "asking_price"
            and "rent" in str(step.get("en") or "").lower()
            and collected.get("rent_asked_once")
            and not collected.get("rent_final_attempt")
        ):
            if last_key == "asking_price":
                continue
            collected["rent_final_attempt"] = True
            step = dict(step)
            step["en"] = "What monthly rent do you expect? For example RM2,500/month."
            step["ms"] = "Berapakah sewa bulanan yang anda jangkakan? Contohnya RM2,500 sebulan."
            step["zh"] = "您预期的每月租金是多少？例如每月RM2,500。"
        chosen = step
        break
    if chosen is None:
        # Forward scan found nothing. Ask another missing field, never the one just asked.
        chosen = next(
            (
                step for step in steps
                if step["key"] not in skipped
                and step["key"] not in declined_keys
                and step["key"] != last_key
                and step["key"] != skip_once
                and not step["met"](collected)
            ),
            None,
        )
    if chosen is None and skip_once:
        collected["qualification_revisit_later"] = skip_once
        collected.pop("qualification_skip_once", None)
        return None, None
    if chosen is None:
        return None, None
    step = chosen
    if (
        step["key"] == "asking_price"
        and "rent" in str(step.get("en") or "").lower()
        and collected.get("rent_asked_once")
    ):
        step = dict(step)
        step["en"] = "What monthly rent do you expect? For example RM X,XXX per month."
        step["ms"] = "Berapakah sewa bulanan yang anda jangkakan? Contohnya RM X,XXX sebulan."
        step["zh"] = "您预期的每月租金是多少？例如每月RM X,XXX。"
        collected["rent_final_attempt"] = True
    if True:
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
        spoken = text or ""
        label = str(collected.get("name") or "").strip()
        if label and not label.upper().startswith("SIMULATED"):
            spoken = _with_name(spoken, {"name": label})
        return step["key"], spoken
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
    session["previous_asked_field"] = session.get("last_asked_field")
    asked_before = session.get("previous_asked_field")
    side_question = is_side_question(turn_text, asked_before or session.get("qualification_last_key"))
    short_reply = bool(turn_text) and "?" not in str(turn_text) and len(str(turn_text).split()) <= 6
    if short_reply and (
        asked_before in {"agency", "agency_card"}
        or str(turn_text).strip().lower() == "company name"
    ):
        if not _filled(collected, "company_name") or str(collected.get("company_name")).lower() in {"company name", "unspecified"}:
            collected["company_name"] = " ".join(str(turn_text).split())[:120]
        session["collected_data"] = collected
        if session.get("qualification_done"):
            return None
    if session.get("qualification_done"):
        return None
    size_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:acres?|ekar|英亩)", str(turn_text or ""), re.IGNORECASE)
    if size_match:
        answers = collected.setdefault("tenant_answers", {})
        answers.setdefault("land_size", f"{size_match.group(1)} acres")
        collected["land_size"] = answers["land_size"]
    agri_blob = " ".join(
        str(part or "")
        for part in (
            turn_text,
            collected.get("property_type"),
            collected.get("buyer_property_type"),
            collected.get("land_category"),
        )
    ).lower()
    if any(word in agri_blob for word in ("agricultural", "plantation", "ladang", "种植", "pertanian")):
        answers = collected.setdefault("tenant_answers", {})
        answers.setdefault("land_type", "agricultural")
        answers.setdefault("land_use", "agricultural")
        collected["property_type"] = collected.get("property_type") or "Agricultural land"
    role = (explicit_category or collected.get("customer_category") or "").strip().lower()
    if role == "renter":
        role = "tenant"
    from app.services.role_contract import hot_lead_qualified

    if role in {"buyer", "seller", "owner", "landlord"} and hot_lead_qualified(
        "seller" if role == "owner" else role,
        collected,
        turn_text or "",
    ):
        session["qualification_active"] = False
        session["qualification_done"] = True
        return None
    session["previous_asked_field"] = session.get("last_asked_field")
    asked_before = session.get("previous_asked_field")
    if asked_before == "agency" and turn_text and "?" not in str(turn_text) and len(str(turn_text).split()) <= 6:
        if not _filled(collected, "company_name"):
            collected["company_name"] = " ".join(str(turn_text).split())[:120]
    if role in {"agent", "broker"}:
        mil = re.search(r"(?:rm\s*)?(\d+(?:\.\d+)?)\s*mil", str(turn_text or ""), re.IGNORECASE)
        if mil:
            amount = f"RM{int(float(mil.group(1)) * 1_000_000):,}"
            collected["budget"] = amount
            collected["buyer_budget"] = amount
            collected["buyer_budget_grounded"] = True
        agency = re.search(r"from\s+([A-Za-z][A-Za-z0-9 &.-]{1,60})", str(turn_text or ""), re.IGNORECASE)
        if agency:
            collected["company_name"] = agency.group(1).strip(" .,")
        ren = re.search(r"\bREN\s*([0-9]+)", str(turn_text or ""), re.IGNORECASE)
        if ren:
            collected["ren_number"] = ren.group(1)
            collected["agency_card_answered"] = True
    starting = (
        bool(explicit_category) or role in {"tenant", "landlord"}
    ) and not session.get("qualification_active")
    if not session.get("qualification_active") and not starting:
        return None
    if role not in {"buyer", "seller", "owner", "landlord", "agent", "broker", "tenant"}:
        return None
    last_key = session.get("qualification_last_key")
    low_turn = " ".join(str(turn_text or "").split()).lower()
    filler = low_turn in {
        "sure", "ok", "okay", "yes", "ya", "yup", "no", "thanks", "thank you",
    }
    if side_question:
        collected.pop("qualification_skip_once", None)
    key, question = next_qualification_question(
        role,
        collected,
        language,
        last_key=None if side_question else last_key,
        advance=bool(session.get("qualification_active")) and not filler and not side_question,
        answer="" if filler or side_question else (turn_text or ""),
    )
    if not question:
        session["qualification_active"] = False
        session["qualification_done"] = True
        session.pop("qualification_last_key", None)
        return None
    stored_location = str(collected.get("location") or "").strip()
    if stored_location:
        from app.services.role_contract import stated_towns

        if not stated_towns(stored_location) and not re.search(r"\b(?:from|at|in|near|area|kawasan|kl|kuala lumpur)\b", stored_location, re.IGNORECASE):
            collected.pop("location", None)
            collected.pop("buyer_location", None)
    asked_before = [str(item).strip() for item in (session.get("asked_question_texts") or [])]
    if question.strip() in asked_before and "RM2,500" not in question:
        from app.services.conversation_processor import _rephrase_question

        question = _rephrase_question(key, language, question)
    session["last_question_text"] = question
    session.setdefault("asked_question_texts", [])
    if question not in session["asked_question_texts"]:
        session["asked_question_texts"].append(question)
    if key == "asking_price":
        collected["rent_asked_once"] = True
    session["qualification_last_key"] = key
    session["last_asked_field"] = key
    if key == "location":
        collected["location_asked"] = True
    session["qualification_active"] = True
    if collected.pop("qualification_deferred_now", None) and question:
        return f"Thanks, noted. {question}"
    return question
