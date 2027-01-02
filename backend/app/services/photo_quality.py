"""Photo-turn classification, unbacked photo-promise guard, and reply style cap."""

import re
from typing import Optional

from app.services.phase0_flags import (
    business_card_skip_sign_enabled,
    photo_ack_guard_enabled,
    style_contract_enabled,
)

# Truthful photo lines. The team sentence is only for a turn that really
# handed the chat over. Nick reviews the wording in the QA transcripts.
PHOTO_ACK_HANDOVER = {
    "zh": "谢谢您发来的图片。我已转交给我们的团队核实，负责的经纪会尽快与您跟进。",
    "ms": "Terima kasih atas gambar tersebut. Saya telah merujuknya kepada pasukan kami untuk disemak, dan ejen yang ditugaskan akan membuat susulan dengan anda secepat mungkin.",
    "en": "Thanks for the image. I have referred it to our team for checking, and the assigned agent will follow up with you as soon as possible.",
}
PHOTO_ACK_PLAIN = {
    "zh": "谢谢，我看到您发来的图片了。",
    "ms": "Terima kasih, saya nampak gambarnya.",
    "en": "Thanks, I can see the photo.",
}
TEXT_TURN_NEUTRAL = {
    "zh": "收到。接下来您希望我怎么帮您？",
    "ms": "Baik, saya catat. Apa langkah seterusnya yang anda mahu?",
    "en": "Noted. What would you like to do next?",
}

_LEGACY_PHOTO_PROMISE = re.compile(
    r"thanks for the photo!?\s*i['’]?ll check this unit"
    r"|i['’]?ll check this unit with our team"
    r"|i will check (?:this|the) unit"
    r"|update you here shortly"
    r"|check (?:this|the) unit with our team"
    r"|akan semak unit ini dengan pasukan"
    r"|我会先和团队核对这个单位"
    r"|稍后在这里通知你",
    re.IGNORECASE,
)
_SIGN_OFFER = re.compile(
    r"\bfor\s+rent\b|\bfor\s+sale\b|\bto\s+let\b|出租|招租|dijual|disewa",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
_CARD_LAYOUT = re.compile(
    r"\b(?:e-?mail|mobile|tel|telephone|whatsapp|www\.|https?://|sdn\.?\s*bhd|"
    r"director|manager|name\s*card|business\s*card|kad\s*nama)\b|"
    r"(?:^|[\s,])hp\s*:",
    re.IGNORECASE,
)
_PHONE = re.compile(r"(?:\+?60\s*|0)1\d(?:[\s-]?\d){6,9}")
_DOCUMENT = re.compile(r"\b(?:geran|hakmilik|borang|title\s+no)\b", re.IGNORECASE)
_LISTING_PHOTO = re.compile(
    r"\b(?:land|house|shop|acres|agricultural|plantation|lease)\b|tanah|rumah",
    re.IGNORECASE,
)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?？！])\s+")
_FILLER_CLOSER = re.compile(
    r"(?:please\s+let\s+me\s+know\s+if|please\s+feel\s+free|feel\s+free\s+to|"
    r"don'?t\s+hesitate|do\s+not\s+hesitate|let\s+me\s+know\s+if\s+you|"
    r"if\s+there(?:'s|\s+is)\s+anything\s+else|"
    r"(?:i(?:'d| would)?\s+be\s+)?(?:happy|glad)\s+to\s+(?:help|assist)|"
    r"in\s+the\s+meantime,\s+please)",
    re.IGNORECASE,
)
_LEADING_GREETING = re.compile(
    r"^(?:hi|hello|hey|hai|good\s+day|good\s+morning|good\s+afternoon|good\s+evening)"
    r"\b[:,\s]+(?:[A-Za-z][\w'.-]{0,40}\s*){0,3}[!！.]*\s*[😊🙂👋]*\s*",
    re.IGNORECASE,
)
_PHOTO_REQUEST_WORDS = re.compile(
    r"\b(?:picture|pictures|photo|photos|gambar|foto|image|images)\b|相片|照片",
    re.IGNORECASE,
)


def classify_photo_text(text: str) -> str:
    """
    sign, business_card, document, listing_photo, or other.

    A FOR RENT / FOR SALE board stays a sign. A contact card with a name,
    phone, or email and no rent/sale offer is a business card.
    """
    raw = text or ""
    if re.search(r"\b(?:business\s*card|name\s*card|kad\s*nama)\b", raw, re.IGNORECASE):
        return "business_card"
    if _SIGN_OFFER.search(raw):
        return "sign"
    if _DOCUMENT.search(raw) and not _CARD_LAYOUT.search(raw):
        return "document"
    has_email = bool(_EMAIL.search(raw))
    has_layout = bool(_CARD_LAYOUT.search(raw))
    has_phone = bool(_PHONE.search(raw))
    if (has_email or has_layout) and (has_email or has_phone or has_layout):
        return "business_card"
    if _LISTING_PHOTO.search(raw):
        return "listing_photo"
    return "other"


def is_business_card_turn(text: str) -> bool:
    if not business_card_skip_sign_enabled():
        return False
    return classify_photo_text(text) == "business_card"


def photo_request_keyword(own_words: str, *, legacy_hit: bool) -> bool:
    from app.services.phase0_flags import photo_request_word_boundary_enabled

    if not photo_request_word_boundary_enabled():
        return legacy_hit
    return bool(_PHOTO_REQUEST_WORDS.search(own_words or ""))


def _language(language: str) -> str:
    if language in PHOTO_ACK_HANDOVER:
        return language
    return "en"


def photo_ack_plain(language: str) -> str:
    """Canned plain photo line. The Python dict is only the flag-off fallback."""
    language = _language(language)
    from app.services.canned_lines import line

    fallback = PHOTO_ACK_PLAIN.get(language) or PHOTO_ACK_PLAIN["en"]
    return line("photo.ack_plain", language, fallback) or fallback


def _canned_prefixes():
    from app.services.agent_logic import _SIGN_FOLLOWUP

    values = list(_SIGN_FOLLOWUP.values()) + list(PHOTO_ACK_HANDOVER.values())
    return tuple(value.strip() for value in values if value)


_PHOTO_OPENER = re.compile(r"^thanks for the photo!?\s*$", re.IGNORECASE)


def _is_photo_promise_sentence(part: str) -> bool:
    stripped = (part or "").strip()
    if not stripped:
        return False
    if _PHOTO_OPENER.match(stripped) or _LEGACY_PHOTO_PROMISE.search(stripped):
        return True
    for prefix in _canned_prefixes():
        if stripped.startswith(prefix):
            return True
    return False


def guard_unbacked_photo_promise(
    text: str,
    *,
    turn_has_image: bool,
    handover_backed: bool,
    language: str = "en",
) -> str:
    """
    Drop a photo acknowledgement that is not earned.

    The canned line may stay only when this turn has an image and a handover
    or private note was actually armed. Otherwise it is removed. A text turn
    never keeps it.
    """
    if not photo_ack_guard_enabled() or not text:
        return text
    language = _language(language)
    if turn_has_image and handover_backed:
        return text
    parts = [part.strip() for part in _SENTENCE_SPLIT.split(text.strip()) if part.strip()]
    if not parts:
        parts = [text.strip()]
    kept = [part for part in parts if not _is_photo_promise_sentence(part)]
    if kept and len(kept) == len(parts):
        return text
    if not kept:
        if turn_has_image:
            return photo_ack_plain(language)
        return TEXT_TURN_NEUTRAL[language]
    return " ".join(kept).strip()


def reply_was_swapped_to_photo_ack(before: str, after: str) -> bool:
    """True when a guard replaced the reply with a photo acknowledgement."""
    if (before or "").strip() == (after or "").strip():
        return False
    return _is_photo_promise_sentence(after or "")


def apply_style_contract(
    text: str,
    *,
    first_contact: bool = False,
    preserve: bool = False,
    max_sentences: int = 3,
    max_chars: int = 300,
) -> str:
    """
    2–3 short sentences, one question, no repeated name greeting, no filler closer.

    The first category greeting (name card and menu) is left as it is.
    A backed photo handover reply can set preserve so its question note stays.
    """
    if not style_contract_enabled() or not text or preserve:
        return text or ""
    raw = text.strip()
    if "mecard.my" in raw or "Personal Buyer" in raw or "Pembeli Peribadi" in raw or "digital name card" in raw.lower():
        return raw
    if re.search(
        r"here are matching listings|berikut ialah hartanah yang sepadan|以下是符合的房产|"
        r"i do not have a matching listing|saya belum ada hartanah|暂时没有",
        raw,
        re.IGNORECASE,
    ):
        # A listing answer is longer than the chat cap. Keep its closing question.
        return raw
    if not first_contact:
        raw = _LEADING_GREETING.sub("", raw).strip()
    parts = [part.strip() for part in _SENTENCE_SPLIT.split(raw) if part.strip()]
    if not parts and raw:
        parts = [raw]
    kept = []
    questions = 0
    for part in parts:
        if _FILLER_CLOSER.search(part):
            continue
        if "?" in part or "？" in part:
            if questions >= 1:
                continue
            questions += 1
        kept.append(part)
        if len(kept) >= max_sentences:
            break
    if not kept:
        kept = parts[:1]
    while len(kept) > 1 and len(" ".join(kept)) > max_chars:
        kept.pop()
    cleaned = " ".join(kept).strip()
    cleaned = re.sub(r"\s+([,.!?])", r"\1", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip(" ,;")
    if len(cleaned) > max_chars:
        parts = [part.strip() for part in _SENTENCE_SPLIT.split(cleaned) if part.strip()]
        kept_parts = []
        for part in parts:
            candidate = " ".join(kept_parts + [part]).strip()
            if kept_parts and len(candidate) > max_chars:
                break
            if "http://" in part or "https://" in part:
                kept_parts.append(part)
                continue
            kept_parts.append(part)
        cleaned = " ".join(kept_parts).strip() or parts[0]
    if not cleaned:
        return TEXT_TURN_NEUTRAL["en"]
    return cleaned


def style_length_rule() -> str:
    if not style_contract_enabled():
        return (
            "Write ONE complete WhatsApp reply of at most 90 words. "
            "Finish every sentence. Never stop mid-sentence."
        )
    return (
        "Write 2 or 3 short sentences, about 300 characters at most. Finish every sentence. Never stop mid-sentence. "
        "Ask at most one question. Match the customer's language. "
        "Do not open with Hi and their name unless this is the first reply. "
        "Do not use filler closers such as 'Please let me know if' or 'feel free to'. "
        "End with one concrete next step or one question. "
        "Do not offer a multi-option menu after the first greeting."
    )


def human_history_rule() -> str:
    from app.services.phase0_flags import history_human_label_enabled

    if not history_human_label_enabled():
        return ""
    return (
        "Messages marked Agent (human) were sent by our staff. "
        "Do not contradict them, do not repeat their questions, and do not answer on their behalf."
    )


def name_instruction_for(customer_name: Optional[str], has_prior_intro: bool) -> str:
    if not customer_name:
        return "If the customer mentions their name, address them by name. Do not interrogate."
    if not style_contract_enabled():
        return (
            f"The customer's name is '{customer_name}'. "
            f"Greet them naturally by name (e.g. 'Hi {customer_name}! 😊'). "
            "DO NOT interrogate them for their name."
        )
    if has_prior_intro:
        return (
            f"The customer's name is '{customer_name}'. "
            f"Do not open with Hi {customer_name}. Do not greet them by name again. "
            "Do not interrogate them for their name."
        )
    return (
        f"The customer's name is '{customer_name}'. "
        "This is the first reply, so you may greet them once by name. "
        "Do not interrogate them for their name."
    )
