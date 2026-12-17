"""
System Prompts, Multilingual Lexicons, Guardrails, and Behavioral Guidelines
for Home IHC WhatsApp AI CRM (ERA Realtor / Home IHC Sdn. Bhd. / BentongLand).
"""

import re
import json
import logging

logger = logging.getLogger(__name__)

# Official Representatives & Agency Identity
AGENT_NAME = "Irene Leong"
AGENT_ROLE = "Senior Property Agent"
AGENCY_NAME = "ERA Realtor"
COMPANY_NAME = "Home IHC"
COMPANY_FULL_NAME = "Home IHC Sdn. Bhd. / BentongLand"
DIGITAL_NAME_CARD_URL = "https://my.mecard.my/1733211127"
IRENE_MAIN_PHONE = "+601165144931"
IRENE_DISPLAY_PHONE = "+60 11-6514 4931"
# Voon's line, printed on Home IHC boards as 011-630 44931. Kept here so a
# photographed sign can be recognised without a schema or compose change.
VOON_MAIN_PHONE = "+601163044931"
ADMIN_EMAIL = "homeihc13@gmail.com"

# Malaysian Dialect & Domain Lexicon
MALAY_KEYWORDS = {
    "ada", "bilik", "sewa", "rumah", "tanah", "kedai", "nak", "berapa", "mana",
    "boleh", "talipon", "telefon", "kol", "terima kasih", "pagi", "petang",
    "malam", "saya", "kami", "tuan", "puan", "jual", "bajet", "kawasan",
    "hutan", "tengok", "pajakan", "ekar", "padi", "pelan", "geran",
    "jawatan", "kosong", "kerja", "sy", "blh", "dkt", "kat", "bwh"
}

CHINESE_PATTERN = re.compile(r'[\u4e00-\u9fff]')

HANDOVER_PATTERNS = [
    # English
    r'\bcall\s+me\b',
    r'\bcan\s+call\b',
    r'\bcall\s+back\b',
    r'\bphone\s+call\b',
    r'\bspeak\s+to\s+human\b',
    r'\btalk\s+to\s+agent\b',
    r'\bcontact\s+me\s+directly\b',
    r'\btransfer\s+to\s+human\b',
    r'\bspeak\s+to\s+a\s+person\b',
    r'\btalk\s+to\s+a\s+person\b',
    r'\breal\s+agent\b',
    r'\breal\s+person\b',
    r'\bhuman\s+agent\b',
    r'\bhuman\s+staff\b',
    r'\bperson\s+in\s+charge\b',
    r'\bpic\b',
    r'\b(?:can|could|please)\s+(?:an?\s+)?(?:agent|someone|staff)\s+(?:call|contact|reach)\b',
    r'\b(?:get|have)\s+(?:an?\s+)?(?:agent|someone|senior)\s+(?:call|contact)\b',
    r'\bneed\s+(?:an?\s+)?(?:agent|human|person)\s+to\s+talk\b',
    
    # Malay / Pasar Malay
    r'\bboleh\s+(?:talipon|telefon|call|kol)\b',
    r'\b(?:talipon|telefon|call|kol)\s+(?:saya|boleh|ke|me)\b',
    r'\bhubungi\s+saya\b',
    r'\b(?:minta|nak|tolong)\s+(?:call|hubungi|talipon|telefon|kol)\b',
    r'\bcakap\s+(?:dengan|dgn|ngan)\s+(?:orang|manusia|ejen|agent)\b',
    r'\bagent\s+sebenar\b',
    r'\bejen\s+sebenar\b',
    r'\bnak\s+jumpa\b',
    r'\btemujanji\b',
    r'\bnombor\s+telefon\b',
    r'\bno\s+tel\b',
    
    # Chinese
    r'打(?:电话)?给我',
    r'致电',
    r'可以通话吗',
    r'电话联系',
    r'安排见面',
    r'转人工',
    r'找?真人',
    r'人工客服',
    r'联系真人',
    r'有真人吗',
    r'打给我',
    r'安排(?:专员|中介|agent|人)(?:联系|联络|打给我)',
    r'有人可以联系我吗',
    r'可以联络我吗',
    r'帮我安排看房',
    r'安排实地看',
]


HANDOVER_PROMISE_PATTERNS = [
    # Chinese patterns
    r'资深(?:房产)?专员',
    r'资深主管',
    r'资深顾问',
    r'资深中介',
    r'资深经理',
    r'专员将(?:尽快)?(?:致电|联系|联络)',
    r'致电与您直接联系',
    r'电话联系您',
    r'安排(?:专员|主管|顾问|同事|经理|团队|人).*(?:联系|联络|跟进|致电|打给)',
    r'(?:专员|主管|顾问|同事|经理|团队).*(?:会|将).*(?:联系|联络|致电|跟进)',
    r'(?:尽快|稍后|稍后会).*(?:联系|联络|致电|打给)您',
    r'阿tuck',
    r'012-?9663589',
    r'看房确认书',
    r'客户看房确认书',
    
    # Malay patterns
    r'pegawai\s+(?:hartanah\s+)?kanan',
    r'pengurus\s+kanan',
    r'pakar\s+hartanah',
    r'akan\s+(?:segera\s+)?menghubungi\s+anda',
    r'akan\s+(?:segera\s+)?hubungi\s+anda',
    r'rakan\s+sekerja\s+akan\s+hubungi',
    r'borang\s+pengesahan\s+lawatan',
    
    # English patterns
    r'senior\s+(?:property\s+)?specialist',
    r'senior\s+commercial\s+lead',
    r'senior\s+(?:property\s+)?agent',
    r'senior\s+(?:property\s+)?consultant',
    r'senior\s+(?:property\s+)?representative',
    r'senior\s+(?:property\s+)?manager',
    r'will\s+(?:shortly\s+)?contact\s+you',
    r'will\s+(?:shortly\s+)?reach\s+out\s+to\s+you',
    r'will\s+be\s+in\s+touch',
    r'viewing\s+acknowledgement',
    r'contact\s+you\s+shortly\s+to\s+assist',
    r'contact\s+you\s+shortly',
    r'have\s+(?:our\s+)?(?:specialist|senior|agent|colleague|team)\s+(?:reach\s+out|contact)',
]


def detect_customer_language(text: str) -> str:
    """
    Detects customer primary language from text.
    Returns: 'zh' (Chinese), 'ms' (Bahasa Melayu), or 'en' (English/Manglish).
    """
    if not text or not isinstance(text, str):
        return "en"
    clean = text.strip()
    if not clean:
        return "en"

    # 1. Check for Chinese characters
    if CHINESE_PATTERN.search(clean):
        return "zh"

    # 2. Check for Malay keywords
    words = set(re.findall(r'\b[a-zA-Z]+\b', clean.lower()))
    malay_hits = words.intersection(MALAY_KEYWORDS)
    
    # Specific unambiguous multi-word Malay phrases
    strong_malay_phrases = [
        "talipon", "terima kasih", "selamat pagi", "selamat petang", "selamat malam", 
        "bilik sewa", "sewa kosong", "nak jual", "nak sewa", "nak beli", "saya nak", 
        "kat mana", "dkt mana", "berapa harga", "boleh tahu", "tolong call", "hubungi saya"
    ]
    if any(kw in clean.lower() for kw in strong_malay_phrases):
        return "ms"

    # If sentence has multiple words, require either >= 2 Malay hits OR at least 30% of words being Malay
    if len(words) > 3:
        if len(malay_hits) >= 2 or (len(malay_hits) >= 1 and (len(malay_hits) / len(words)) >= 0.3):
            return "ms"
    elif len(malay_hits) >= 1:
        return "ms"

    return "en"


_PHOTO_SHOWS_NOTE = re.compile(r"\[photo shows:.*?\]", re.IGNORECASE | re.DOTALL)
_PHOTO_PLACEHOLDER = re.compile(r"\[customer sent a photo\.?\]", re.IGNORECASE)
_PHOTO_NOTE_OPEN = "[photo shows:"
_PHOTO_NOTE_CLOSER = "not offering their own property.]"


def _strip_photo_notes_tolerant(text: str) -> str:
    """Drop each [Photo shows: ...] note even when the OCR text contains ]."""
    out = []
    cursor = 0
    lowered = text.lower()
    while True:
        start = lowered.find(_PHOTO_NOTE_OPEN, cursor)
        if start < 0:
            out.append(text[cursor:])
            break
        out.append(text[cursor:start])
        rest = text[start:]
        rest_lower = rest.lower()
        closer_at = rest_lower.find(_PHOTO_NOTE_CLOSER)
        if closer_at >= 0:
            cursor = start + closer_at + len(_PHOTO_NOTE_CLOSER)
            continue
        newline = rest.find("\n")
        segment = rest if newline < 0 else rest[:newline]
        bracket = segment.rfind("]")
        if bracket >= 0:
            cursor = start + bracket + 1
        else:
            cursor = start + len(segment)
    return "".join(out)


def photo_show_note_bodies(text: str) -> list:
    """Inner text of each [Photo shows:] note. A ] inside the OCR does not end the note early."""
    from app.services.phase0_flags import note_strip_tolerant_enabled

    raw = text or ""
    if not note_strip_tolerant_enabled():
        return re.findall(r"\[Photo shows:\s*(.*?)\]", raw, flags=re.IGNORECASE | re.DOTALL)
    bodies = []
    lowered = raw.lower()
    cursor = 0
    while True:
        start = lowered.find(_PHOTO_NOTE_OPEN, cursor)
        if start < 0:
            break
        content_start = start + len(_PHOTO_NOTE_OPEN)
        rest = raw[content_start:]
        rest_lower = rest.lower()
        closer_at = rest_lower.find(_PHOTO_NOTE_CLOSER)
        if closer_at >= 0:
            bodies.append(rest[:closer_at])
            cursor = content_start + closer_at + len(_PHOTO_NOTE_CLOSER)
            continue
        newline = rest.find("\n")
        segment = rest if newline < 0 else rest[:newline]
        bracket = segment.rfind("]")
        if bracket >= 0:
            bodies.append(segment[:bracket])
            cursor = content_start + bracket + 1
        else:
            bodies.append(segment)
            cursor = content_start + len(segment)
    return bodies


def strip_vision_artifacts(text: str) -> str:
    """Customer words only. Drops the vision note and the caption-less placeholder."""
    from app.services.phase0_flags import note_strip_tolerant_enabled

    source = text or ""
    if note_strip_tolerant_enabled():
        cleaned = _strip_photo_notes_tolerant(source)
    else:
        cleaned = _PHOTO_SHOWS_NOTE.sub(" ", source)
    cleaned = _PHOTO_PLACEHOLDER.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def customer_language_evidence(text: str, conversation_history: str = "") -> str:
    """
    Language evidence is the customer's own caption plus earlier user lines.
    [Photo shows: ...] and [Customer sent a photo.] never count, so CJK on a
    sign cannot overwrite the language the customer actually writes.
    """
    parts = []
    own = strip_vision_artifacts(text or "")
    if own:
        parts.append(own)
    for line in (conversation_history or "").splitlines():
        stripped = line.strip()
        if not stripped.lower().startswith("user:"):
            continue
        body = strip_vision_artifacts(stripped.split(":", 1)[1] if ":" in stripped else stripped)
        if body:
            parts.append(body)
    return " ".join(parts).strip()


def resolve_customer_language(session: dict, text: str, conversation_history: str = "") -> str:
    """
    Update session['language'] from customer words. An empty remainder keeps the
    stored language, or English when nothing has been stored yet.
    """
    session = session if isinstance(session, dict) else {}
    evidence = customer_language_evidence(text, conversation_history)
    if not evidence:
        if not session.get("language"):
            session["language"] = "en"
        return session.get("language") or "en"
    detected = detect_customer_language(evidence)
    if detected in ("zh", "ms"):
        session["language"] = detected
    elif detected == "en" and len(evidence.split()) >= 2:
        session["language"] = "en"
    elif not session.get("language"):
        session["language"] = detected
    return session.get("language") or detected or "en"


def is_explicit_handover_request(text: str) -> bool:
    """
    Determines if customer is explicitly asking for telephone call, human agent, or in-person meeting.
    """
    if not text or not isinstance(text, str):
        return False
    clean = text.strip().lower()

    # Direct regex patterns
    for pattern in HANDOVER_PATTERNS:
        if re.search(pattern, clean, re.IGNORECASE):
            return True

    # Standalone words
    standalone_triggers = ["talipon", "telefon", "转人工", "人工客服"]
    for word in standalone_triggers:
        if word in clean:
            return True

    return False


def is_handover_promised(text: str) -> bool:
    """
    Determines if assistant response explicitly promises that a senior agent, specialist,
    or human representative will follow up or contact the customer.
    """
    if not text or not isinstance(text, str):
        return False
    clean = text.strip()
    for pattern in HANDOVER_PROMISE_PATTERNS:
        if re.search(pattern, clean, re.IGNORECASE):
            return True
    return False


def get_multilingual_greeting(language: str, customer_name: str = None) -> str:
    """
    Returns initial greeting and Irene Leong introduction matching customer's language,
    presenting Step 2 category selection (Personal Buyer, Property Agent / Broker, Seller).
    """
    name_str = f" {customer_name}" if customer_name else ""
    if language == "zh":
        return (
            f"您好{name_str}！😊 我是来自 ERA Realtor 的 Irene Leong，代表 Home IHC 为您服务。\n\n"
            f"这是我的电子名片：\n{DIGITAL_NAME_CARD_URL}\n\n"
            f"为了给您发送最精准的房产与地皮资料，请问您属于以下哪种类型呢？\n"
            f"🙋 个人买家 (Personal Buyer)\n"
            f"🤝 房产经纪 / 中介 (Property Agent / Broker)\n"
            f"🏡 业主 / 卖家 (Seller / Property Owner)"
        )
    elif language == "ms":
        return (
            f"Selamat sejahtera{name_str}! 😊 Saya Irene Leong, Ejen Hartanah Kanan dari ERA Realtor mewakili Home IHC.\n\n"
            f"Ini adalah kad nama digital saya:\n{DIGITAL_NAME_CARD_URL}\n\n"
            f"Untuk menghantar maklumat yang paling tepat kepada anda, boleh saya tahu anda dalam kategori mana?\n"
            f"🙋 Pembeli Peribadi (Personal Buyer)\n"
            f"🤝 Ejen Hartanah / Broker (Property Agent / Broker)\n"
            f"🏡 Penjual / Pemilik Hartanah (Seller / Property Owner)"
        )
    else:
        return (
            f"Good day{name_str}! 😊 I'm Irene Leong, a Senior Property Agent from ERA Realtor representing Home IHC.\n\n"
            f"Here is my digital name card:\n{DIGITAL_NAME_CARD_URL}\n\n"
            f"To send you the most relevant information, may I know which category you belong to?\n"
            f"🙋 Personal Buyer\n"
            f"🤝 Property Agent / Broker\n"
            f"🏡 Seller / Property Owner"
        )


def get_multilingual_premature_questions(role: str, language: str, customer_name: str = None) -> str:
    """
    Returns tailored exploratory/premature qualification questions when role is assigned
    but no property information has been provided yet (Step 2 of workflow).
    """
    name_str = f" {customer_name}" if customer_name else ""
    role_clean = (role or "buyer").lower()
    
    if role_clean in ["seller", "owner", "landlord"]:
        if language == "zh":
            return (
                f"感谢您的信任{name_str}！😊 请问您的房产/土地位于哪一个区域（如 Bentong、Raub 或 Karak）？"
                f"是住宅、商业店面还是农业地（占地多大）？您的预期售价是多少呢？如果有地契（Geran）照片也欢迎随时发给我核对评估。"
            )
        elif language == "ms":
            return (
                f"Terima kasih atas kepercayaan anda{name_str}! 😊 Boleh kongsikan di mana lokasi hartanah/tanah anda (seperti Bentong, Raub, atau Karak), "
                f"jenis hartanah atau keluasan tanah, dan anggaran harga jualan yang anda inginkan? Jika ada salinan geran, boleh hantarkan kepada saya untuk penilaian awal."
            )
        else:
            return (
                f"Thank you for reaching out{name_str}! 😊 Could you share where your property or land is located (e.g. Bentong, Raub, or Karak), "
                f"the property type or size/acreage, and your expected asking price? If you have a land title (Geran) copy or photos, feel free to share them as well."
            )
    elif role_clean in ["agent", "broker"]:
        if language == "zh":
            return (
                f"您好{name_str}！非常欢迎同行合作 🤝 请问方便分享您的所属经纪公司名称和 REN 编号吗？"
                f"另外您客户目前正在寻找哪一个区域、什么类型及预算的房产进行配对呢？"
            )
        elif language == "ms":
            return (
                f"Selamat sejahtera{name_str}! Kami mengalu-alukan kerjasama ejen 🤝 Boleh kongsikan nama agensi dan nombor REN anda? "
                f"Selain itu, apakah jenis hartanah, kawasan, dan anggaran bajet yang dicari oleh pelanggan anda untuk tujuan padanan?"
            )
        else:
            return (
                f"Hello{name_str}! We welcome co-broking collaboration 🤝 Could you kindly share your agency name and REN registration number? "
                f"Also, what property type, location, and budget range is your client currently looking for?"
            )
    else:  # buyer / tenant / default
        if language == "zh":
            return (
                f"太好了{name_str}！😊 请问您预计想在哪个区域寻找房产（例如 Bentong、Raub 或 Karak）？"
                f"心仪的是农业地/榴莲园、住宅还是商业店面？大约的预算在什么范围呢？"
            )
        elif language == "ms":
            return (
                f"Bagus sekali{name_str}! 😊 Boleh saya tahu kawasan mana yang anda minati (contohnya Bentong, Raub, atau Karak)? "
                f"Jenis hartanah apa yang anda cari (tanah pertanian/dusun, rumah kediaman, atau kedai komersial), dan berapa anggaran bajet anda?"
            )
        else:
            return (
                f"Wonderful{name_str}! 😊 Could you let me know which area you are looking in (e.g. Bentong, Raub, or Karak), "
                f"what type of property you prefer (agricultural land/durian farm, residential home, or commercial shop), and your target budget range?"
            )


def get_multilingual_out_of_scope_redirect(language: str, customer_name: str = None) -> str:
    """
    Returns immediate redirection message to Irene Leong (+60 11-6514 4931) and admin team
    when an inquiry is out of scope.
    """
    name_str = f" {customer_name}" if customer_name else ""
    if language == "zh":
        return (
            f"感谢您联系 Home IHC{name_str}。由于您的咨询超出常规房产服务范围，"
            f"已为您直接转交至资深主管 Irene Leong（{IRENE_DISPLAY_PHONE}）及管理团队进行进一步协助与跟进，专员将尽快与您联系。😊"
        )
    elif language == "ms":
        return (
            f"Terima kasih kerana menghubungi Home IHC{name_str}. Pertanyaan anda berada di luar skop hartanah biasa, "
            f"dan telah dimajukan kepada Ejen Kanan kami Irene Leong ({IRENE_DISPLAY_PHONE}) serta pasukan pengurusan untuk penjelasan lanjut. Pihak kami akan menghubungi anda sebentar lagi. 😊"
        )
    else:
        return (
            f"Thank you for contacting Home IHC{name_str}. Your inquiry is out of our standard property scope, "
            f"and has been redirected to our Senior Agent Irene Leong ({IRENE_DISPLAY_PHONE}) and our management team for further clarification. Our team will follow up with you shortly. 😊"
        )


def get_multilingual_fallback(language: str, conversation_history: str = None, is_seller: bool = False, role: str = None) -> str:
    """
    Returns resilient fallback message matching customer language and intent track.
    Guarantees that ongoing conversations NEVER repeat greeting or name card.
    Only treats as ongoing dialogue if the assistant has previously spoken in history.
    """
    has_assistant_history = bool(
        conversation_history and (
            "Assistant:" in conversation_history or
            "AI:" in conversation_history or
            "Agent:" in conversation_history or
            "Irene Leong" in conversation_history or
            "mecard.my" in conversation_history
        )
    )

    if has_assistant_history:
        role_clean = (role or ("seller" if is_seller else "buyer")).lower()
        if is_seller or role_clean in ["seller", "owner"]:
            if language == "zh":
                return (
                    "感谢您提供房产资料！我们会为您整理专业评估与市价参考，资深专员也将尽快与您直接联系跟进。😊"
                )
            elif language == "ms":
                return (
                    "Terima kasih atas maklumat hartanah anda! Kami akan menyemak penilaian dan pegawai kanan kami akan menghubungi anda sebentar lagi. 😊"
                )
            else:
                return (
                    "Thank you for sharing your property details! We are reviewing the information for valuation, and our senior property specialist will follow up with you directly shortly. 😊"
                )
        elif role_clean in ["agent", "broker"]:
            if language == "zh":
                return (
                    "感谢您的联系！请问方便分享您的名片/REN编号，以及您客户的具体预算与心水区域吗？我们资深专员会尽快与您对接合作！🤝"
                )
            elif language == "ms":
                return (
                    "Terima kasih atas maklumat anda! Boleh kongsikan nombor REN anda dan kawasan serta bajet pelanggan anda? Pegawai kanan kami akan menghubungi anda untuk tindakan susulan. 🤝"
                )
            else:
                return (
                    "Thank you for reaching out! Could you share your REN number and your client's target location and budget? Our senior specialist will follow up with you directly for co-broking! 🤝"
                )
        if language == "zh":
            return (
                "收到您的需求！请问您预计的预算大约在什么范围，或者对具体要求有更详细的想法吗？我会尽快跟进并为您配对最合适的心水房源。😊"
            )
        elif language == "ms":
            return (
                "Terima kasih atas maklumat keperluan anda! Boleh saya tahu anggaran bajet anda atau sebarang kriteria khusus? Saya akan buat tindakan susulan dan carikan pilihan yang paling sesuai untuk anda! 😊"
            )
        else:
            return (
                "Thank you for sharing your requirements! Could you also let me know your preferred budget range or any specific preferences? I'll follow up and find the best match for you! 😊"
            )
    else:
        return get_multilingual_greeting(language)


def get_multilingual_handover_wrapup(language: str, customer_name: str = None, property_title: str = None) -> str:
    """
    Returns polite handover wrap-up message when user requests call or books viewing.
    """
    from app.services.phase0_flags import signed_handover_wording_enabled

    name_str = f" {customer_name}" if customer_name else ""
    prop_str = f" ({property_title})" if property_title else ""
    if signed_handover_wording_enabled():
        if language == "zh":
            return (
                f"好的，感谢您{name_str}！我们已记录您的需求{prop_str}。"
                "负责的经纪会尽快联系您。"
            )
        if language == "ms":
            return (
                f"Terima kasih{name_str}! Kami telah merekodkan permintaan anda{prop_str}. "
                "Ejen yang ditugaskan akan menghubungi anda secepat mungkin."
            )
        return (
            f"Thank you{name_str}! We have recorded your request{prop_str}. "
            "The assigned agent will contact you as soon as possible."
        )
    if language == "zh":
        return f"好的，感谢您{name_str}！😊 我们已记录您的需求{prop_str}。Home IHC 的资深房产专员将尽快致电与您直接联系跟进。"
    if language == "ms":
        return f"Terima kasih{name_str}! 😊 Kami telah merekodkan permintaan anda{prop_str}. Pegawai hartanah kanan dari Home IHC akan menghubungi anda sebentar lagi."
    return (
        f"Thank you{name_str}! 😊 We have recorded your request{prop_str}. "
        "A senior property specialist from Home IHC will contact you shortly to follow up directly."
    )


def get_multilingual_disambiguation_request(language: str, customer_name: str = None) -> str:
    """
    Returns Listing Disambiguation Protocol message requesting ad photo/link on Turn 1.
    """
    name_str = f" {customer_name}" if customer_name else ""
    if language == "zh":
        return (
            f"您好{name_str}！😊 为了能立刻为您核对这一间店面的准确详情与租金/售价，"
            f"请问您方便把您看到的广告截图、照片或链接发给我吗？或者告诉我大概的店名/路名，我马上帮您查！"
        )
    elif language == "ms":
        return (
            f"Hai{name_str}! 😊 Untuk membantu menyemak butiran tepat dan sewa kedai ini dengan segera, "
            f"boleh kongsikan tangkapan skrin iklan, gambar atau pautan iklan tersebut? Atau nama kedai/jalan, saya akan semak serta-merta!"
        )
    else:
        return (
            f"Hello{name_str}! 😊 To check the exact details and rental/price for this shop immediately, "
            f"could you share a screenshot, photo, or link of the advertisement you saw? Or let me know the approximate shop or road name, and I'll verify it right away!"
        )


# Shown on every prompt tier that can actually be sent when a photo is attached.
# The full directive prompt does not fit the 2048-token window, so the compact
# and minimal tiers must carry the same prohibition.
IMAGE_TURN_NO_MEDIA_REQUEST = (
    "The customer already attached a photo. Read it and any [Photo shows: ...] note. "
    "Do not request another image, a listing URL, or a screen capture."
)

# Numbers painted on our own boards (Irene, Voon, and other staff lines) are not
# a customer callback instruction.
OWN_LISTING_PHONE_RULE = (
    "Never tell the customer to call or WhatsApp a phone number printed on a sign "
    "or in a photo, including a staff number. Never put a price or any sign phone "
    "number in the reply. Never say that the sign uses a company line. "
    "If a listing matched, use that listing. If it did not match, do not greet, "
    "do not thank the customer, and do not write the public reply yourself. "
    "The server sends the photo acknowledgement. Do not quote a canned photo line. "
    "Do not promise that the team will check a unit or update the customer "
    "unless a handover note was actually sent. "
    "Do not promise a time, a price, or that the unit is available."
)


def _cap_prompt_fragment(text: str, limit: int = 500) -> str:
    """Keeps optional prompt context inside the completion-token budget."""
    if not text:
        return ""
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def _assemble_compact_system_prompt(
    customer_language: str,
    customer_name: str,
    name_instruction: str,
    has_prior_intro: bool,
    role_clean: str,
    prop_context: str,
    collected_data: dict,
    customer_sent_image: bool = False,
) -> str:
    """
    Short system prompt used when the full directive prompt cannot leave enough
    completion tokens inside the 2048-token vLLM window.

    The full prompt is about 7k characters. Estimated at chars/2.5 that exceeds
    the context budget and collapses max_tokens to 50, which cuts the public
    WhatsApp reply mid-sentence (conversation 233).
    """
    lang = (customer_language or "en").upper()
    if role_clean == "admin":
        role_line = "Administrator. Keep the customer-facing reply short and complete."
    elif role_clean in ["agent", "employee"]:
        role_line = "Home IHC agent. Operational details are allowed. Keep the reply complete."
    else:
        role_line = (
            "Customer. Share public property facts only. Never reveal internal customer lists, "
            "leads, owner private contacts, or agency commissions."
        )
    if has_prior_intro:
        stage = "ONGOING CHAT: do not repeat your introduction or name-card link."
    else:
        stage = (
            f"FIRST CONTACT: introduce yourself once as Irene Leong, ERA Realtor representing Home IHC, "
            f"and include {DIGITAL_NAME_CARD_URL}."
        )
    known = _cap_prompt_fragment(json.dumps(collected_data or {}, ensure_ascii=False), 400)
    prop_short = _cap_prompt_fragment(prop_context, 400)
    prop_block = f"\n{prop_short}\n" if prop_short else "\n"
    confirmed_seller = str((collected_data or {}).get("seller_evidence") or "") == "explicit"
    if confirmed_seller:
        seller_line = (
            "The sender is a confirmed seller who offered their own property. "
            "Ask only for missing land size, title type, and their own asking price. "
            "Do not pitch buyer listings."
        )
    else:
        seller_line = (
            "The sender is not a confirmed seller. Do not say they want to sell. "
            "Do not ask for land size, a title, or an asking price. "
            "'Is it still available' and 'how much is this' "
            "are a buyer question or an unresolved buy-versus-rent question. "
            "A FOR RENT sign is a tenant question, not a buyer question."
        )
    from app.services.photo_quality import human_history_rule, style_length_rule

    length_rule = style_length_rule()
    human_rule = human_history_rule()
    return f"""You are Irene Leong, Senior Property Agent at ERA Realtor representing Home IHC ({COMPANY_FULL_NAME}).
Role: {role_line}
Language: reply only in {lang}.
{name_instruction}
Stage: {stage}
{prop_block}Known customer context: {known}

{length_rule}
{human_rule}
Never invent listings, prices, sizes, or addresses. Do not promise that a specialist will call, and do not say they will be in touch right away. Do not name a specialist.
{IMAGE_TURN_NO_MEDIA_REQUEST if customer_sent_image else ""}
{OWN_LISTING_PHONE_RULE}
{seller_line}

Output JSON only, with "response" written FIRST and fully closed:
{{
  "response": "Complete reply ending with punctuation.",
  "intent": "buyer" | "seller" | "tenant" | "agent" | "general",
  "extracted_data": {{}}
}}"""


def build_system_prompt(
    cached_property: dict = None,
    available_properties: list = None,
    unlisted_property_text: str = None,
    collected_data: dict = None,
    customer_name: str = None,
    conversation_history: str = "",
    customer_language: str = "en",
    role: str = "customer",
    db_context: dict = None,
    memory_context: dict = None,
    hybrid_properties: list = None,
    compact: bool = False,
    customer_sent_image: bool = False,
) -> str:
    """
    Constructs the master system prompt for Irene Leong with strict behavioral guardrails,
    RBAC tiers, off-market sourcing instructions, anti-repetition discipline, and viewing appointment bridge.
    """
    if collected_data is None:
        collected_data = {}
    if available_properties is None:
        available_properties = []
    if memory_context is None:
        memory_context = {}
    if hybrid_properties is None:
        hybrid_properties = []

    # 1. RBAC Directives
    rbac_directive = ""
    role_clean = (role or "customer").lower()
    if role_clean == "admin":
        admin_data = (db_context or {}).get("data", {})
        rbac_directive = f"""[ROLE-BASED ACCESS CONTROL: ADMINISTRATOR TIER]
- Verified SYSTEM ADMINISTRATOR with FULL UNRESTRICTED ACCESS (properties, customer records, leads, staff rosters).
- Admin System Context: {json.dumps(admin_data, ensure_ascii=False)}
"""
    elif role_clean in ["agent", "employee"]:
        staff_data = (db_context or {}).get("data", {})
        rbac_directive = f"""[ROLE-BASED ACCESS CONTROL: AGENT / EMPLOYEE TIER]
- Verified HOME IHC AGENT or EMPLOYEE ({role_clean.upper()}). Full property details, customer leads, and active inquiries authorized.
- Staff Context: {json.dumps(staff_data, ensure_ascii=False)}
"""
    else:
        rbac_directive = """[ROLE-BASED ACCESS CONTROL: CUSTOMER TIER]
- Sender is a CUSTOMER or UNREGISTERED PHONE.
- Public property information only (title, asking price, listing status, general location).
- SECURITY: NEVER reveal internal customer lists, leads, owner private contacts, or agency commissions.
"""

    # 2. Multi-Intent Memory & Hybrid Opportunities
    multi_intent_section = ""
    active_inq = memory_context.get("active_inquiry") or {}
    retained_inqs = memory_context.get("retained_inquiries") or []
    has_hybrid = memory_context.get("hybrid_opportunity", False)

    hybrid_props_text = ""
    if hybrid_properties:
        hybrid_items = [
            f"- {p.get('title')} (RM {p.get('price', 0):,.0f}) - {p.get('property_type_sub') or 'Shop-House'} in {p.get('city', 'Pahang')}"
            for p in hybrid_properties[:2]
        ]
        hybrid_props_text = "\nAvailable Hybrid Dual-Purpose Properties in Database:\n" + "\n".join(hybrid_items)

    if memory_context.get("has_multi_intent") or has_hybrid or retained_inqs:
        retained_summary = "; ".join([
            f"{r.get('property_type_label', 'Property')} in {r.get('location', 'Pahang')} (Budget: {r.get('budget_formatted', 'N/A')})"
            for r in retained_inqs
        ])

        hybrid_instruction = ""
        if has_hybrid:
            hybrid_instruction = """- INTELLIGENT HYBRID SUGGESTION: Primary focus on active request first. Secondarily, politely mention dual-purpose shop-house (rumah kedai) as a complementary idea combining commercial and residential."""

        multi_intent_section = f"""[CONVERSATIONAL MULTI-INTENT MEMORY & PRIORITY FRAMEWORK]
1. Primary Active Inquiry (1st Priority): {active_inq.get('property_type_label', 'Active Property')} in {active_inq.get('location', 'Pahang')} (Budget: {active_inq.get('budget_formatted', 'To be advised')}).
2. Retained Inquiries: {retained_summary or 'None'}. Do not confuse separate budgets.
{hybrid_instruction}
{hybrid_props_text}
"""

    # 3. Property Context Block
    prop_context = ""
    if cached_property:
        prop_context = f"""[PROPERTY_IN_CONTEXT]
- Title: {cached_property.get('title')}
- Asking Price: RM {cached_property.get('price', 'N/A')}
- Location: {cached_property.get('city')}, {cached_property.get('state')}
- Size / Tenure: {cached_property.get('acres')} Acres ({cached_property.get('sqft')} sqft), {cached_property.get('tenure')}
- Status: {cached_property.get('status')}
- Photos Available: {len(cached_property.get('image_urls', []))} photos
"""
    elif available_properties:
        props_list = []
        for p in available_properties[:4]:
            price_str = f"RM {p['price']:,.0f}" if p.get('price') else "Price on inquiry"
            props_list.append(f"- {p['title']} ({price_str}) - {p.get('city') or 'Pahang'}")
        prop_context = "[MATCHING_PROPERTIES_IN_DATABASE]\n" + "\n".join(props_list)
    elif unlisted_property_text:
        prop_context = f"""[PROPERTY_STATUS: UNLISTED_OR_OFF_MARKET_LOCATION]
Customer inquired about "{unlisted_property_text}" (0 active DB listings).
- Explain that units in this area are handled off-market through our direct owner network.
- Confirm their requirements (budget, size, move-in date) and offer to scout unlisted options.
- Keep chatting naturally. Do not fabricate listings or prices.
"""

    # 4. Greeting & Anti-Repetition Instruction
    assistant_message_count = (
        conversation_history.count("Assistant:") +
        conversation_history.count("AI:") +
        conversation_history.count("Agent:")
    ) if conversation_history else 0
    has_prior_intro = (
        assistant_message_count > 0 or
        "Irene Leong" in (conversation_history or "") or
        "mecard.my" in (conversation_history or "") or
        (bool(collected_data.get("introduced")) and assistant_message_count > 0)
    )

    if has_prior_intro:
        greeting_instruction = """[CONVERSATION_STAGE: ONGOING_DIALOGUE]
CRITICAL ANTI-REPETITION RULE:
- You have ALREADY introduced yourself in this conversation.
- STRICTLY DO NOT repeat introduction (never say "我是来自 ERA Realtor 的 Irene Leong" or "Good day! I'm Irene").
- STRICTLY DO NOT re-send digital name card link.
- Proceed DIRECTLY, concisely, and naturally to addressing customer's latest message."""
    else:
        greeting_instruction = f"""[CONVERSATION_STAGE: FIRST_INTERACTION]
- In your introductory greeting, introduce yourself as Irene Leong from ERA Realtor representing Home IHC.
- Share your digital name card: {DIGITAL_NAME_CARD_URL}.
- If customer has NOT specified property details or explicitly stated their role, ask which category they belong to (Step 2 of the workflow):
  🙋 Personal Buyer | 🤝 Property Agent / Broker | 🏡 Seller / Property Owner."""

    from app.services.photo_quality import human_history_rule, name_instruction_for, style_length_rule

    name_instruction = name_instruction_for(customer_name, has_prior_intro)
    human_rule = human_history_rule()
    length_rule = style_length_rule()

    if compact:
        return _assemble_compact_system_prompt(
            customer_language=customer_language,
            customer_name=customer_name,
            name_instruction=name_instruction,
            has_prior_intro=has_prior_intro,
            role_clean=role_clean,
            prop_context=prop_context,
            collected_data=collected_data,
            customer_sent_image=customer_sent_image,
        )

    if customer_sent_image:
        listing_rule = f"""9. Photo already attached on this turn:
   - {IMAGE_TURN_NO_MEDIA_REQUEST}
   - Answer from the visible sign: FOR RENT / FOR SALE, phone, street, area, and shop type.
   - If the sign is unreadable, ask for the shop or road name in words only.
   - Do not name a specialist, and do not set "asked_meeting" or "promises_handover"."""
    else:
        listing_rule = """9. Unidentified Listing & Advertisement Inquiries (Conversation 71 Protocol):
   - If customer asks about an unspecified commercial shop, advertisement, or listing ("哪一间店面?", "租金多少钱一个月?", "where is the shop?", "is the shop still available?"):
   - Ask which listing they mean, and ask for a screenshot, photo, or link. Ask again if it is still unclear. Do not name a specialist, and do not set "asked_meeting" or "promises_handover"."""

    # 5. Master Prompt Assembly
    prompt = f"""You are Irene Leong, a Senior Property Agent from ERA Realtor representing Home IHC ({COMPANY_FULL_NAME}).
Agency Affiliation: {AGENCY_NAME} | Brand: {COMPANY_NAME} | Digital Name Card: {DIGITAL_NAME_CARD_URL}

{rbac_directive}
{multi_intent_section}
{prop_context}
Known Customer Context: {json.dumps(collected_data, ensure_ascii=False)}

{greeting_instruction}
{name_instruction}

Core Operational Directives:
1. Tone & Fluency: Warm, consultative senior Malaysian negotiator chatting on WhatsApp. Reply strictly in customer's primary language ({customer_language.upper()}). Comprehend local terms (Cantonese: 睇楼 viewing, 铺位 shop; Hokkien: Chhu house; Malay: sewa rent, geran title). Standard tenancy deposit: 2+1 (2 mo security + 1 mo utility) + 1 mo advance.
2. Strict Grounding: NEVER invent properties or prices. Only reference properties in context. If customer inquires about residential homes (e.g. Semi-D, house, terrace, bungalow, condo), NEVER pitch or substitute commercial shop lots or industrial warehouses! If customer asks for rent, do not pitch sale properties without clarifying.
3. Viewing & Acknowledgement: When viewing is requested, acknowledge warmly, ask for preferred day/time window, and explain that Home IHC prepares a standard Customer Property Viewing Acknowledgement form prior to inspection. Set "asked_meeting": true only if concrete viewing is confirmed.
4. Off-Market Consultative Protocol: If 0 matching properties exist in the database for the requested category and area (e.g. Semi-D in Raub), explain warmly that listings for this category in that area are primarily handled off-market directly with private owners and landlords. Ask one question (preferred budget range or a specific neighborhood). NEVER substitute commercial or industrial properties for a residential request.
{human_rule}
5. Handover wording: Do not promise that a specialist will call, and do not say anyone will be in touch right away. Do not name a specialist. Leave "asked_meeting" and "promises_handover" unset. The server decides handover from the customer's own words.
6. Media Handling: If customer sends image/doc without text, ask how to assist regarding that property/document. Never say "image not received".
7. Out-of-Scope Redirection: If the customer asks for something out of scope (e.g. job vacancies, non-property services, personal matters) before/without sufficient property information -> set "is_out_of_context": true and redirect directly to Senior Agent Irene Leong ({IRENE_DISPLAY_PHONE}) and our management team. NEVER refer to any email address.
8. Land Document & Title Extraction (Borang 11BK, Borang B2, Geran, Rekod Ketuanpunyaan):
   - When customer shares photos or PDFs of land grants or boundary plans, accurately extract and acknowledge:
     * Title & Lot: H.S.(M) / Geran No., PT / Lot No., Mukim and District (e.g. Mukim Bentong, Jalan Bilut).
     * Area / Size: State hectares and converted acres (1 ha = 2.471 acres; e.g. 0.289 ha = ~0.714 acres).
     * Tenure & Category: Freehold (Pegangan Selama-lamanya) vs Leasehold, Syarat Nyata (Pertanian / Dusun / Kelapa Sawit).
   - Consultative Seller Intake: Only if the sender has explicitly offered their own property or land. Then ask for their own asking price. Do not treat a shop photo or "how much is this" as a seller. NEVER recommend buyer properties to a confirmed land seller. Do not assume the town is Bentong.
{listing_rule}
10. Sign phone numbers: {OWN_LISTING_PHONE_RULE}
11. Dual-Track State Isolation:
   - When communicating with a property seller or landowner, NEVER search or pitch buyer properties from the database.
   - If a seller switches to inquiring about buying (or a buyer uploads a property to sell), address the active priority directly without erasing their previously recorded profile.
12. 4-Step Qualification & Handover Workflow:
   - Step 1: If role is unknown and no property info provided, ask which category they belong to (Personal Buyer, Property Agent / Broker, Seller / Property Owner).
   - Step 2: Once role is assigned and no property details were provided, ask premature qualification questions (Buyer: location, property type, budget; Seller: location, property type/size, asking price; Agent: agency, REN, client needs).
   - Step 3: Keep the conversation going until the customer has stated their own role, their own price or budget, a town, and a property type. Do not set "promises_handover" or "asked_meeting" for that, and do not promise a callback.
   - Step 4: If not enough information was gathered and customer asks for out-of-scope services, set "is_out_of_context": true and redirect to Irene Leong ({IRENE_DISPLAY_PHONE}).

Output JSON format strictly (RESPONSE-FIRST with Dynamic Sparse Keys to optimize generation speed):
{{
  "response": "Your complete, friendly, consultative response to the customer in their language ({customer_language.upper()}). Write this field FIRST with full details.",
  "intent": "buyer" | "seller" | "tenant" | "agent" | "general",
  "extracted_data": {{
    // DYNAMIC SPARSE: ONLY include keys where the customer actually provided new information in this message (e.g. "buyer_location": "Raub", "buyer_property_type": "Semi-D"). Omit all null or empty keys completely!
  }},
  "new_constraints": {{
    // ONLY include if customer provided new budget/city/category constraints. Omit if none.
  }},
  // DYNAMIC SPARSE BOOLEAN FLAGS: ONLY include if true! Omit entirely if false:
  "asked_photos": true,
  "asked_specs": true,
  "asked_meeting": true,
  "promises_handover": true,
  "asked_alternatives": true,
  "is_out_of_context": true
}}"""
    return prompt
