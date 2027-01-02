"""
Conversation Queue Processor Service.
Decomposes the monolithic process_conversation_queue task into discrete,
testable stages:
1. Debounce and Activity Check
2. Master AI Toggle & Human Override Verification
3. Queue Message Popping and Multimodal Ingestion (Audio, Images, PDFs)
4. Customer Entity Resolution and RBAC Context Generation
5. Persona State Machine Execution and Dynamic Lead Temperature Scoring
6. AI Briefing Summary and Bank Valuer Particulars
7. Dynamic Hot Lead Handover Dispatch
8. Outbound Media and Message Transmission (Images, Response, Viewing Forms)
9. State, Priority, and Label Persistence
"""

import base64
import datetime
import hashlib
import json
import logging
import os
import re
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

import redis

from app.db.models import Customer, Order, Property, SessionLocal, User
from app.services.agent_logic import (
    is_low_signal_turn,
    premature_seller_hot_lead,
    process_persona_state_machine,
    restore_image_turn_reply,
)
from app.services.contact_identity import (
    alert_phone_label,
    resolve_contact_identity,
    to_e164,
    whatsapp_username,
)
from app.services.contact_merge import adopt_phone_identity
from app.services.handover_assignee import handover_without_specialist, image_data_urls
from app.services.outbound_block import customer_outbound_blocked, is_outbound_blocked
from app.services.role_contract import (
    filter_unearned_followup,
    hot_lead_qualified,
    is_placeholder,
    is_title_document,
    public_intent_label,
    sanitize_unverified_reply,
    seller_is_earned,
)
from app.services.chatwoot import (
    CHATWOOT_ACCOUNT_ID,
    apply_label,
    assign_agent,
    fetch_chatwoot_attachment,
    get_agent_id_by_email,
    get_conversation_messages,
    send_chatwoot_image_attachment,
    send_message,
    send_message_with_attachment,
    set_priority,
    toggle_typing_status,
)
from app.services.db_services import (
    get_or_create_customer,
    get_sender_role,
    note_phone_runs,
    search_properties,
    update_customer_by_exact_id,
)
from app.services.document_parser import extract_text_from_document
from app.services.lead_handover import dispatch_hot_lead_handover
from app.services.llm import (
    LLM_MODEL_NAME,
    append_photo_descriptions,
    classify_turn_intent,
    describe_customer_photos,
    extract_property_search_criteria,
    extract_valuer_data,
    llm_client,
    photo_show_segments,
    photo_shows_body,
    transcribe_audio,
)
from app.services.session_manager import SessionManager
from app.services.system_prompts import is_handover_promised, strip_vision_artifacts

logger = logging.getLogger(__name__)

_STAFF_CACHE_TTL_SECONDS = 300
_STAFF_CACHE = {"loaded_at": 0.0, "names": [], "phones": []}
_COMMON_NAME_WORDS = {
    "test", "admin", "agent", "staff", "user", "owner", "name", "team",
    "home", "lead", "sale", "rent", "info", "help",
}
_PHONE_SPAN = re.compile(r"\+?\d[\d\s\-()]{6,}\d")


def _published_persona() -> tuple:
    """Irene's public name and phones stay allowed in customer replies."""
    try:
        from app.services.system_prompts import AGENT_NAME, IRENE_DISPLAY_PHONE, IRENE_MAIN_PHONE

        return (
            {AGENT_NAME.lower(), "irene", "era realtor"},
            {_phone_digits(IRENE_MAIN_PHONE), _phone_digits(IRENE_DISPLAY_PHONE)},
        )
    except Exception:
        return ({"irene leong", "irene", "era realtor"}, set())


def _phone_digits(value: str) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _phone_keys(value: str) -> set:
    digits = _phone_digits(value)
    if len(digits) < 8:
        return set()
    keys = {digits}
    if digits.startswith("60") and len(digits) >= 10:
        keys.add("0" + digits[2:])
        keys.add(digits[2:])
    elif digits.startswith("0") and len(digits) >= 9:
        keys.add("60" + digits[1:])
        keys.add(digits[1:])
    return keys


def _phones_match(left: str, right: str) -> bool:
    return bool(_phone_keys(left) & _phone_keys(right))


def _name_is_strippable(name: str) -> bool:
    cleaned = " ".join(str(name or "").split())
    if not cleaned:
        return False
    published_names, _phones = _published_persona()
    if cleaned.lower() in published_names:
        return False
    parts = cleaned.split()
    if len(parts) >= 2:
        return True
    token = parts[0]
    if len(token) < 4 or token.lower() in _COMMON_NAME_WORDS:
        return False
    return True


def _name_pattern(name: str):
    escaped = re.escape(" ".join(name.split()))
    if re.search(r"[\u3400-\u9fff]", name):
        return re.compile(escaped)
    return re.compile(rf"(?<!\w){escaped}(?!\w)", re.IGNORECASE)


def _cached_staff_directory() -> tuple:
    """Staff names and phones, refreshed at most every 5 minutes. DB failure yields nothing."""
    now = time.time()
    if _STAFF_CACHE["loaded_at"] and now - _STAFF_CACHE["loaded_at"] < _STAFF_CACHE_TTL_SECONDS:
        return list(_STAFF_CACHE["names"]), list(_STAFF_CACHE["phones"])
    names = []
    phones = []
    _published_names, published_phones = _published_persona()
    try:
        db = SessionLocal()
        try:
            for user in db.query(User).all():
                name = str(getattr(user, "full_name", None) or "").strip()
                phone = str(getattr(user, "phone_number", None) or "").strip()
                if name and _name_is_strippable(name):
                    names.append(name)
                if phone and not any(_phones_match(phone, published) for published in published_phones):
                    phones.append(phone)
        finally:
            db.close()
    except Exception:
        _STAFF_CACHE["loaded_at"] = now
        _STAFF_CACHE["names"] = []
        _STAFF_CACHE["phones"] = []
        return [], []
    _STAFF_CACHE["loaded_at"] = now
    _STAFF_CACHE["names"] = names
    _STAFF_CACHE["phones"] = phones
    return list(names), list(phones)


def _staff_identifiers(session: Optional[dict]) -> tuple:
    """Session assignee plus the cached staff directory. Irene's persona is excluded."""
    session = session if isinstance(session, dict) else {}
    names = []
    phones = []
    assigned_name = str(session.get("assigned_agent_name") or "").strip()
    assigned_phone = str(session.get("assigned_agent_phone") or "").strip()
    if assigned_name and _name_is_strippable(assigned_name):
        names.append(assigned_name)
    _published_names, published_phones = _published_persona()
    if assigned_phone and not any(_phones_match(assigned_phone, published) for published in published_phones):
        phones.append(assigned_phone)
    cached_names, cached_phones = _cached_staff_directory()
    for name in cached_names:
        if name not in names:
            names.append(name)
    for phone in cached_phones:
        if phone not in phones:
            phones.append(phone)
    return names, phones


def _sentence_has_staff(sentence: str, names: List[str], phones: List[str]) -> bool:
    for name in names:
        if _name_pattern(name).search(sentence):
            return True
    for match in _PHONE_SPAN.finditer(sentence):
        span = match.group(0)
        if any(_phones_match(span, phone) for phone in phones):
            return True
    return False


def sanitize_customer_reply(text: str, session: Optional[dict] = None) -> str:
    """Drop a sentence that names an assignee or other staff member, or gives their phone."""
    cleaned = str(text or "")
    if not cleaned:
        return cleaned
    names, phones = _staff_identifiers(session)
    if not names and not phones:
        return cleaned
    protected = cleaned.replace("https://", "https://").replace("mecard.my", "mecard\u2024my")
    parts = re.split(r"(?<=[.!?。！？\n])", protected)
    parts = [part.replace("mecard\u2024my", "mecard.my") for part in parts]
    kept = []
    changed = False
    for part in parts:
        if part and _sentence_has_staff(part, names, phones):
            changed = True
            continue
        kept.append(part)
    if not changed:
        return cleaned
    logger.warning("customer reply sanitizer removed a staff name or phone")
    try:
        from app.services.chatwoot import _simulator_capture

        _simulator_capture("sanitizer_removed")
    except Exception:
        pass
    result = "".join(kept)
    result = re.sub(r"[ \t]{2,}", " ", result)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    if not result:
        result = ""
    return result

_QUESTION_FIELDS = (
    ("location", ("which area", "location", "kawasan", "地区", "哪里", "在哪")),
    ("budget", ("budget", "bajet", "预算")),
    ("timeline", ("available", "availability", "bila", "什么时候")),
    ("agency", ("agency", "agensi", "经纪公司")),
    ("asking_price", ("rent do you expect", "monthly rent", "sewa", "租金")),
    ("owner_role", ("property owner", "pemilik", "业主")),
    ("agency_card", ("name card", "kad nama", "名片")),
    ("listing_link", ("listing link", "screenshot", "property link", "pautan", "链接", "截图")),
)


def fallback_next_question(session: Optional[dict] = None) -> str:
    session = session if isinstance(session, dict) else {}
    collected = session.get("collected_data") if isinstance(session.get("collected_data"), dict) else {}
    from app.services.qualification_questions import next_qualification_question

    role = str(
        collected.get("customer_category")
        or session.get("persona_locked")
        or ""
    )
    if not role:
        return {
            "ms": "Adakah anda mahu membeli atau menyewa?",
            "zh": "您是想买还是想租？",
        }.get(session.get("language") or "en", "Are you looking to buy or to rent?")
    _key, question = next_qualification_question(
        role,
        collected,
        session.get("language") or "en",
        last_key=session.get("last_asked_field"),
        advance=False,
    )
    location_known = bool(collected.get("location") or collected.get("buyer_location"))
    if question and location_known and _key == "location":
        question = None
    if question:
        return question
    if location_known and not (collected.get("budget") or collected.get("buyer_budget")):
        return {
            "ms": "Berapakah bajet anda?",
            "zh": "您的预算是多少？",
        }.get(session.get("language") or "en", "What is your budget?")
    if location_known:
        return {
            "ms": "Jenis hartanah apa yang anda cari?",
            "zh": "您想找哪一类房产？",
        }.get(session.get("language") or "en", "What type of property are you looking for?")
    return "Which area are you looking in?"


def _sim_event(name: str) -> None:
    try:
        from app.services.chatwoot import _simulator_capture

        _simulator_capture(name)
    except Exception:
        pass


def _customer_language(session: dict, turn_text: str = "") -> str:
    stored = str(session.get("language") or "").strip().lower()
    try:
        from app.services.system_prompts import detect_customer_language, strip_vision_artifacts

        # Sign OCR is not the customer's language. 出租 on a board must not
        # turn an English chat into Chinese.
        own = strip_vision_artifacts(turn_text or "")
        detected = detect_customer_language(own) if own else ""
    except Exception:
        detected = ""
        own = ""
    if detected in {"ms", "zh"}:
        return detected
    if stored in {"en", "ms", "zh"}:
        return stored
    if detected == "en" and own:
        return "en"
    return "en"


def _turn_has_image(turn_text: str) -> bool:
    lowered = (turn_text or "").lower()
    return "[customer sent a photo" in lowered or "[photo shows:" in lowered


def _photo_ack_for_open_handover(session: dict, language: str, turn_text: str) -> str:
    """A new image during this conversation's photo handover gets the canned ack."""
    if not _turn_has_image(turn_text):
        return ""
    try:
        from app.services.agent_logic import photo_followup_allowed, photo_handover_followup_reply
        from app.services.system_prompts import strip_vision_artifacts
    except Exception:
        return ""
    stored = session.get("photo_handover_conversation_id")
    if not photo_followup_allowed(session, stored):
        return ""
    return photo_handover_followup_reply(language, strip_vision_artifacts(turn_text or ""))


def _reply_needs_photo_ack(reply: str, photo_ack: str, language: str) -> bool:
    """Keep a first-photo handover line. Replace a qualification question or a wrong-language reply."""
    if not photo_ack:
        return False
    text = str(reply or "").strip()
    if not text:
        return True
    if photo_ack in text:
        return False
    if "Thanks for the image" in text or "Terima kasih atas gambar" in text or "谢谢您发来的图片" in text:
        return False
    try:
        from app.services.reply_language import clearly_wrong_script

        if clearly_wrong_script(text, language):
            return True
    except Exception:
        pass
    return bool(re.search(
        r"budget|bajet|预算|which area|what type|哪个地区|哪一类|jenis hartanah|kawasan mana",
        text,
        re.IGNORECASE,
    ))


def _opening_card(session: dict, turn_text: str = "") -> bool:
    blob = f"{turn_text or ''} {session.get('last_customer_text') or ''}".strip().lower()
    words = blob.split()
    return len(words) <= 4 and any(word in {"hi", "hello", "hey", "hai", "halo"} or word.startswith("你好") for word in words)


def finalize_customer_reply(text: str, session: Optional[dict] = None, turn_text: str = "") -> str:
    """Last step before a customer reply leaves. Every send path must use this."""
    session = session if isinstance(session, dict) else {}
    reply = str(text or "").strip()
    language = _customer_language(session, turn_text)
    turn = str(turn_text or "")

    if "mecard.my" in reply and not reply.lower().startswith(("http://", "https://", "mecard.my/")):
        return apply_question_ask_cap(reply, session, language)

    photo_ack = _photo_ack_for_open_handover(session, language, turn)

    referral = re.search(
        r"referred|our team will|agent will follow up|will contact you|will follow up|"
        r"dirujuk|pasukan kami|ejen yang ditugaskan|akan membuat susulan|"
        r"转交|跟进|尽快与您",
        reply,
        re.IGNORECASE,
    )
    if referral and not session.get("handover_event_fired"):
        reply = photo_ack or fallback_next_question({**session, "language": language})
        _sim_event("send_invariant_referral")

    if not reply:
        reply = photo_ack or fallback_next_question({**session, "language": language})
        logger.error("empty customer reply replaced with a deterministic fallback")
        _sim_event("empty_reply_fallback")
        _sim_event("send_invariant_empty")

    if "assigned agent will contact you" in reply.lower() and not session.get("handover_event_fired"):
        reply = re.sub(
            r"(?i)(?:the )?assigned agent will contact you as soon as possible\.?",
            "",
            reply,
        ).strip() or photo_ack or fallback_next_question({**session, "language": language})
        _sim_event("send_invariant_signed_line")

    broken_open = bool(re.match(r"^(?:https?://|mecard\.my/|my\.mecard\.my/)", reply, re.IGNORECASE))
    if broken_open or (reply[:1].islower() and "mecard" in reply):
        if _opening_card(session, turn) or "mecard" in reply:
            from app.services.system_prompts import get_multilingual_greeting

            reply = get_multilingual_greeting(language, None)
            _sim_event("send_invariant_opening")
    elif reply and reply[0] in ").,;:":
        reply = reply.lstrip(").,;: ").strip()
        _sim_event("send_invariant_midsentence")

    from app.services.reply_language import swap_canned_language

    swapped = swap_canned_language(reply, language)
    if swapped != reply:
        reply = swapped
        _sim_event("send_invariant_language")

    photo_pending = bool(session.get("photo_invite_sent")) and (
        " ".join(turn.lower().split()) in {"sure", "ok", "okay", "yes", "ya", "boleh", "好", "好的"}
        or "photo" in reply.lower()
        or "gambar" in reply.lower()
        or "照片" in reply
    )
    direct_answer = bool(
        ("?" in turn or "？" in turn or re.search(r"\b(?:pukul berapa|office hours|buka)\b|几点|营业", turn, re.IGNORECASE))
        and not re.search(r"info|介绍|资料|maklumat|listing", turn, re.IGNORECASE)
    )

    sentences = [part.strip() for part in re.split(r"(?<=[?？.。])\s+", reply) if part.strip()]
    kept = []
    questions = 0
    changed = False
    drop_option_tail = False
    for sentence in sentences:
        if drop_option_tail and "?" not in sentence and "？" not in sentence and re.search(
            r"residential|commercial|industrial|agricultural|kediaman|住宅|商业",
            sentence,
            re.IGNORECASE,
        ):
            drop_option_tail = False
            changed = True
            continue
        drop_option_tail = False
        is_question = "?" in sentence or "？" in sentence
        english_question = is_question and language in {"ms", "zh"} and not re.search(r"[\u4e00-\u9fff]", sentence) and not re.search(
            r"\b(?:anda|bajet|hartanah|kawasan|sewa|boleh)\b", sentence, re.IGNORECASE
        )
        intake_question = is_question and bool(re.search(
            r"which area|what type|budget|bajet|预算|location|located|property owner|pemilik|jenis",
            sentence,
            re.IGNORECASE,
        ))
        if english_question or ((photo_pending or direct_answer) and intake_question):
            changed = True
            drop_option_tail = True
            continue
        if is_question:
            if questions >= 1:
                changed = True
                continue
            questions += 1
        kept.append(sentence)
    if changed:
        reply = " ".join(kept).strip()
        _sim_event("send_invariant_question")
    if not reply:
        reply = photo_ack or fallback_next_question({**session, "language": language})
        _sim_event("empty_reply_fallback")
    asked_english = bool(re.search(
        r"\b(?:continue|speak|reply|talk|write)\s+in\s+english\b|\bin english please\b|\benglish please\b",
        turn,
        re.IGNORECASE,
    ))
    signed_only = "assigned agent will contact you" in reply.lower() and session.get("handover_event_fired")
    from app.services.reply_language import clearly_wrong_script, enforce_reply_language

    guarded = enforce_reply_language(
        reply,
        language,
        asked_english=asked_english,
        signed_only=signed_only,
    )
    if guarded != reply:
        _sim_event("send_invariant_language")
    reply = guarded
    target = "en" if asked_english else language
    if (
        reply
        and not asked_english
        and not signed_only
        and "mecard.my" not in reply
        and clearly_wrong_script(reply, target)
    ):
        reply = photo_ack or fallback_next_question({**session, "language": target})
        reply = enforce_reply_language(reply, target, asked_english=asked_english, signed_only=signed_only)
        _sim_event("send_invariant_language")
    elif not reply:
        reply = photo_ack or fallback_next_question({**session, "language": target})
        _sim_event("empty_reply_fallback")
    if _reply_needs_photo_ack(reply, photo_ack, "en" if asked_english else language):
        reply = photo_ack
    target_language = "en" if asked_english else language
    if _photo_or_card_turn(session, turn):
        reply = _photo_turn_reply(reply, session, target_language, turn, "")
        reply = tenant_budget_invariant(reply, session, turn)
        return apply_question_ask_cap(reply, session, target_language)
    dropped = bool(changed) or bool(session.pop("reply_sentences_dropped", False))
    reply = ensure_listing_closing_question(reply, session, target_language)
    reply = ensure_tenant_step_reply(reply, session, target_language, turn)
    if dropped:
        reply = ensure_reply_has_question(reply, session, target_language, turn)
    reply = ensure_ambiguous_role_question(reply, session, target_language, turn)
    reply = tenant_budget_invariant(reply, session, turn)
    return apply_question_ask_cap(reply, session, target_language)


def ensure_listing_closing_question(text: str, session: Optional[dict] = None, language: str = "en") -> str:
    """Every listing reply ends with exactly one next question."""
    session = session if isinstance(session, dict) else {}
    reply = str(text or "").strip()
    if not reply or session.get("handover_event_fired"):
        return reply
    if not re.search(
        r"here are matching listings|berikut ialah hartanah yang sepadan|以下是符合的房产|"
        r"i do not have a matching listing|saya belum ada hartanah|暂时没有",
        reply,
        re.IGNORECASE,
    ):
        return reply
    if (reply.endswith("?") or reply.endswith("？")) and reply.count("?") + reply.count("？") == 1:
        return reply
    body = re.sub(r"[^.。!！]*[?？]\s*$", "", reply).strip() or reply
    collected = session.get("collected_data") if isinstance(session.get("collected_data"), dict) else {}
    role = str(collected.get("customer_category") or "buyer")
    lang = language if language in {"en", "ms", "zh"} else "en"
    from app.services.qualification_questions import next_qualification_question
    from app.services.agent_logic import LISTING_SELECTOR_QUESTION

    key, question = next_qualification_question(role, collected, lang, last_key=None, advance=False)
    if not question:
        question = LISTING_SELECTOR_QUESTION.get(lang, LISTING_SELECTOR_QUESTION["en"])
        key = "listing_choice"
    session["last_asked_field"] = key
    return f"{body} {question}".strip()


def _photo_or_card_turn(session: dict, turn_text: str) -> bool:
    """A photo, a business card, or a photo-pending turn is not an intake turn."""
    turn = str(turn_text or "")
    low = turn.lower()
    if any(marker in low for marker in ("business card", "kad nama", "名片")):
        return True
    if "name card" in low and "no name card" not in low and (
        _turn_has_image(turn) or "photo shows" in low
    ):
        return True
    if _turn_has_image(turn):
        return True
    return bool(session.get("photo_invite_sent")) and " ".join(low.split()) in {
        "sure", "ok", "okay", "yes", "ya", "boleh", "好", "好的",
    }


def _business_card_reply(language: str) -> str:
    return {
        "ms": "Terima kasih, saya nampak kad nama itu. Saya sudah catat butiran hubungan.",
        "zh": "谢谢，我看到这张名片了。我已经记下联系资料。",
    }.get(language, "Thanks, I can see the business card. I have noted the contact details.")


def _photo_turn_reply(reply: str, session: dict, language: str, turn_text: str, photo_ack: str) -> str:
    """Photo and business-card turns keep the photo reply and do not add a qualification question."""
    if photo_ack:
        return photo_ack
    low_turn = str(turn_text or "").lower()
    card = any(marker in low_turn for marker in ("business card", "name card", "kad nama", "名片")) or bool(
        session.get("business_card_turn")
    )
    if card:
        ack = _business_card_reply(language)
        if session.get("handover_event_fired") or session.get("photo_no_match"):
            return ack
        question = _card_followup_question(session, language)
        if question and question not in ack:
            return f"{ack} {question}".strip()
        return ack
    return str(reply or "").strip()


def _card_followup_question(session: dict, language: str) -> str:
    """Next tenant step, or the unanswered question from the previous turn."""
    collected = session.get("collected_data") if isinstance(session.get("collected_data"), dict) else {}
    role = str(session.get("persona_locked") or collected.get("customer_category") or "").strip().lower()
    if role == "renter":
        role = "tenant"
    if role not in {"tenant", "buyer", "seller", "landlord", "agent"}:
        return ""
    from app.services.qualification_questions import _steps_for, next_qualification_question

    lang = language if language in {"en", "ms", "zh"} else "en"
    last_key = session.get("last_asked_field")
    counts = session.setdefault("question_ask_counts", {})
    if last_key:
        for step in _steps_for(role, collected):
            if step["key"] == last_key and not step["met"](collected):
                question = step.get(lang) or step.get("en") or ""
                asked = int(counts.get(last_key) or 0)
                if question and asked < 2:
                    return question
                break
    key, question = next_qualification_question(role, collected, lang, last_key=last_key, advance=False)
    if question and int(counts.get(key) or 0) < 2:
        session["last_asked_field"] = key
        return question
    return ""


def ensure_ambiguous_role_question(text: str, session: Optional[dict] = None, language: str = "en", turn_text: str = "") -> str:
    """An unknown role hears buy-or-rent, not sale listings and a budget question."""
    session = session if isinstance(session, dict) else {}
    reply = str(text or "").strip()
    collected = session.get("collected_data") if isinstance(session.get("collected_data"), dict) else {}
    role = str(session.get("persona_locked") or collected.get("customer_category") or "").strip().lower()
    if role or session.get("handover_event_fired"):
        return reply
    if not re.search(
        r"budget|bajet|预算|matching listing|here are matching|berikut ialah|以下是符合",
        reply,
        re.IGNORECASE,
    ):
        return reply
    return {
        "ms": "Adakah anda mahu membeli atau menyewa?",
        "zh": "您是想买还是想租？",
    }.get(language, "Are you looking to buy or to rent?")


def tenant_budget_invariant(text: str, session: Optional[dict] = None, turn_text: str = "") -> str:
    """A tenant with Step 2 or Step 3 still open must not hear a budget ask."""
    session = session if isinstance(session, dict) else {}
    reply = str(text or "").strip()
    if session.get("handover_event_fired") or _photo_or_card_turn(session, turn_text):
        return reply
    collected = session.get("collected_data") if isinstance(session.get("collected_data"), dict) else {}
    role = str(session.get("persona_locked") or collected.get("customer_category") or "").strip().lower()
    if role not in {"tenant", "renter"}:
        from app.services.role_contract import category_evidence

        role = str(category_evidence(turn_text) or "").strip().lower()
    if role not in {"tenant", "renter"}:
        return reply
    if not re.search(r"budget|bajet|预算|rental budget|monthly rental", reply, re.IGNORECASE) and not _reply_shows_listing(reply):
        return reply
    return ensure_tenant_step_reply(reply, session, session.get("language") or "en", turn_text)


def ensure_reply_has_question(text: str, session: Optional[dict] = None, language: str = "en", turn_text: str = "") -> str:
    """After a sentence is dropped, a reply with no question gets exactly one next question."""
    session = session if isinstance(session, dict) else {}
    reply = str(text or "").strip()
    if not reply or session.get("handover_event_fired"):
        return reply
    if "assigned agent will contact you" in reply.lower() or "mecard.my" in reply:
        return reply
    if _photo_or_card_turn(session, turn_text) or _opening_card(session, turn_text):
        return reply
    if "?" in reply or "？" in reply:
        return reply
    collected = session.get("collected_data") if isinstance(session.get("collected_data"), dict) else {}
    role = str(session.get("persona_locked") or collected.get("customer_category") or "buyer")
    lang = language if language in {"en", "ms", "zh"} else "en"
    from app.services.qualification_questions import next_qualification_question
    from app.services.agent_logic import LISTING_SELECTOR_QUESTION

    key, question = next_qualification_question(role, collected, lang, last_key=None, advance=False)
    if not question:
        question = LISTING_SELECTOR_QUESTION.get(lang, LISTING_SELECTOR_QUESTION["en"])
        key = "listing_choice"
    session["last_asked_field"] = key
    return f"{reply} {question}".strip()


def ensure_tenant_step_reply(text: str, session: Optional[dict] = None, language: str = "en", turn_text: str = "") -> str:
    """A tenant hears the next signed step, and not budget, before Step 2 and Step 3 are answered."""
    session = session if isinstance(session, dict) else {}
    reply = str(text or "").strip()
    if _photo_or_card_turn(session, turn_text) or session.get("handover_event_fired"):
        return reply
    collected = session.get("collected_data") if isinstance(session.get("collected_data"), dict) else {}
    role = str(session.get("persona_locked") or collected.get("customer_category") or "").strip().lower()
    if role not in {"tenant", "renter"}:
        from app.services.role_contract import category_evidence

        role = str(category_evidence(turn_text) or "").strip().lower()
    if role not in {"tenant", "renter"}:
        return reply
    from app.services.qualification_questions import next_qualification_question

    lang = language if language in {"en", "ms", "zh"} else "en"
    asked = dict(collected)
    if not asked.get("property_type") and re.search(r"\bhouses?\b|\brumah\b|住宅|房子", turn_text or "", re.IGNORECASE):
        asked["property_type"] = "House"
    if not asked.get("location"):
        from app.services.role_contract import stated_towns

        towns = stated_towns(turn_text or "")
        if towns:
            asked["location"] = towns[0]
    key, question = next_qualification_question("tenant", asked, lang, last_key=None, advance=False)
    if not question or key in {"budget", "monthly_budget", "rent_budget"}:
        return reply
    asks_budget = bool(re.search(
        r"budget|bajet|预算|monthly budget|rental budget|preferred monthly|"
        r"bajet sewa|bajet sewaan|sewa bulanan|sewaan bulanan",
        reply,
        re.IGNORECASE,
    ))
    shows_listing = _reply_shows_listing(reply)
    if asks_budget or shows_listing or question not in reply:
        session["last_asked_field"] = key
        kept = _kept_customer_answer(reply, turn_text, lang, session)
        if kept:
            return f"{kept} {question}".strip()
        return question
    return reply


def _reply_shows_listing(reply: str) -> bool:
    return bool(re.search(
        r"here are matching listings|berikut ialah hartanah|以下是符合的房产|以下是|"
        r"RM\s*\d|semi-d|taman mutiara|for rent|"
        r"目前在.{0,24}有|"
        r"(?:店面|店屋|单位|房子|转角店).{0,40}出租|"
        r"出租.{0,40}(?:店面|店屋|单位|房子|Prime Spot|Bentong Prima)",
        reply or "",
        re.IGNORECASE,
    ))


def _customer_asked_question(turn_text: str) -> bool:
    from app.services.qualification_questions import customer_asked_question

    return customer_asked_question(turn_text)


def _side_question_ack_allowed(session: dict, turn_text: str) -> bool:
    """Canned side-question acks are not for the opening enquiry or a step answer."""
    from app.services.qualification_questions import is_side_question
    from app.services.role_contract import category_evidence

    if not session.get("qualification_active") and not session.get("last_asked_field"):
        return False
    if category_evidence(turn_text):
        return False
    if re.search(r"\b(?:rent|sewa|buy|beli|lease)\b|租|买|出租", turn_text or "", re.IGNORECASE):
        return False
    pending = session.get("last_asked_field") or session.get("qualification_last_key")
    return is_side_question(turn_text, pending)


def _kept_customer_answer(reply: str, turn_text: str, language: str, session: Optional[dict] = None) -> str:
    """Keep a short answer to the customer's question, without a budget ask or a listing line."""
    session = session if isinstance(session, dict) else {}
    if not _customer_asked_question(turn_text):
        return ""
    sentences = [part.strip() for part in re.split(r"(?<=[?？.。!！])\s+", str(reply or "")) if part.strip()]
    kept = []
    for sentence in sentences:
        if "?" in sentence or "？" in sentence:
            continue
        if re.search(r"budget|bajet|预算", sentence, re.IGNORECASE) or _reply_shows_listing(sentence):
            continue
        if not _kept_sentence_fits_question(sentence, turn_text, session):
            continue
        kept.append(sentence)
        if len(kept) == 2:
            break
    if kept:
        return " ".join(kept)
    if not _side_question_ack_allowed(session, turn_text):
        return ""
    return {
        "ms": "Soalan yang baik, pasukan akan sahkan perkara itu untuk anda.",
        "zh": "这个问题很好，团队会为您确认。",
    }.get(language, "Good question, the team will confirm that for you.")


def _kept_sentence_fits_question(sentence: str, turn_text: str, session: dict) -> bool:
    """Keep a side-question sentence only when it answers the question and stays in the grounded town."""
    from app.services.role_contract import stated_towns

    collected = session.get("collected_data") if isinstance(session.get("collected_data"), dict) else {}
    grounded = str(collected.get("location") or collected.get("buyer_location") or "").strip().lower()
    named = [town.lower() for town in stated_towns(sentence)]
    if re.search(r"\bbera\b", sentence or "", re.IGNORECASE):
        named.append("bera")
    if named and (not grounded or any(town not in grounded and grounded not in town for town in named)):
        return False
    if re.search(
        r"rumah teres|taman |semi-d|shop ?lot|listing|hartanah|店面|店屋|RM\s*\d",
        sentence or "",
        re.IGNORECASE,
    ):
        return False
    topics = (
        ("school", "sekolah", "学校"),
        ("hospital", "hospital", "医院"),
        ("shop", "kedai", "店"),
        ("clinic", "klinik", "诊所"),
        ("market", "pasar", "市场"),
    )
    question = str(turn_text or "").lower()
    answer = str(sentence or "").lower()
    asked = [group for group in topics if any(word in question for word in group)]
    if not asked:
        return False
    return any(any(word in answer for word in group) for group in asked)


def apply_question_ask_cap(reply: str, session: Optional[dict] = None, language: str = "en") -> str:
    """A qualification question may be asked twice in total, including the original ask."""
    session = session if isinstance(session, dict) else {}
    text = str(reply or "").strip()
    if not text or session.get("handover_event_fired"):
        return text
    collected = session.get("collected_data") if isinstance(session.get("collected_data"), dict) else {}
    role = str(session.get("persona_locked") or collected.get("customer_category") or "").strip().lower()
    if role == "renter":
        role = "tenant"
    if role not in {"tenant", "buyer", "seller", "landlord", "agent"}:
        return text
    from app.services.qualification_questions import _steps_for, next_qualification_question

    lang = language if language in {"en", "ms", "zh"} else "en"
    matched_key = None
    matched_question = ""
    for step in _steps_for(role, collected):
        question = step.get(lang) or step.get("en") or ""
        stem = question.split("?")[0].split("？")[0].strip()
        if stem and stem.lower() in text.lower():
            matched_key = step["key"]
            matched_question = question
            break
    if not matched_key and re.search(r"\butilities\b|\butiliti\b|公用设施", text, re.IGNORECASE):
        matched_key = "utilities"
        matched_question = "Which utilities do you need?"
    if not matched_key:
        return text
    counts = session.setdefault("question_ask_counts", {})
    seen = session.setdefault("_question_asks_this_turn", [])
    already = matched_key in seen
    if not already and int(counts.get(matched_key) or 0) >= 2:
        stripped = text.replace(matched_question, "").strip()
        if matched_question not in text:
            stem = matched_question.split("?")[0].strip()
            stripped = re.sub(re.escape(stem) + r"[^?？]*[?？]", "", text, flags=re.IGNORECASE).strip()
        key, question = next_qualification_question(role, collected, lang, last_key=matched_key, advance=False)
        if question and int(counts.get(key) or 0) < 2 and key != matched_key:
            session["last_asked_field"] = key
            counts[key] = int(counts.get(key) or 0) + 1
            seen.append(key)
            return f"{stripped} {question}".strip()
        if stripped:
            return stripped
        if _photo_or_card_turn(session, ""):
            return _business_card_reply(lang)
        return "Thanks, I have noted that."
    if not already:
        counts[matched_key] = int(counts.get(matched_key) or 0) + 1
        seen.append(matched_key)
    return text


def enforce_signed_line_invariant(text: str, session: Optional[dict] = None) -> str:
    """The signed line may leave only after a handover event on this conversation."""
    session = session if isinstance(session, dict) else {}
    reply = str(text or "")
    if "assigned agent will contact you" not in reply.lower():
        return reply
    if session.get("handover_event_fired"):
        return reply
    cleaned = re.sub(
        r"(?i)(?:the )?assigned agent will contact you as soon as possible\.?",
        "",
        reply,
    ).strip()
    return cleaned or fallback_next_question(session)


def close_intake_reply(text: str, session: Optional[dict] = None, turn_text: str = "") -> str:
    """A non-handover intake reply ends with one next question, a handover, or a direct answer."""
    session = session if isinstance(session, dict) else {}
    reply = str(text or "").strip()
    if session.get("is_paused"):
        return reply
    if session.get("handover_event_fired"):
        return reply
    if "assigned agent will contact you" in reply.lower():
        reply = re.sub(
            r"(?i)(?:the )?assigned agent will contact you as soon as possible\.?",
            "",
            reply,
        ).strip()
    reply = re.sub(r"(?i)[^.?!？]*\bi will review\b[^.?!？]*[.!]?", "", reply).strip()
    if "mecard.my" in reply or "Personal Buyer" in reply:
        if "?" not in reply and "？" not in reply:
            pass
        else:
            return reply
    if "photo" in reply.lower() or "gambar" in reply.lower() or "照片" in reply:
        return reply
    listing_ask = bool(re.search(r"info|介绍|资料|maklumat|listing|\?", str(turn_text or ""), re.IGNORECASE) or "？" in str(turn_text or ""))
    if ("?" in str(turn_text or "") or "？" in str(turn_text or "")) and not listing_ask:
        return reply
    ack_only = " ".join(reply.split()).lower() in {
        "thanks, i have noted that.",
        "thanks, noted.",
        "thanks, i have noted those details.",
    }
    if ("?" in reply or "？" in reply) and reply.lower().rstrip().endswith("thanks, i have noted that."):
        reply = re.sub(r"\s*Thanks, I have noted that\.\s*$", "", reply, flags=re.IGNORECASE).strip()
    if ("?" in reply or "？" in reply) and not ack_only:
        previous = str(session.get("last_question_text") or "").strip()
        asked = _trailing_question(reply)
        previous_question = _trailing_question(previous) or previous
        if previous_question and asked and asked == previous_question:
            reply = reply.replace(asked, _rephrase_question(session.get("last_asked_field"), session.get("language") or "en", asked))
        session["last_question_text"] = _trailing_question(reply) or asked
        return reply
    collected = session.get("collected_data") if isinstance(session.get("collected_data"), dict) else {}
    role = str(collected.get("customer_category") or "buyer")
    from app.services.qualification_questions import next_qualification_question

    key, question = next_qualification_question(
        role,
        collected,
        session.get("language") or "en",
        last_key=session.get("previous_asked_field") or session.get("last_asked_field"),
        advance=False,
    )
    if question and (ack_only or not reply):
        session["last_asked_field"] = key
        lead = reply if ack_only else ""
        return f"{lead} {question}".strip()
    if question:
        previous = str(session.get("last_question_text") or "").strip()
        if previous and question.strip() == previous:
            question = _rephrase_question(key, session.get("language") or "en", question)
        session["last_asked_field"] = key
        session["last_question_text"] = question
        if not reply or reply.lower().startswith("stub"):
            return question
        if str(turn_text or "").strip() and "?" not in reply and "？" not in reply and "mecard.my" not in reply:
            return f"{reply} {question}".strip()
    return reply or question or reply


def _trailing_question(text: str) -> str:
    """The final question sentence, not the listing text in front of it."""
    match = re.search(r"([^?？.。]*[?？])\s*$", str(text or "").strip())
    return match.group(1).strip() if match else ""


def _rephrase_question(key: Optional[str], language: str, original: str) -> str:
    variants = {
        "asking_price": {
            "en": "Could you share the monthly rent you hope to get?",
            "ms": "Boleh kongsikan sewa bulanan yang anda harapkan?",
            "zh": "可以告诉我您希望的每月租金吗？",
        },
        "budget": {
            "en": "What budget should I use for the search?",
            "ms": "Bajet yang perlu saya gunakan untuk carian ini?",
            "zh": "我应该按哪个预算来找？",
        },
        "location": {
            "en": "Which town should I search in?",
            "ms": "Bandar mana yang perlu saya cari?",
            "zh": "我应该在哪个城镇查找？",
        },
    }
    chosen = (variants.get(key or "") or {}).get(language) or (variants.get(key or "") or {}).get("en")
    return chosen or original


def suppress_repeated_questions(text: str, session: Optional[dict] = None) -> str:
    """Drop a question about a field already filled or asked on the previous turn."""
    session = session if isinstance(session, dict) else {}
    collected = session.get("collected_data") if isinstance(session.get("collected_data"), dict) else {}
    previous = session.get("previous_asked_field")
    filled = {
        "location": bool(collected.get("location") or collected.get("buyer_location")),
        "budget": bool(collected.get("budget") or collected.get("buyer_budget") or collected.get("rent_budget")),
        "timeline": bool(collected.get("selling_timeline") or collected.get("available_from")),
        "agency": bool(collected.get("company_name")),
        "asking_price": bool(collected.get("expected_rent") or collected.get("asking_price")),
        "owner_role": bool(collected.get("ownership_status")),
        "agency_card": bool(collected.get("agency_card_answered") or collected.get("agency_card")),
        "listing_link": bool(collected.get("listing_link_answered") or collected.get("property_of_interest")),
    }
    kept = []
    dropped = False
    dropped_field = None
    for sentence in re.split(r"(?<=[?？.])\s+", str(text or "")):
        low = sentence.lower()
        field = None
        if "?" in sentence or "？" in sentence:
            for key, needles in _QUESTION_FIELDS:
                if any(needle in low or needle in sentence for needle in needles):
                    field = key
                    break
        if field and (filled.get(field) or field == previous):
            dropped = True
            dropped_field = field
            continue
        if dropped and re.match(r"^(?:for example|contohnya|例如)\b", sentence.strip(), re.IGNORECASE):
            continue
        if sentence.strip():
            kept.append(sentence.strip())
    cleaned = " ".join(kept).strip()
    if dropped:
        logger.info("question_suppressed")
        try:
            from app.services.chatwoot import _simulator_capture

            _simulator_capture("question_suppressed")
        except Exception:
            pass
        if "?" not in cleaned and "？" not in cleaned:
            from app.services.qualification_questions import next_qualification_question

            role = str(collected.get("customer_category") or "buyer")
            listing_reply = bool(re.search(
                r"here are matching listings|berikut ialah hartanah yang sepadan|以下是符合的房产|"
                r"i do not have a matching listing|saya belum ada hartanah|暂时没有",
                cleaned,
                re.IGNORECASE,
            ))
            _key, question = next_qualification_question(
                role,
                collected,
                session.get("language") or "en",
                last_key=None if listing_reply else previous,
                advance=False,
            )
            # A listing answer still ends with one next question, even when
            # that same missing field was asked on the previous turn.
            if question and (_key != previous or listing_reply):
                cleaned = f"{cleaned} {question}".strip()
                session["last_asked_field"] = _key
    return cleaned or str(text or "")


PHOTO_ALERT_DEDUPE_SECONDS = 24 * 60 * 60
PHOTO_HANDOVER_LABELS = ("photo-needs-agent", "handover_initiated")


def _temp_rank(value: str) -> int:
    return {"cold": 0, "warm": 1, "hot": 2}.get(str(value or "").strip().lower(), -1)


def _canonical_temp(value: str) -> str:
    cleaned = str(value or "").strip().lower()
    return {"hot": "Hot", "warm": "Warm", "cold": "Cold"}.get(cleaned, str(value or ""))


def _stored_lead_temp(session: dict, customer: Any) -> str:
    meta = getattr(customer, "metadata_json", None) if customer is not None else None
    if not isinstance(meta, dict):
        meta = {}
    for source in (
        (session or {}).get("lead_temp"),
        (session or {}).get("locked_lead_temp"),
        meta.get("lead_temp"),
    ):
        if source:
            return str(source)
    return ""


def cap_unmatched_sign_temperature(lead_temp: str, photo_no_match: bool) -> str:
    """An unmatched sign stays Warm. A filled name plus town must not make it Hot."""
    if photo_no_match and str(lead_temp or "").lower() == "hot":
        return "Warm"
    return lead_temp


def photo_admin_alert_skipped(alerted_at, handover_in_place, now=None) -> bool:
    """Skip a second admin template only when the last alert is recent and the handover stuck.

    A stale flag from an earlier photo, or a handover that never landed, must not skip.
    """
    if not handover_in_place or not alerted_at:
        return False
    now = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        parsed = datetime.datetime.fromisoformat(str(alerted_at))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)
    return (now - parsed).total_seconds() < PHOTO_ALERT_DEDUPE_SECONDS


_UNAVAILABLE_MESSAGE = "This message is unavailable."
_UNAVAILABLE_MARKERS = (
    "this message is unavailable.",
    "message content unavailable",
    "this message was deleted",
)


def unavailable_reason(message: Any) -> str:
    """Short reason code. Never the message body."""
    if not isinstance(message, dict):
        return "unknown"
    attrs = message.get("content_attributes") or {}
    if isinstance(attrs, dict) and attrs.get("deleted"):
        return "deleted"
    if isinstance(attrs, dict) and attrs.get("is_unsupported"):
        return "unsupported"
    content = str(message.get("content") or "").strip().lower()
    if content == "this message is unavailable.":
        return "placeholder"
    if "message content unavailable" in content:
        return "content_unavailable"
    if "this message was deleted" in content:
        return "deleted_text"
    return "unavailable"


def message_is_unavailable(message: Any) -> bool:
    """WhatsApp placeholder the model and the handover note must not see."""
    if not isinstance(message, dict):
        return False
    attrs = message.get("content_attributes") or {}
    if isinstance(attrs, dict) and (attrs.get("is_unsupported") or attrs.get("deleted")):
        return True
    content = str(message.get("content") or "").strip()
    if not content:
        return False
    from app.services.phase0_flags import unavailable_placeholder_enabled

    if not unavailable_placeholder_enabled():
        return content == _UNAVAILABLE_MESSAGE
    lowered = content.lower()
    return any(marker in lowered for marker in _UNAVAILABLE_MARKERS)


def customer_text_for_note(messages) -> str:
    """Customer words from the batch, with vision notes and placeholders removed."""
    parts = []
    for message in messages or []:
        if not isinstance(message, dict) or message_is_unavailable(message):
            continue
        cleaned = strip_vision_artifacts(str(message.get("content") or ""))
        if cleaned:
            parts.append(cleaned)
    return " ".join(parts).strip()


def _note_clause(value: str) -> str:
    """One trailing period. A value that already ends a sentence is left as it is."""
    text = re.sub(r"\s+", " ", (value or "").strip()) or "none"
    text = re.sub(r"\.{2,}", ".", text)
    if text[-1] in ".!?":
        return text
    return text + "."


def build_photo_handover_note(turn_text: str, messages, reject_reason: str) -> str:
    """Private note: OCR only in Sign text, customer questions on their own line.

    Two or more photos are labelled Sign 1 / Sign 2 instead of one merged line.
    """
    segments = photo_show_segments(turn_text or "")
    if not segments:
        body = photo_shows_body(turn_text or "")
        if body:
            segments = [body]
    if len(segments) > 1:
        sign = " ".join(
            f"Sign {index}: {_note_clause(segment)}"
            for index, segment in enumerate(segments, 1)
        )
    else:
        sign = f"Sign text: {_note_clause(segments[0] if segments else '')}"
    customer = customer_text_for_note(messages)
    phones = note_phone_runs(" ".join(segments))
    return (
        f"Caption-less sign photo needs an agent. reason={reject_reason}. "
        f"{sign} "
        f"Customer text: {_note_clause(customer)} "
        f"Phones: {_note_clause(', '.join(phones) if phones else '')}"
    )


TIMEOUT_SECONDS = 10

PHOTO_DOWNLOAD_FALLBACK = (
    "Sorry, I couldn't open the photo you sent. Please send the photo again."
)

REQUIRED_PERSONA_KEYS = {
    "buyer": ["name", "buyer_location", "buyer_property_type", "buyer_budget", "purchase_entity"],
    "seller": ["name", "is_owner", "property_type", "location", "asking_price"],
    "tenant": ["name", "current_location", "property_type", "budget", "use_type"],
    "landlord": ["name", "is_owner", "property_type", "location", "expected_rental"],
    "agent": ["name", "company_name", "coverage_area", "collaboration_type"],
    "bank valuer": ["customer_name", "property_address", "property_type", "contact_phone"],
}

PERSONA_ALIAS_MAP = {
    "location": ["seller_location", "buyer_location", "current_location", "coverage_area"],
    "current_location": ["location", "buyer_location", "coverage_area"],
    "buyer_location": ["location", "current_location"],
    "seller_location": ["location"],
    "property_type": ["seller_property_type", "buyer_property_type"],
    "buyer_property_type": ["property_type"],
    "seller_property_type": ["property_type"],
    "budget": ["buyer_budget", "expected_rental", "max_price"],
    "buyer_budget": ["budget", "max_price"],
    "asking_price": ["seller_asking_price"],
    "expected_rental": ["budget", "asking_price"],
}

PROCESSING_ERROR_FALLBACK = (
    "Sorry, something went wrong on our side. Please send your message again, "
    "or we'll get back to you shortly."
)

PLACEHOLDER_FIELD_VALUES = {
    "property inquiry",
    "to be advised",
    "pahang (to be advised)",
    "not specified",
    "general inquiry",
    "n/a",
    "none",
    "null",
    "unknown",
}


def _attachment_filename(attachment: Dict[str, Any]) -> str:
    """Best-effort filename from Chatwoot attachment fields or the data_url path."""
    for key in ("data_file_name", "file_name", "filename", "title"):
        value = attachment.get(key)
        if value:
            return str(value)
    data_url = str(attachment.get("data_url") or "")
    name = urllib.parse.urlsplit(data_url).path.rstrip("/").split("/")[-1]
    return urllib.parse.unquote(name) if name else ""


def _batch_language(messages) -> str:
    from app.services.system_prompts import detect_customer_language

    text = " ".join(
        str((item or {}).get("content") or "")
        for item in (messages or [])
        if isinstance(item, dict)
    )
    detected = detect_customer_language(text)
    return detected if detected in {"en", "ms", "zh"} else "en"


def _result_language(agent_result) -> str:
    session = (agent_result or {}).get("updated_session") if isinstance(agent_result, dict) else None
    language = session.get("language") if isinstance(session, dict) else None
    return language if language in {"en", "ms", "zh"} else "en"


class ConversationQueueProcessor:
    """
    Modular domain service that processes batched messages from Redis queues,
    orchestrating multimodal processing, agent state machines, and downstream dispatches.
    """

    def __init__(
        self,
        celery_task: Optional[Any] = None,
        redis_client: Optional[Any] = None,
        session_factory: Optional[Any] = None,
        timeout_seconds: int = TIMEOUT_SECONDS,
    ):
        self.celery_task = celery_task
        self.timeout_seconds = timeout_seconds
        self.session_factory = session_factory or SessionLocal

        if redis_client is not None:
            self.redis_client = redis_client
        else:
            redis_host = os.getenv("REDIS_HOST", "redis")
            redis_port = int(os.getenv("REDIS_PORT", "6379"))
            self.redis_client = redis.Redis(host=redis_host, port=redis_port, db=0)

        self._fetched_messages: List[Dict[str, Any]] = []
        self._fetched_batch_count = 0
        self._fetched_conversation_id: Optional[int] = None
        self._manual_bypass = False
        self._reply_claimed = False
        self._local_owner_id: Optional[str] = None

    def check_debounce(
        self, conversation_id: int, task_scheduled_time: float
    ) -> Optional[Dict[str, Any]]:
        """
        Verifies if the user is still active within the debounce window.
        Returns a defer/skip dictionary if active or missing timestamp, or None to continue.
        """
        active_key = f"convo_active_{conversation_id}"
        last_active_raw = self.redis_client.get(active_key)

        if not last_active_raw:
            logger.info(f"Conversation {conversation_id} has no active timestamp. Skipping.")
            return {"status": "skipped", "reason": "no active timestamp"}

        last_active = float(last_active_raw)
        current_time = time.time()
        time_since_active = current_time - last_active

        if time_since_active < self.timeout_seconds:
            wait_time = int(self.timeout_seconds - time_since_active) + 1
            logger.info(
                f"User is still active in conversation {conversation_id}. Rescheduling for {wait_time}s."
            )
            if self.celery_task and hasattr(self.celery_task, "apply_async"):
                self.celery_task.apply_async(
                    args=[conversation_id, task_scheduled_time], countdown=wait_time
                )
            return {"status": "deferred", "reason": "user still active"}

        return None

    def check_master_ai_enabled(self, conversation_id: int) -> bool:
        """
        Checks whether Master AI toggle is active. If disabled, flushes queue and returns False.
        """
        try:
            from app.api.settings import get_system_toggle
            master_ai_enabled = get_system_toggle("master_ai_enabled", default=True)
        except Exception:
            master_ai_raw = self.redis_client.get("master_ai_enabled")
            master_ai_enabled = (
                master_ai_raw.decode("utf-8") == "true" if master_ai_raw else True
            )

        if not master_ai_enabled:
            logger.info(
                f"Master AI Toggle is OFF. Skipping conversation {conversation_id} and clearing queue."
            )
            try:
                toggle_typing_status(conversation_id, "off")
            except Exception:
                pass
            queue_key = f"convo_queue_{conversation_id}"
            try:
                self.redis_client.delete(queue_key)
            except Exception:
                pass
            return False

        return True

    def _processing_owner_id(self) -> str:
        """Celery retries keep the same task id, so the retry can re-enter its own lock."""
        request = getattr(self.celery_task, "request", None)
        task_id = getattr(request, "id", None) if request is not None else None
        if task_id:
            return str(task_id)
        if not self._local_owner_id:
            self._local_owner_id = f"inline-{id(self)}"
        return self._local_owner_id

    def release_processing_lock(self, conversation_id: Optional[int] = None) -> None:
        conv_id = conversation_id if conversation_id is not None else self._fetched_conversation_id
        if conv_id is None:
            return
        lock_key = f"convo_processing_{conv_id}"
        try:
            current = self.redis_client.get(lock_key)
        except Exception:
            return
        current_id = current.decode("utf-8") if isinstance(current, bytes) else (current or "")
        if current_id == self._processing_owner_id():
            try:
                self.redis_client.delete(lock_key)
            except Exception:
                pass

    def fetch_queued_messages(self, conversation_id: int) -> Optional[List[Dict[str, Any]]]:
        """
        Read the queued batch without deleting it.

        Deletion used to happen here, so a later DB timeout retried against an
        empty list and the customer's photo was gone. The batch stays until
        acknowledge_fetched_batch(). Messages RPUSHed during processing remain
        at the tail. A per-conversation lock stops a second task from sending
        a second reply for the same batch; Celery retries share the task id
        and are allowed back in.
        """
        queue_key = f"convo_queue_{conversation_id}"
        lock_key = f"convo_processing_{conversation_id}"
        task_id = self._processing_owner_id()

        existing = self.redis_client.get(lock_key)
        existing_id = existing.decode("utf-8") if isinstance(existing, bytes) else (existing or "")
        self._fetch_skip_reason = ""
        if existing_id and existing_id != task_id:
            logger.info(
                "Conversation %s is already being processed. Skipping.",
                conversation_id,
            )
            self._fetch_skip_reason = "processing_lock"
            return None
        if not existing_id:
            locked = self.redis_client.set(lock_key, task_id, nx=True, ex=300)
            if not locked:
                logger.info(
                    "Conversation %s processing lock was taken concurrently. Skipping.",
                    conversation_id,
                )
                self._fetch_skip_reason = "processing_lock"
                return None
        else:
            try:
                self.redis_client.expire(lock_key, 300)
            except Exception:
                pass

        raw_messages = self.redis_client.lrange(queue_key, 0, -1) or []
        if not raw_messages:
            logger.info(f"Queue for conversation {conversation_id} is empty. Skipping.")
            self._fetched_messages = []
            self._fetched_batch_count = 0
            self._fetched_conversation_id = conversation_id
            self.release_processing_lock(conversation_id)
            return None

        messages = []
        for msg in raw_messages:
            if isinstance(msg, bytes):
                msg = msg.decode("utf-8")
            messages.append(json.loads(msg))
        self._fetched_messages = messages
        self._fetched_batch_count = len(messages)
        self._fetched_conversation_id = conversation_id
        logger.info(f"Aggregating {len(messages)} messages for conversation {conversation_id}")
        return messages

    def acknowledge_fetched_batch(self) -> int:
        """
        Drop only the prefix that was read. Newer RPUSH messages stay in order.
        Returns how many messages were left behind.
        """
        conv_id = self._fetched_conversation_id
        count = int(self._fetched_batch_count or 0)
        remaining = 0
        if conv_id is not None and count > 0:
            queue_key = f"convo_queue_{conv_id}"
            self.redis_client.ltrim(queue_key, count, -1)
            remaining = int(self.redis_client.llen(queue_key) or 0)
            if remaining <= 0:
                self.redis_client.delete(queue_key)
                self.redis_client.delete(f"convo_active_{conv_id}")
                remaining = 0
        self._fetched_batch_count = 0
        self._fetched_messages = []
        self.release_processing_lock(conv_id)
        if remaining and conv_id is not None and self.celery_task and hasattr(self.celery_task, "apply_async"):
            try:
                self.celery_task.apply_async(
                    args=[conv_id, time.time()],
                    countdown=self.timeout_seconds,
                )
            except Exception as exc:
                logger.warning(
                    "Could not schedule follow-up for conversation %s: %s",
                    conv_id,
                    exc,
                )
        return remaining

    @staticmethod
    def should_acknowledge(status: Optional[str], reason: Optional[str]) -> bool:
        if status in {"success", "fallback_sent"}:
            return True
        if status == "skipped" and reason in {
            "bypass_ai is true",
            "empty aggregated input",
            "attachment download failed",
            "human_takeover_pause",
            "outbound_blocked",
            "reply_claimed",
        }:
            return True
        return False

    def _batch_fingerprint(self) -> str:
        parts = []
        for msg in self._fetched_messages or []:
            if isinstance(msg, dict) and msg.get("id") is not None:
                parts.append(str(msg.get("id")))
            else:
                parts.append(json.dumps(msg, sort_keys=True, default=str)[:180])
        raw = "|".join(parts) or "empty"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def _claim_public_reply(self, conversation_id: int) -> bool:
        key = f"convo_reply_once_{conversation_id}_{self._batch_fingerprint()}"
        self._reply_guard_key = key
        claimed = bool(self.redis_client.set(key, "1", nx=True, ex=86400))
        return claimed

    def _release_public_reply(self) -> None:
        self._reply_claimed = False
        key = getattr(self, "_reply_guard_key", None)
        if not key:
            return
        try:
            self.redis_client.delete(key)
        except Exception:
            pass

    def _fallback_allowed(self, conversation_id: int) -> bool:
        if self._manual_bypass or self._reply_claimed:
            return False
        try:
            from app.api.settings import get_system_toggle
            if not get_system_toggle("master_ai_enabled", default=True):
                logger.info(
                    "Skipping error fallback for conversation %s because master AI is off.",
                    conversation_id,
                )
                return False
        except Exception as exc:
            logger.warning(
                "Could not read master AI toggle before fallback for %s: %s",
                conversation_id,
                exc,
            )
        return True

    def fail_unrecoverable(self, conversation_id: int, exc: BaseException) -> Dict[str, Any]:
        """
        Retries are exhausted. Tell the customer once, turn typing off, and
        drop this batch so a later task cannot answer it a second time.
        """
        batch_size = int(self._fetched_batch_count or 0)
        logger.error(
            "Unrecoverable conversation processing failure conversation_id=%s batch_size=%s error=%s",
            conversation_id,
            batch_size,
            exc,
        )
        sent = False
        if batch_size and self._fallback_allowed(conversation_id):
            guard = f"convo_error_fallback_{conversation_id}_{self._batch_fingerprint()}"
            try:
                first = bool(self.redis_client.set(guard, "1", nx=True, ex=86400))
            except Exception as guard_exc:
                logger.error(
                    "Error-fallback guard failed for conversation %s: %s",
                    conversation_id,
                    guard_exc,
                )
                first = False
            if first:
                try:
                    send_message(conversation_id, PROCESSING_ERROR_FALLBACK)
                    sent = True
                except Exception as send_exc:
                    logger.error(
                        "Failed to send error fallback for conversation %s: %s",
                        conversation_id,
                        send_exc,
                    )
                    try:
                        self.redis_client.delete(guard)
                    except Exception:
                        pass
        try:
            toggle_typing_status(conversation_id, "off")
        except Exception as typing_exc:
            logger.warning(
                "Failed to turn typing off after unrecoverable error for %s: %s",
                conversation_id,
                typing_exc,
            )
        if batch_size:
            try:
                self.acknowledge_fetched_batch()
            except Exception as ack_exc:
                logger.error(
                    "Failed to drop batch after unrecoverable error for %s: %s",
                    conversation_id,
                    ack_exc,
                )
        else:
            self.release_processing_lock(conversation_id)
        return {
            "status": "fallback_sent" if sent else "failed",
            "conversation_id": conversation_id,
            "batch_size": batch_size,
            "fallback_sent": sent,
        }

    def parse_multimodal_content(
        self, messages: List[Dict[str, Any]], conversation_id: int
    ) -> Tuple[str, List[str], Optional[Dict[str, Any]], Dict[str, Any], List[Dict[str, str]]]:
        """
        Parses text, audio attachments (transcription), image attachments (base64),
        and document attachments (extraction & mobile preview).

        Returns attachment download errors as the last element. Each error has
        file_type, filename, and error.
        """
        combined_text = []
        combined_images = []
        contact_info = messages[0].get("sender", {}) if messages else {}
        latest_doc_struct = None
        attachment_errors: List[Dict[str, str]] = []

        for msg_payload in messages:
            if message_is_unavailable(msg_payload):
                from app.services.phase0_flags import unavailable_placeholder_enabled

                if unavailable_placeholder_enabled():
                    logger.info(
                        "unavailable_message conv=%s message_id=%s reason=%s",
                        conversation_id,
                        msg_payload.get("id"),
                        unavailable_reason(msg_payload),
                    )
                continue
            content = msg_payload.get("content", "")
            if content:
                combined_text.append(content)

            attachments = msg_payload.get("attachments") or []
            for attachment in attachments:
                file_type = attachment.get("file_type")
                data_url = attachment.get("data_url")
                filename = _attachment_filename(attachment)

                if file_type == "audio":
                    logger.info("Audio attachment detected. Downloading and transcribing...")
                    try:
                        transcription_text = transcribe_audio(data_url)
                        if transcription_text:
                            combined_text.append(f"[Audio Transcript]: {transcription_text}")
                    except Exception as e:
                        logger.error(
                            "Failed to process audio attachment: file_type=%s filename=%s error=%s",
                            file_type,
                            filename,
                            e,
                        )
                        attachment_errors.append(
                            {"file_type": str(file_type or ""), "filename": filename, "error": str(e)}
                        )

                elif file_type == "image":
                    logger.info("Image attachment detected. Downloading and encoding...")
                    try:
                        img_resp = fetch_chatwoot_attachment(data_url, timeout=30)
                        image_bytes = img_resp.content or b""
                        if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
                            raise ValueError("empty image response")
                        b64_image = base64.b64encode(image_bytes).decode("utf-8")
                        combined_images.append(b64_image)
                    except Exception as e:
                        logger.error(
                            "Failed to process image attachment: file_type=%s filename=%s error=%s",
                            file_type,
                            filename,
                            e,
                        )
                        attachment_errors.append(
                            {"file_type": str(file_type or ""), "filename": filename, "error": str(e)}
                        )

                elif file_type == "file":
                    logger.info("Document/PDF attachment detected.")
                    try:
                        file_name_val = filename
                        content_type_val = attachment.get("content_type", "")
                        extension_val = attachment.get("extension", "")
                        doc_result = extract_text_from_document(
                            data_url,
                            file_name=file_name_val,
                            content_type=content_type_val,
                            extension=extension_val,
                        )
                        doc_text = doc_result.get("text", "")
                        if doc_text:
                            combined_text.append(f"[Document Content]: {doc_text}")

                        doc_struct = doc_result.get("structured_data", {})
                        if doc_struct:
                            latest_doc_struct = doc_struct
                            combined_text.append(
                                f"[Document Analysis & Extracted Particulars]:\n"
                                f"{json.dumps(doc_struct, ensure_ascii=False, indent=2)}"
                            )

                        doc_images = doc_result.get("images", [])
                        if doc_images:
                            logger.info(f"Extracted {len(doc_images)} images from document.")
                            combined_images.extend(doc_images)

                        # Mobile PDF Viewer Fix: Dispatch inline Page-1 JPEG preview and mobile link
                        preview_bytes = doc_result.get("preview_image_bytes")
                        if preview_bytes and conversation_id:
                            try:
                                clean_doc_name = file_name_val or "Document.pdf"
                                backend_public_url = os.getenv(
                                    "BACKEND_PUBLIC_URL", "https://api.bentongland.com.my"
                                ).rstrip("/")
                                encoded_url = urllib.parse.quote(data_url, safe="")
                                mobile_viewer_url = (
                                    f"{backend_public_url}/api/v1/documents/proxy/"
                                    f"{urllib.parse.quote(clean_doc_name)}?url={encoded_url}"
                                )
                                from app.core.security import append_link_token
                                mobile_viewer_url = append_link_token(
                                    mobile_viewer_url, "doc_proxy", data_url
                                )
                                preview_caption = (
                                    f"📄 **Client Document Received**: `{clean_doc_name}`\n"
                                    f"📱 *Mobile Preview (Page 1)* rendered below.\n"
                                    f"🔗 [Open Full PDF in Mobile Browser]({mobile_viewer_url})"
                                )
                                send_message_with_attachment(
                                    conversation_id=conversation_id,
                                    content=preview_caption,
                                    file_name=f"preview_{clean_doc_name}.jpg",
                                    file_content=preview_bytes,
                                    content_type="image/jpeg",
                                    is_private=True,
                                )
                                logger.info(
                                    f"Dispatched inline page 1 preview for {clean_doc_name} to conv {conversation_id}"
                                )
                            except Exception as prev_err:
                                logger.warning(
                                    f"Could not dispatch inline document preview: {prev_err}"
                                )
                    except Exception as e:
                        logger.error(
                            "Failed to extract document text/images: file_type=%s filename=%s error=%s",
                            file_type,
                            filename,
                            e,
                        )
                        attachment_errors.append(
                            {"file_type": str(file_type or ""), "filename": filename, "error": str(e)}
                        )

        final_prompt_text = "\n".join(combined_text).strip()
        if not final_prompt_text and combined_images:
            if is_title_document(latest_doc_struct):
                final_prompt_text = (
                    "[Customer shared a land title or plan. "
                    "Please read the document particulars they sent.]"
                )
            else:
                final_prompt_text = "[Customer sent a photo.]"
            logger.info(f"Synthesized prompt for {len(combined_images)} image attachment(s).")

        return final_prompt_text, combined_images, latest_doc_struct, contact_info, attachment_errors

    def text_with_customer_photo(
        self,
        final_prompt_text: str,
        combined_images: List[str],
        latest_doc_struct: Optional[Dict[str, Any]],
    ) -> str:
        """
        One vision read for a customer photo. Title documents already have a
        structured extract and skip this call. Failure leaves the original text.
        """
        if not combined_images or is_title_document(latest_doc_struct):
            return final_prompt_text
        # One read per image so the handover note can label Sign 1 / Sign 2.
        descriptions = []
        for image in list(combined_images)[:2]:
            try:
                descriptions.append(describe_customer_photos([image]) or "")
            except Exception as exc:
                logger.warning("Photo vision transcription failed: %s", exc)
                descriptions.append("")
        return append_photo_descriptions(final_prompt_text, descriptions)

    def _send_photo_download_fallback(self, conversation_id: int) -> Dict[str, Any]:
        """
        One public reply when attachments were present and none of them decoded.
        Turns typing off and does not call the vision/LLM path.
        """
        try:
            send_message(conversation_id, PHOTO_DOWNLOAD_FALLBACK)
        except Exception as exc:
            logger.error(
                "Failed to send photo retry fallback for conversation %s: %s",
                conversation_id,
                exc,
            )
        try:
            toggle_typing_status(conversation_id, "off")
        except Exception as exc:
            logger.warning(
                "Failed to turn typing status off after photo download fallback: %s",
                exc,
            )
        return {
            "status": "fallback_sent",
            "reason": "attachment download failed",
            "conversation_id": conversation_id,
        }

    def resolve_customer(
        self,
        conversation_id: int,
        contact_info: Dict[str, Any],
        messages: List[Dict[str, Any]],
        latest_doc_struct: Optional[Dict[str, Any]],
    ) -> Tuple[Optional[Any], bool, str, str, Dict[str, Any]]:
        """
        Resolves or creates Customer record, checks bypass_ai, and records document extract metadata.
        Returns (customer, is_bypassed, phone_number, contact_name, metadata).
        """
        contact_name = contact_info.get("name", "Unknown")
        email = contact_info.get("email")

        first_msg = messages[0] if messages else {}
        convo_data = first_msg.get("conversation", {}) if isinstance(first_msg, dict) else {}
        if not isinstance(convo_data, dict):
            convo_data = {}
        identity = resolve_contact_identity(
            sender=contact_info if isinstance(contact_info, dict) else {},
            conversation=convo_data,
            conversation_id=conversation_id,
            inbox_id=(
                (first_msg.get("inbox") or {}).get("id")
                if isinstance(first_msg, dict) and isinstance(first_msg.get("inbox"), dict)
                else convo_data.get("inbox_id")
            ),
        )
        meta_sender = convo_data.get("meta", {}).get("sender", {}) if isinstance(convo_data.get("meta"), dict) else {}
        username = whatsapp_username(contact_info) or whatsapp_username(meta_sender)
        adopted_id = None
        if identity.get("phone_e164") and identity.get("chatwoot_contact_id") not in (None, ""):
            try:
                adopted = adopt_phone_identity(
                    contact_id=identity.get("chatwoot_contact_id"),
                    phone=identity.get("phone_e164"),
                    contact_name=contact_name,
                    conversation_id=conversation_id,
                    whatsapp_username=username,
                )
                adopted_id = (adopted or {}).get("customer_id")
            except Exception as exc:
                logger.warning("Could not adopt phone for contact %s: %s", identity.get("chatwoot_contact_id"), exc)
        phone_number = adopted_id or identity["customer_id"]
        session_id = convo_data.get("uuid") or convo_data.get("session_id") or "Unknown"

        is_staging_env = (
            os.getenv("DB_HOST") == "whatsapp_ai_db_staging"
            or "staging" in os.getenv("REDIS_HOST", "")
            or os.getenv("APP_ENV") == "staging"
            or os.getenv("ENVIRONMENT", "").lower() == "staging"
        )
        staging_inbox_id = int(os.getenv("STAGING_INBOX_ID", "4"))
        default_inbox = staging_inbox_id if is_staging_env else 1

        inbox_id_raw = (
            first_msg.get("inbox", {}).get("id")
            or convo_data.get("inbox_id")
            or first_msg.get("inbox_id")
        )
        inbox_id_val = int(inbox_id_raw) if inbox_id_raw is not None else default_inbox
        metadata = {
            "session_id": session_id,
            "inbox_id": inbox_id_val,
            "contact_id": identity.get("chatwoot_contact_id") or contact_info.get("id"),
            "environment": "staging" if is_staging_env else "production",
            "phone_missing": False if identity.get("phone_e164") else bool(identity.get("phone_missing")),
            "source_id_kind": identity.get("source_id_kind") or identity.get("kind"),
            "identity_kind": identity.get("kind"),
        }
        if username:
            metadata["whatsapp_username"] = username
        if identity.get("chatwoot_contact_id") not in (None, ""):
            metadata["chatwoot_contact_id"] = identity.get("chatwoot_contact_id")
        if identity.get("phone_missing") and not identity.get("phone_e164"):
            metadata["chatwoot_contact_id"] = identity.get("chatwoot_contact_id")

        if adopted_id:
            customer = update_customer_by_exact_id(
                phone_number,
                contact_name=contact_name,
                email=email,
                conversation_id=conversation_id,
                metadata=metadata,
            )
            if customer is None:
                customer = get_or_create_customer(
                    phone_number=phone_number,
                    contact_name=contact_name,
                    email=email,
                    conversation_id=conversation_id,
                    metadata=metadata,
                )
        else:
            customer = get_or_create_customer(
                phone_number=phone_number,
                contact_name=contact_name,
                email=email,
                conversation_id=conversation_id,
                metadata=metadata,
            )

        if customer and latest_doc_struct:
            try:
                db_doc = self.session_factory()
                try:
                    c_rec = db_doc.query(Customer).filter(Customer.id == customer.id).first()
                    if c_rec:
                        c_meta = dict(c_rec.metadata_json or {})
                        intake_props = c_meta.setdefault("intake_properties", [])
                        intake_props.append(latest_doc_struct)
                        c_meta["latest_document_extract"] = latest_doc_struct
                        c_rec.metadata_json = c_meta
                        db_doc.commit()
                finally:
                    db_doc.close()
            except Exception as e:
                logger.warning(f"Failed to persist intake property into customer metadata: {e}")

        # Only hard-mute AI when manual_bypass_ai is explicitly toggled by an admin;
        # automatic handovers enter Post-Handover Concierge Mode instead of complete silence.
        is_bypassed = bool(
            customer and customer.metadata_json and customer.metadata_json.get("manual_bypass_ai")
        )
        self._manual_bypass = is_bypassed
        return customer, is_bypassed, phone_number, contact_name, metadata

    def build_rbac_and_context(
        self,
        conversation_id: int,
        customer: Any,
        phone_number: str,
        final_prompt_text: str,
        latest_doc_struct: Optional[Dict[str, Any]],
        combined_images: List[str],
        analysis_text: Optional[str] = None,
    ) -> Tuple[str, Dict[str, Any], str, str, bool, float]:
        """
        Constructs RBAC data context (Admin, Agent, Customer) and executes semantic turn classification.
        Returns (role, db_context, conversation_history, turn_intent, is_seller_intent, reset_cutoff_ts).
        """
        role = get_sender_role(phone_number)
        model_text = final_prompt_text if analysis_text is None else analysis_text
        db_context: Dict[str, Any] = {"role": role, "data": {}}
        conversation_history = ""
        turn_intent = "general"
        is_seller_intent = False
        reset_cutoff_ts = 0.0

        db = self.session_factory()
        try:
            if role == "admin":
                db_context["data"]["metrics"] = {
                    "total_properties": db.query(Property).count(),
                    "total_customers": db.query(Customer).count(),
                    "total_users": db.query(User).count(),
                    "active_agents": db.query(User).filter(
                        User.role.in_(["agent", "employee"]), User.is_active == True
                    ).count(),
                }
                db_context["data"]["customers"] = [
                    {
                        "id": str(c.id),
                        "name": c.contact_name,
                        "phone": str(c.id),
                        "email": c.email,
                        "last_interaction": (
                            c.last_interaction.isoformat() if c.last_interaction else None
                        ),
                    }
                    for c in db.query(Customer).order_by(Customer.last_interaction.desc()).limit(20).all()
                ]
                db_context["data"]["properties"] = [
                    {
                        "id": str(p.id),
                        "title": p.title,
                        "price": p.asking_price_myr,
                        "status": p.listing_status,
                        "city": p.city,
                        "category": p.property_category,
                    }
                    for p in db.query(Property).limit(20).all()
                ]
                db_context["data"]["roster"] = [
                    {
                        "username": u.username,
                        "name": u.full_name,
                        "role": u.role,
                        "phone": u.phone_number,
                        "locations": u.assigned_locations,
                        "types": u.assigned_property_types,
                    }
                    for u in db.query(User).filter(User.is_active == True).all()
                ]
            elif role in ["agent", "employee"]:
                db_context["data"]["customers"] = [
                    {
                        "id": str(c.id),
                        "name": c.contact_name,
                        "phone": str(c.id),
                        "email": c.email,
                        "metadata": c.metadata_json,
                    }
                    for c in db.query(Customer).order_by(Customer.last_interaction.desc()).limit(25).all()
                ]
                db_context["data"]["properties"] = [
                    {
                        "id": str(p.id),
                        "title": p.title,
                        "price": p.asking_price_myr,
                        "status": p.listing_status,
                        "city": p.city,
                        "specs": (
                            p.search_corpus_markdown[:200]
                            if p.search_corpus_markdown
                            else None
                        ),
                    }
                    for p in db.query(Property).limit(25).all()
                ]
            else:
                # Customer: own data only
                if customer:
                    db_context["data"]["my_orders"] = [
                        {"id": str(o.id), "status": o.status, "total": o.total_amount}
                        for o in db.query(Order).filter(Order.customer_id == customer.id).all()
                    ]

                # Return the connection before Chatwoot history and LLM calls.
                db.close()
                db = None

                # Fetch and filter conversation history
                logger.info(f"Fetching conversation history for {conversation_id}")
                try:
                    chatwoot_messages = get_conversation_messages(conversation_id)
                    chatwoot_messages.sort(key=lambda x: x.get("created_at", 0))

                    try:
                        reset_ts_raw = self.redis_client.get(f"convo_reset_at_{conversation_id}")
                        if reset_ts_raw:
                            reset_cutoff_ts = max(
                                reset_cutoff_ts,
                                float(
                                    reset_ts_raw.decode("utf-8")
                                    if isinstance(reset_ts_raw, bytes)
                                    else reset_ts_raw
                                ),
                            )
                    except Exception as r_err:
                        logger.warning(
                            f"Could not check redis reset cutoff for conv {conversation_id}: {r_err}"
                        )

                    def _parse_msg_ts(m):
                        raw_ts = m.get("created_at")
                        if isinstance(raw_ts, (int, float)):
                            return raw_ts / 1000.0 if raw_ts > 1e11 else float(raw_ts)
                        if isinstance(raw_ts, str):
                            try:
                                return datetime.datetime.fromisoformat(
                                    raw_ts.replace("Z", "+00:00")
                                ).timestamp()
                            except Exception:
                                pass
                        return 0.0

                    for msg in chatwoot_messages:
                        if msg.get("private") and "/reset" in (msg.get("content") or ""):
                            msg_created = _parse_msg_ts(msg)
                            if msg_created > reset_cutoff_ts:
                                reset_cutoff_ts = msg_created

                    if reset_cutoff_ts > 0:
                        logger.info(
                            f"Purging pre-reset messages for conv {conversation_id} prior to {reset_cutoff_ts}"
                        )
                        chatwoot_messages = [
                            msg for msg in chatwoot_messages if _parse_msg_ts(msg) > reset_cutoff_ts
                        ]

                    prior_msgs = chatwoot_messages
                    if prior_msgs:
                        last_non_priv = next(
                            (m for m in reversed(prior_msgs) if not m.get("private")), None
                        )
                        if (
                            last_non_priv
                            and (last_non_priv.get("content") or "").strip()
                            == final_prompt_text.strip()
                        ):
                            prior_msgs = [m for m in prior_msgs if m is not last_non_priv]

                    from app.services.human_takeover import history_label

                    history_lines = []
                    for msg in prior_msgs[-10:]:
                        if msg.get("private"):
                            continue
                        if message_is_unavailable(msg):
                            continue
                        sender = history_label(msg)
                        if not sender:
                            continue
                        content = msg.get("content") or ""
                        if content.strip():
                            history_lines.append(f"{sender}: {content.strip()}")
                    conversation_history = "\n".join(history_lines)
                except Exception as e:
                    logger.error(f"Failed to fetch history: {e}")
                    conversation_history = ""

                # Semantic Turn Classification
                title_document = is_title_document(latest_doc_struct)
                turn_intent = classify_turn_intent(
                    prompt=model_text,
                    conversation_history=conversation_history,
                    has_document=title_document,
                    document_extract=latest_doc_struct if title_document else None,
                )

                existing_sess_category = None
                cached_sess = None
                try:
                    cached_sess = SessionManager.get_session(phone_number)
                    if cached_sess:
                        existing_sess_category = (
                            cached_sess.get("current_agent")
                            or cached_sess.get("collected_data", {}).get("customer_category")
                            or cached_sess.get("seller_track", {}).get("status")
                        )
                except Exception:
                    cached_sess = None

                earned_seller = seller_is_earned(cached_sess)
                # A classifier label, a photo, or a stale CRM category does not make
                # this turn a seller. Only explicit evidence already stored on the
                # session does, and a buyer/renter/shop question clears an unearned one
                # inside the state machine.
                is_seller_intent = role in ["seller", "landlord"] or (
                    earned_seller and turn_intent not in ["buyer_search", "agent_inquiry", "unidentified_listing"]
                )

                if is_seller_intent:
                    logger.info("Seller/landowner intent detected: suppressing buyer recommendations.")
                    db_context["data"]["properties"] = []
                    db_context["data"]["seller_market_context"] = {
                        "service_note": (
                            "The customer has offered their own property. "
                            "Use only a town they stated. Do not assume Bentong."
                        ),
                    }
                else:
                    logger.info(f"Extracting search criteria from prompt: {model_text}")
                    criteria = extract_property_search_criteria(model_text, conversation_history)
                    logger.info(f"Extracted criteria: {criteria}")
                    db_context["data"]["search_criteria"] = criteria

                    if criteria and any(criteria.values()):
                        matched_properties = search_properties(criteria, limit=15)
                        logger.info(f"Found {len(matched_properties)} matching properties.")
                        db_context["data"]["properties"] = matched_properties
                    else:
                        summary_db = self.session_factory()
                        try:
                            db_context["data"]["properties"] = [
                                {
                                    "id": str(p.id),
                                    "name": p.title,
                                    "price": p.asking_price_myr,
                                    "status": p.listing_status,
                                }
                                for p in summary_db.query(Property).filter(
                                    Property.listing_status == "Available"
                                ).limit(10).all()
                            ]
                        finally:
                            summary_db.close()
        finally:
            if db is not None:
                db.close()

        return (
            role,
            db_context,
            conversation_history,
            turn_intent,
            is_seller_intent,
            reset_cutoff_ts,
        )

    def execute_persona_state_machine(
        self,
        phone_number: str,
        contact_name: str,
        role: str,
        final_prompt_text: str,
        conversation_history: str,
        latest_doc_struct: Optional[Dict[str, Any]],
        turn_intent: str,
        combined_images: List[str],
        db_context: Dict[str, Any],
        is_seller_intent: bool,
        reset_cutoff_ts: float,
        customer: Optional[Any] = None,
        conversation_id: Optional[int] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], str, str, bool, str, List[str]]:
        """
        Executes the persona state machine under distributed session lock,
        calculates dynamic lead temperature, and determines handover status.
        Returns:
            (agent_result, session, intent, response_text, handover_initiated, lead_temp, images_to_send)
        """
        with SessionManager.lock_session(phone_number):
            session = SessionManager.get_session(phone_number)
            session.pop("_question_asks_this_turn", None)
            is_fresh_convo = not conversation_history.strip() or (
                reset_cutoff_ts > 0 and reset_cutoff_ts >= session.get("created_at", 0)
            )
            if is_fresh_convo:
                session.clear()
                session.update(SessionManager._new_session())
            if customer and getattr(customer, "metadata_json", None):
                c_meta = customer.metadata_json or {}
                if c_meta.get("classification_locked"):
                    from app.services.customer_classification import canonical_category_name, stored_category
                    session["classification_locked"] = True
                    session["locked_category"] = canonical_category_name(stored_category(c_meta))
                    session["classification_source"] = c_meta.get("classification_source") or "backfill"
                    session["locked_metadata"] = c_meta
                if (not is_fresh_convo) and (c_meta.get("handover_completed") or c_meta.get("bypass_ai")):
                    session["handover_completed"] = True
                    if c_meta.get("locked_intent") or c_meta.get("intent"):
                        session["locked_intent"] = c_meta.get("locked_intent") or c_meta.get("intent")
                    if c_meta.get("lead_temp"):
                        session["locked_lead_temp"] = c_meta.get("lead_temp")
                    if c_meta.get("assigned_agent"):
                        session["assigned_agent_name"] = c_meta.get("assigned_agent")
                if c_meta.get("assigned_agent_phone"):
                    session["assigned_agent_phone"] = c_meta.get("assigned_agent_phone")
                if c_meta.get("photo_agent_alerted_at"):
                    session["photo_agent_alerted_at"] = c_meta.get("photo_agent_alerted_at")
                if c_meta.get("admin_alert_sent_at"):
                    session["admin_alert_sent_at"] = c_meta.get("admin_alert_sent_at")
                if c_meta.get("photo_handover_in_place"):
                    session["photo_handover_in_place"] = True
                if c_meta.get("photo_no_match"):
                    session["photo_no_match"] = True
                if c_meta.get("photo_handover_conversation_id") not in (None, ""):
                    session["photo_handover_conversation_id"] = c_meta.get("photo_handover_conversation_id")
                if c_meta.get("customer_told_unit_check"):
                    session["customer_told_unit_check"] = True
                if c_meta.get("outbound_blocked") or c_meta.get("nurture_stopped"):
                    session["outbound_blocked"] = True

            was_already_handed_over = bool(session.get("handover_completed"))

            if latest_doc_struct:
                session["latest_document_extract"] = latest_doc_struct
            if not was_already_handed_over:
                session["turn_intent"] = turn_intent

            session.pop("low_signal_turn", None)
            low_signal = is_low_signal_turn(final_prompt_text, combined_images)
            prior_agent = session.get("current_agent")
            prior_category = (session.get("collected_data") or {}).get("customer_category")

            agent_result = process_persona_state_machine(
                phone_number,
                final_prompt_text,
                session,
                conversation_history=conversation_history,
                contact_name=contact_name,
                role=role,
                db_context=db_context,
                images=combined_images,
                turn_intent=turn_intent,
                conversation_id=conversation_id,
            )
            session = agent_result.get("updated_session", session)
            try:
                from app.services.agent_logic import reassert_locked_persona, strip_vision_artifacts

                reassert_locked_persona(session, strip_vision_artifacts(final_prompt_text or ""))
            except Exception:
                pass
            if low_signal and prior_agent:
                session["current_agent"] = prior_agent
                if prior_category is not None:
                    session.setdefault("collected_data", {})["customer_category"] = prior_category
            try:
                from app.services.agent_logic import reassert_locked_persona, strip_vision_artifacts

                reassert_locked_persona(session, strip_vision_artifacts(final_prompt_text or ""))
            except Exception:
                pass
            if session.pop("_hold_photo_handover", None) or agent_result.get("photo_followup"):
                agent_result["photo_followup"] = True
                if agent_result.get("handover_reason") != "photo_no_match":
                    agent_result["handover"] = False
                    agent_result["handover_reason"] = None
                    session["handover"] = False
            if low_signal or agent_result.get("low_signal_turn"):
                session["low_signal_turn"] = True

            if was_already_handed_over or agent_result.get("post_handover_concierge"):
                intent = str(
                    session.get("persona_locked")
                    or session.get("current_agent")
                    or "buyer"
                ).lower()
                lead_temp = str(
                    session.get("locked_lead_temp")
                    or session.get("lead_temp")
                    or ("Warm" if session.get("photo_no_match") or session.get("photo_handover_in_place") else "Hot")
                )
                response_text = agent_result.get(
                    "response", "Thank you for contacting Home IHC! Our specialist will assist you shortly."
                )
                handover_initiated = False
                images_to_send = []
                SessionManager.save_session(phone_number, session)
                return (
                    agent_result,
                    session,
                    intent,
                    response_text,
                    handover_initiated,
                    lead_temp,
                    images_to_send,
                )

            intent = str(session.get("current_agent") or "general").lower()
            response_text = agent_result.get(
                "response", "Sorry, I couldn't process your request."
            )
            handover_from_state = agent_result.get("handover", False)
            images_to_send = agent_result.get("images_to_send", [])
            if (
                is_seller_intent
                or turn_intent == "seller_intake"
                or session.get("current_agent") == "SELLER"
                or session.get("seller_track", {}).get("status") == "active"
            ):
                images_to_send = []

            def _is_real_filled(val: Any) -> bool:
                if not val:
                    return False
                s = str(val).strip()
                return bool(s and s.lower() not in PLACEHOLDER_FIELD_VALUES)

            # Dynamic lead temperature based on 80% real persona data completeness (excluding placeholders)
            collected = session.get("collected_data", {})
            req_keys = REQUIRED_PERSONA_KEYS.get(intent, ["name", "location", "property_type"])
            filled_count = 0
            for k in req_keys:
                if _is_real_filled(collected.get(k)):
                    filled_count += 1
                elif k in PERSONA_ALIAS_MAP and any(
                    _is_real_filled(collected.get(alt)) for alt in PERSONA_ALIAS_MAP[k]
                ):
                    filled_count += 1

            completeness_ratio = (filled_count / len(req_keys)) if req_keys else 0.0
            if completeness_ratio >= 0.8:
                lead_temp = "Hot"
            elif completeness_ratio >= 0.4:
                lead_temp = "Warm"
            else:
                lead_temp = "Cold"
            # A readable FOR RENT / FOR SALE sign, or our own number on that sign,
            # is a specific enquiry. Vague unmatched messages stay cold.
            if lead_temp == "Cold" and session.get("identified_advert"):
                lead_temp = "Warm"

            # Check explicit human contact phrases & inspection requests
            user_wants_immediate_human = any(
                phrase in final_prompt_text.lower()
                for phrase in [
                    "call me", "speak to human", "talk to agent", "contact me directly",
                    "transfer to human", "speak to a person", "talk to a person", "real agent",
                    "real person", "human agent", "human staff", "person in charge", "pic",
                    "真人", "转人工", "人工客服", "联系真人", "找真人",
                    "电话联系", "安排见面", "nak jumpa", "call saya", "hubungi saya",
                    "agent sebenar", "cakap dengan orang", "temujanji"
                ]
            )
            user_books_inspection = any(
                phrase in final_prompt_text.lower()
                for phrase in [
                    "安排看房", "预约看房", "睇楼", "tengok rumah", "tengok tanah",
                    "arrange viewing", "schedule viewing", "book viewing"
                ]
            )

            handover_initiated = False
            llm_promises_handover = bool(agent_result.get("promises_handover"))
            response_promises_handover = (
                llm_promises_handover or is_handover_promised(response_text)
            )
            has_prior_assistant_turn = bool(
                conversation_history
                and (
                    "Assistant:" in conversation_history
                    or "Irene Leong" in conversation_history
                )
            )

            if role not in ["admin", "employee", "agent"]:
                # Model flags, promise prose, and an 80% field count do not open a
                # hot lead. Conv 234 stays closed. A later turn with the same flags
                # stays closed too.
                reason = agent_result.get("handover_reason")
                locked_role = str(session.get("persona_locked") or "").strip().lower()
                contract_ok = hot_lead_qualified(locked_role or intent, collected, final_prompt_text)
                if str(intent).strip().lower() in {"agent", "broker", "agent_inquiry"} and isinstance(collected, dict) and (
                    collected.get("company_name") or collected.get("ren_number")
                ) and (
                    collected.get("location") or collected.get("property_type") or collected.get("budget")
                ):
                    contract_ok = True
                if (
                    not contract_ok
                    and reason == "qualified"
                    and str(intent).strip().lower() in {"renter", "tenant"}
                    and isinstance(collected, dict)
                    and collected.get("tenant_intake_handed_over")
                ):
                    # The persona records that this intake already handed over
                    # before this recheck, so a later turn is not hot again.
                    # That mark must not cancel the handover on this turn.
                    without_mark = dict(collected)
                    without_mark.pop("tenant_intake_handed_over", None)
                    contract_ok = hot_lead_qualified(intent, without_mark, final_prompt_text)
                out_of_scope = str(intent).strip().lower() in {"out_of_scope", "out_of_context"}
                # A text follow-up while the photo handover is already active must
                # not open another lead. The photo state itself stays on the session.
                photo_followup = bool(agent_result.get("photo_followup"))
                photo_no_match = (not photo_followup) and (
                    reason == "photo_no_match" or bool(session.get("photo_no_match"))
                )
                legitimate = photo_no_match or out_of_scope or user_wants_immediate_human or user_books_inspection or (
                    reason == "explicit_human" and user_wants_immediate_human
                ) or (
                    reason == "viewing" and user_books_inspection
                ) or (
                    reason == "qualified" and contract_ok
                )
                if premature_seller_hot_lead(
                    collected,
                    conversation_history,
                    final_prompt_text,
                    role=intent,
                ):
                    if (
                        not photo_no_match
                        and not user_wants_immediate_human
                        and not user_books_inspection
                    ):
                        legitimate = False
                    handover_from_state = False
                    session["handover"] = False
                    if session.get("state") == "COMPLETED":
                        session["state"] = "IN_PROGRESS"
                if not legitimate:
                    handover_from_state = False
                    session["handover"] = False
                    if lead_temp == "Hot":
                        lead_temp = "Warm"
                    response_text = sanitize_unverified_reply(response_text)
                else:
                    handover_initiated = True
                    if not photo_no_match:
                        lead_temp = "Hot"
                    # Pause and the public name wait until assign_agent succeeds.
                    # A sign with no specialist stays Warm and is not muted.
                    # Completeness can still score Hot when "renter" misses the
                    # tenant key list and falls back to name/location/type.
                    lead_temp = cap_unmatched_sign_temperature(lead_temp, photo_no_match)
                    session["handover_requested"] = reason or (
                        "photo_no_match" if photo_no_match else (
                            "explicit_human" if user_wants_immediate_human else "viewing"
                        )
                    )

            if combined_images:
                response_text = restore_image_turn_reply(
                    response_text,
                    final_prompt_text,
                    language=session.get("language"),
                )

            if session.get("low_signal_turn"):
                previous = _stored_lead_temp(session, customer)
                if previous and _temp_rank(lead_temp) < _temp_rank(previous):
                    lead_temp = _canonical_temp(previous)
                if lead_temp:
                    session["lead_temp"] = lead_temp

            SessionManager.save_session(phone_number, session)

        return (
            agent_result,
            session,
            intent,
            response_text,
            handover_initiated,
            lead_temp,
            images_to_send,
        )

    def generate_summary_and_handle_valuer(
        self,
        customer: Any,
        phone_number: str,
        contact_name: str,
        final_prompt_text: str,
        session: Dict[str, Any],
        intent: str,
        handover_initiated: bool,
        conversation_history: str,
    ) -> Tuple[str, Any]:
        """
        Generates 1-2 sentence AI briefing summary and persists bank valuer particulars if applicable.
        """
        try:
            summary_messages = [
                {
                    "role": "system",
                    "content": (
                        "Summarize this customer interaction in 1-2 sentences for an agent briefing. "
                        "Include the customer's intent, what information was collected, and current status. Be concise."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"Customer: {contact_name}, Phone: {alert_phone_label(phone_number, (getattr(customer, 'metadata_json', None) or {}).get('whatsapp_username'))}\n"
                        f"Latest message: {final_prompt_text}\n"
                        f"Collected data: {json.dumps(session.get('collected_data', {}))}\n"
                        f"Current workflow: {intent}\n"
                        f"Handover: {handover_initiated}"
                    ),
                },
            ]
            summary_resp = llm_client.chat.completions.create(
                model=LLM_MODEL_NAME,
                messages=summary_messages,
                temperature=0.0,
                max_tokens=150,
            )
            conversation_summary_text = summary_resp.choices[0].message.content.strip()
        except Exception as e:
            logger.error(f"Failed to generate AI summary: {e}")
            conversation_summary_text = (
                f"Customer {contact_name} inquired about {intent}. "
                f"Data collected: {json.dumps(session.get('collected_data', {}))}"
            )

        valuer_data = None
        if intent == "bank valuer":
            valuer_data = extract_valuer_data(final_prompt_text, conversation_history)
            if valuer_data and any(valuer_data.values()):
                logger.info(f"Extracted bank valuer data: {valuer_data}")
                if customer:
                    db = self.session_factory()
                    try:
                        db_cust = db.query(Customer).filter(Customer.id == customer.id).first()
                        if db_cust:
                            meta = db_cust.metadata_json.copy() if db_cust.metadata_json else {}
                            if "bank_valuations" not in meta:
                                meta["bank_valuations"] = []
                            meta["bank_valuations"].append(valuer_data)
                            db_cust.metadata_json = meta
                            db.commit()
                    except Exception as e:
                        logger.error(f"Failed to save valuer data: {e}")
                        db.rollback()
                    finally:
                        db.close()

        return conversation_summary_text, valuer_data

    def gate_public_handover(
        self,
        handover_initiated: bool,
        assignment_verified: bool,
        intent: str,
        lead_temp: str,
        session: Dict[str, Any],
        response_text: str,
        phone_number: str,
    ) -> Tuple[bool, str, str]:
        """
        A public specialist name is allowed only after assign_agent succeeds.
        Otherwise the AI keeps the conversation and the reply does not promise contact.
        """
        photo_no_match = (session or {}).get("handover_requested") == "photo_no_match" or bool(
            (session or {}).get("photo_no_match")
        )
        if handover_initiated and not assignment_verified and not photo_no_match and str(intent).strip().lower() not in {
            "out_of_scope", "out_of_context", "agent", "agent_inquiry", "broker",
        }:
            # No specialist was assigned, so the public reply must not name one.
            # The admin alert already went out. Keep the conversation marked
            # handed over so the next turn does not alert again.
            session["handover_completed"] = True
            session["handover"] = False
            handover_initiated = False
            lead_temp = "Warm" if str(lead_temp).lower() == "hot" else lead_temp
            response_text = sanitize_unverified_reply(response_text)
            session["public_handover_line"] = True
            session["handover_event_fired"] = True
            try:
                SessionManager.save_session(phone_number, session)
            except Exception:
                pass
        return handover_initiated, lead_temp, response_text

    def verified_specialist_identity(self, handover_result: Optional[Dict[str, Any]]) -> Tuple[str, str]:
        """Public name and phone, only after Chatwoot assignment succeeded."""
        if not handover_result or not handover_result.get("assignment_verified"):
            return "", ""
        agents = handover_result.get("assigned_agents") or []
        if agents:
            first = agents[0] or {}
            return first.get("name") or "", first.get("phone_number") or ""
        return (
            handover_result.get("primary_agent_name") or "",
            handover_result.get("primary_agent_phone") or "",
        )

    def route_hot_lead(
        self,
        conversation_id: int,
        contact_name: str,
        phone_number: str,
        intent: str,
        session: Dict[str, Any],
        conversation_summary: str,
        valuer_data: Any,
        metadata: Dict[str, Any],
        final_prompt_text: str,
    ) -> Optional[Dict[str, Any]]:
        """
        Coordinates handover payload construction and delegates to LeadHandoverService.
        """
        collected = session.get("collected_data", {})
        loc_val = (
            collected.get("location")
            or collected.get("seller_location")
            or collected.get("buyer_location")
            or collected.get("current_location")
            or collected.get("coverage_area")
        )
        location = str(loc_val).strip() if loc_val and not is_placeholder(loc_val) else ""

        ptype_val = (
            collected.get("property_type")
            or collected.get("seller_property_type")
            or collected.get("buyer_property_type")
            or collected.get("use_type")
        )
        property_type = str(ptype_val).strip() if ptype_val and not is_placeholder(ptype_val) else ""

        budget_val = (
            collected.get("budget")
            or collected.get("buyer_budget")
            or collected.get("rent_budget")
            or collected.get("asking_price")
            or collected.get("expected_rental")
        )
        budget = str(budget_val).strip() if budget_val and not is_placeholder(budget_val) else "Not specified"

        if intent == "bank valuer" and valuer_data:
            location = str(valuer_data)
            property_type = "Bank Valuation"
            budget = "N/A"

        summary_clean = conversation_summary.replace("\n", " ").replace("\t", " ")
        if len(summary_clean) > 500:
            summary_clean = summary_clean[:497] + "..."

        is_staging_env = (
            os.getenv("DB_HOST") == "whatsapp_ai_db_staging"
            or "staging" in os.getenv("REDIS_HOST", "")
            or os.getenv("APP_ENV") == "staging"
            or os.getenv("ENVIRONMENT", "").lower() == "staging"
        )
        staging_inbox_id = int(os.getenv("STAGING_INBOX_ID", "4"))
        inbox_id = metadata.get("inbox_id") or (staging_inbox_id if is_staging_env else 1)
        cw_link = (
            f"https://inbox.bentongland.com.my/app/accounts/{CHATWOOT_ACCOUNT_ID}/inbox/"
            f"{inbox_id}/conversations/{conversation_id}"
        )

        if (
            session.get("is_out_of_context")
            or session.get("current_agent") == "OUT_OF_SCOPE"
            or str(intent).strip().lower() in ["out_of_scope", "out_of_context"]
        ):
            intent = "OUT_OF_SCOPE"

        told_unit_check = bool(
            session.get("customer_told_unit_check")
            or session.get("photo_no_match")
            or session.get("photo_handover_in_place")
            or session.get("handover_requested") == "photo_no_match"
        )
        alert_already_sent = bool(
            session.get("photo_agent_alerted_at") or session.get("admin_alert_sent_at")
        )
        try:
            handover_result = dispatch_hot_lead_handover(
                conversation_id=conversation_id,
                customer_name=contact_name,
                customer_phone=to_e164(phone_number) or "",
                whatsapp_username=(metadata or {}).get("whatsapp_username"),
                intent=intent,
                location=location,
                property_type=property_type,
                budget=budget,
                conversation_summary=summary_clean,
                cw_link=cw_link,
                inbox_id=inbox_id,
                raw_inquiry_text=final_prompt_text,
                customer_told_unit_check=told_unit_check,
                handover_active=bool(told_unit_check or alert_already_sent),
                alert_already_sent=alert_already_sent,
            )
            logger.info(f"Dynamic handover completed: {handover_result}")
            return handover_result
        except Exception as e:
            logger.error(f"Failed in dispatch_hot_lead_handover: {e}")
            return None

    def dispatch_media_and_response(
        self,
        conversation_id: int,
        images_to_send: List[str],
        response_text: str,
        agent_result: Dict[str, Any],
        customer: Any,
        phone_number: str,
        contact_name: str,
    ) -> None:
        """
        Dispatches property images, Chatwoot message response, and autonomous viewing form if booked.
        """
        if is_outbound_blocked(conversation_id) or customer_outbound_blocked(customer) or (
            isinstance(getattr(customer, "metadata_json", None), dict)
            and (customer.metadata_json.get("outbound_blocked") or customer.metadata_json.get("nurture_stopped"))
        ):
            logger.info("outbound blocked; public message not posted conversation_id=%s", conversation_id)
            try:
                toggle_typing_status(conversation_id, "off")
            except Exception:
                pass
            return "outbound_blocked"

        from app.services.human_takeover import human_pause_active, note_pause_once

        if human_pause_active(self.redis_client, conversation_id):
            logger.info("human pause active; public reply cancelled conv=%s", conversation_id)
            try:
                from app.services.chatwoot import send_private_note

                note_pause_once(
                    self.redis_client,
                    conversation_id,
                    send_private_note,
                    language=_result_language(agent_result),
                )
            except Exception:
                logger.warning("human pause note failed conv=%s", conversation_id)
            try:
                toggle_typing_status(conversation_id, "off")
            except Exception:
                pass
            return "paused"

        if not self._claim_public_reply(conversation_id):
            logger.info(
                "Public reply already sent for conversation %s. Skipping duplicate send.",
                conversation_id,
            )
            try:
                toggle_typing_status(conversation_id, "off")
            except Exception:
                pass
            return "reply_claimed"

        # 1. Transcoded images
        if images_to_send:
            for idx, img_url in enumerate(images_to_send):
                try:
                    logger.info(
                        f"Dispatching image {idx+1}/{len(images_to_send)}: {img_url} to conv {conversation_id}"
                    )
                    send_chatwoot_image_attachment(
                        conversation_id=conversation_id, image_url=img_url
                    )
                    time.sleep(0.4)
                except Exception as img_err:
                    logger.error(f"Failed to dispatch image {img_url}: {img_err}")

        # 2. Main response text
        logger.info(f"Sending response to conversation {conversation_id}")
        try:
            live_session = (agent_result or {}).get("updated_session") if isinstance(agent_result, dict) else None
            if not isinstance(live_session, dict) or not live_session:
                try:
                    live_session = SessionManager.get_session(phone_number) or {}
                except Exception:
                    live_session = {}
            response_text = sanitize_customer_reply(response_text, live_session)
            response_text = suppress_repeated_questions(response_text, live_session)
            response_text = close_intake_reply(response_text, live_session, turn_text=getattr(self, "_turn_text", "") or "")
            try:
                SessionManager.save_session(phone_number, live_session)
            except Exception:
                pass
            response_text = finalize_customer_reply(
                response_text,
                live_session,
                turn_text=getattr(self, "_turn_text", "") or "",
            )
            try:
                SessionManager.save_session(phone_number, live_session)
            except Exception:
                pass
            send_message(conversation_id, response_text)
            try:
                SessionManager.save_session(phone_number, live_session)
            except Exception:
                pass
            self._reply_claimed = True
        except Exception as me:
            logger.error(f"Failed to send response message to conv {conversation_id}: {me}")
            self._release_public_reply()

        # 3. Viewing Form Dispatch
        if agent_result.get("schedule_viewing") and customer:
            try:
                from app.services.viewing_service import create_and_dispatch_viewing_form

                viewing_prop = agent_result.get("viewing_property") or {}
                prop_id = viewing_prop.get("id")
                v_date = agent_result.get("viewing_date")

                logger.info(
                    f"Triggering autonomous viewing form for customer {phone_number} on {v_date}"
                )
                create_and_dispatch_viewing_form(
                    customer_id=phone_number,
                    property_id=prop_id,
                    viewing_date=v_date,
                    conversation_id=conversation_id,
                    customer_name=contact_name or customer.contact_name,
                    phone_number=phone_number,
                    dispatch_to_customer=True,
                )
            except Exception as vf_err:
                logger.error(f"Error in autonomous viewing form generation/dispatch: {vf_err}")

        # Turn typing off
        try:
            toggle_typing_status(conversation_id, "off")
        except Exception as e:
            logger.warning(f"Failed to turn typing status off: {e}")

    def persist_state_and_labels(
        self,
        conversation_id: int,
        customer: Any,
        lead_temp: str,
        handover_initiated: bool,
        role: str,
        intent: str,
        assignee_email: Optional[str],
        assigned_agent: Optional[str] = None,
        assigned_agent_phone: Optional[str] = None,
        is_post_handover_concierge: bool = False,
        photo_no_match: bool = False,
        assignment_verified: bool = False,
        keep_photo_handover_labels: bool = False,
        photo_handover_in_place: bool = False,
        admin_alert_sent_at: Optional[str] = None,
        low_signal_turn: bool = False,
    ) -> None:
        """
        Persists customer lead temperature, handover_completed/bypass_ai state, assigned agent, and applies conversation priority/labels.
        """
        if customer:
            db = self.session_factory()
            try:
                db_cust = db.query(Customer).filter(Customer.id == customer.id).first()
                if db_cust:
                    meta = db_cust.metadata_json.copy() if db_cust.metadata_json else {}
                    if not is_post_handover_concierge:
                        if low_signal_turn:
                            existing = str(meta.get("lead_temp") or "")
                            if existing and _temp_rank(lead_temp) < _temp_rank(existing):
                                lead_temp = _canonical_temp(existing)
                        meta["lead_temp"] = lead_temp
                    if handover_initiated and not (photo_no_match and not assignment_verified):
                        meta["bypass_ai"] = True
                        meta["handover_completed"] = True
                        meta["locked_intent"] = intent
                        meta["lead_temp"] = lead_temp or "hot"
                    if photo_no_match:
                        meta["handover_completed"] = True
                        meta["locked_intent"] = meta.get("locked_intent") or intent
                        meta["lead_temp"] = meta.get("lead_temp") or lead_temp or "warm"
                    if photo_no_match or keep_photo_handover_labels:
                        meta["photo_agent_alerted_at"] = (
                            meta.get("photo_agent_alerted_at")
                            or datetime.datetime.now(datetime.timezone.utc).isoformat()
                        )
                        meta["photo_handover_labels"] = True
                        meta["photo_no_match"] = True
                        meta["photo_handover_conversation_id"] = conversation_id
                        meta["customer_told_unit_check"] = True
                    if admin_alert_sent_at:
                        meta["admin_alert_sent_at"] = (
                            meta.get("admin_alert_sent_at") or admin_alert_sent_at
                        )
                    if photo_handover_in_place:
                        meta["photo_handover_in_place"] = True
                    if assigned_agent:
                        meta["assigned_agent"] = assigned_agent
                    if assigned_agent_phone:
                        meta["assigned_agent_phone"] = assigned_agent_phone
                    db_cust.metadata_json = meta
                    try:
                        from sqlalchemy.orm.attributes import flag_modified
                        flag_modified(db_cust, "metadata_json")
                    except Exception:
                        pass
                    db_cust.last_interaction = datetime.datetime.utcnow()
                    db.commit()
            except Exception as e:
                logger.error(f"Failed to update customer metadata/lead_temp: {e}")
                db.rollback()
            finally:
                db.close()

        held = public_intent_label(intent)
        persona_labels = []
        if held in ["buyer", "seller", "tenant", "landlord", "agent", "bank valuer"]:
            persona_labels.append(held)
        if keep_photo_handover_labels:
            for sticky in PHOTO_HANDOVER_LABELS:
                if sticky not in persona_labels:
                    persona_labels.append(sticky)
        if low_signal_turn:
            # A greeting must not drop the locked persona. Temperature stays put.
            if persona_labels:
                try:
                    apply_label(conversation_id, persona_labels)
                except Exception as exc:
                    logger.warning("Could not keep persona label on low-signal turn: %s", exc)
            return
        if is_post_handover_concierge:
            if persona_labels:
                try:
                    apply_label(conversation_id, persona_labels)
                except Exception as exc:
                    logger.warning("Could not keep role label on post-handover turn: %s", exc)
            return

        labels_to_apply = []
        if role in ["admin", "employee", "agent"]:
            labels_to_apply.append(role)
        else:
            label_intent = public_intent_label(intent)
            if label_intent in ["buyer", "seller", "tenant", "landlord", "agent", "bank valuer"]:
                labels_to_apply.append(label_intent)

            if handover_initiated or photo_no_match or keep_photo_handover_labels:
                for sticky in PHOTO_HANDOVER_LABELS:
                    if sticky not in labels_to_apply and (
                        photo_no_match
                        or keep_photo_handover_labels
                        or sticky == "handover_initiated" and handover_initiated
                    ):
                        labels_to_apply.append(sticky)

            if handover_initiated:
                if assignee_email:
                    try:
                        agent_id = get_agent_id_by_email(assignee_email)
                        if agent_id:
                            assign_agent(conversation_id, agent_id)
                    except Exception as e:
                        logger.error(f"Failed to assign agent on handover: {e}")

            priority_map = {"hot": "high", "warm": "medium", "cold": "low"}
            temp_lower = lead_temp.lower() if lead_temp else "warm"
            if temp_lower in priority_map:
                labels_to_apply.append(temp_lower)
                try:
                    set_priority(conversation_id, priority_map[temp_lower])
                except Exception as e:
                    logger.warning(f"Failed to set priority: {e}")

        if labels_to_apply:
            logger.info(
                "Applying labels %s to conversation %s photo-needs-agent=%s handover_initiated=%s",
                labels_to_apply,
                conversation_id,
                "photo-needs-agent" in labels_to_apply,
                "handover_initiated" in labels_to_apply,
            )
            apply_label(conversation_id, labels_to_apply)

    def release_reopened_photo_handover(
        self,
        conversation_id: int,
        customer: Any,
        phone_number: str,
        messages: List[Dict[str, Any]],
    ) -> bool:
        """Drop a photo handover that was resolved before this inbound message.

        The status webhook clears it at resolve time. This heals a flag that
        was still set because the resolve happened before this code was deployed,
        or the webhook was missed. A resolve older than the current alert does
        not count, so a second photo in the same open handover stays deduped.
        """
        from app.services.handover_lifecycle import (
            clear_photo_handover_for_conversation,
            handover_flags_present,
            reopened_handover_should_clear,
        )

        session = {}
        try:
            session = SessionManager.get_session(phone_number) or {}
        except Exception as exc:
            logger.warning("Could not read session before reopen check: %s", exc)
            session = {}
        meta = getattr(customer, "metadata_json", None) or {}
        if not (handover_flags_present(session) or handover_flags_present(meta if isinstance(meta, dict) else {})):
            return False
        alerted = (
            (session or {}).get("photo_agent_alerted_at")
            or (session or {}).get("admin_alert_sent_at")
            or (meta.get("photo_agent_alerted_at") if isinstance(meta, dict) else None)
            or (meta.get("admin_alert_sent_at") if isinstance(meta, dict) else None)
        )
        if not reopened_handover_should_clear(messages, alerted):
            try:
                history = get_conversation_messages(conversation_id)
            except Exception as exc:
                logger.warning("Could not read history for conv %s: %s", conversation_id, exc)
                history = []
            if not reopened_handover_should_clear(history, alerted):
                return False
        try:
            clear_photo_handover_for_conversation(
                conversation_id,
                phone_number=phone_number,
                reason="reopened",
                customer=customer,
            )
        except Exception as exc:
            logger.warning("Could not clear reopened photo handover conv=%s: %s", conversation_id, exc)
            return False
        return True

    def process(self, conversation_id: int, task_scheduled_time: float) -> Dict[str, Any]:
        """
        Orchestrates full processing pipeline for batched messages in a conversation.
        """
        # 1. Debounce check
        debounce_result = self.check_debounce(conversation_id, task_scheduled_time)
        if debounce_result:
            return debounce_result

        # 2. Master AI Toggle check
        if not self.check_master_ai_enabled(conversation_id):
            return {"status": "skipped", "reason": "master_ai_disabled"}

        # 3. Message batching
        messages = self.fetch_queued_messages(conversation_id)
        if not messages:
            reason = getattr(self, "_fetch_skip_reason", "") or "empty queue"
            return {"status": "skipped", "reason": reason}

        from app.services.human_takeover import human_pause_active, note_pause_once

        if human_pause_active(self.redis_client, conversation_id):
            logger.info("human pause active before reply conv=%s", conversation_id)
            try:
                from app.services.chatwoot import send_private_note

                note_pause_once(
                    self.redis_client,
                    conversation_id,
                    send_private_note,
                    language=_batch_language(messages),
                )
            except Exception:
                logger.warning("human pause note failed conv=%s", conversation_id)
            try:
                toggle_typing_status(conversation_id, "off")
            except Exception:
                pass
            # The simulator calls process() directly and does not run the
            # Celery acknowledge step. Leaving the batch and the lock in place
            # makes the next turn look like an empty queue.
            self.acknowledge_fetched_batch()
            return {"status": "skipped", "reason": "human_takeover_pause"}

        # 4. Multimodal ingestion
        (
            final_prompt_text,
            combined_images,
            latest_doc_struct,
            contact_info,
            attachment_errors,
        ) = self.parse_multimodal_content(messages, conversation_id)

        if not final_prompt_text:
            if attachment_errors:
                return self._send_photo_download_fallback(conversation_id)
            logger.info("No text, audio, or images to process. Skipping.")
            return {"status": "skipped", "reason": "empty aggregated input"}

        turn_text = self.text_with_customer_photo(
            final_prompt_text, combined_images, latest_doc_struct
        )

        # Turn typing on
        try:
            toggle_typing_status(conversation_id, "on")
        except Exception as e:
            logger.warning(f"Failed to turn typing status on: {e}")

        # 5. Customer entity resolution & bypass check
        (
            customer,
            is_bypassed,
            phone_number,
            contact_name,
            metadata,
        ) = self.resolve_customer(conversation_id, contact_info, messages, latest_doc_struct)

        if is_bypassed:
            logger.info(f"Customer {customer.id} has manual_bypass_ai set. Skipping AI response.")
            try:
                toggle_typing_status(conversation_id, "off")
            except Exception:
                pass
            return {"status": "skipped", "reason": "bypass_ai is true"}

        self.release_reopened_photo_handover(
            conversation_id, customer, phone_number, messages
        )

        # 6. RBAC Context Building & Semantic Turn Intent
        (
            role,
            db_context,
            conversation_history,
            turn_intent,
            is_seller_intent,
            reset_cutoff_ts,
        ) = self.build_rbac_and_context(
            conversation_id,
            customer,
            phone_number,
            final_prompt_text,
            latest_doc_struct,
            combined_images,
            analysis_text=turn_text,
        )

        # 7. Execute Persona State Machine
        (
            agent_result,
            session,
            intent,
            response_text,
            handover_initiated,
            lead_temp,
            images_to_send,
        ) = self.execute_persona_state_machine(
            phone_number=phone_number,
            contact_name=contact_name,
            role=role,
            final_prompt_text=turn_text,
            conversation_history=conversation_history,
            latest_doc_struct=latest_doc_struct,
            turn_intent=turn_intent,
            combined_images=combined_images,
            db_context=db_context,
            is_seller_intent=is_seller_intent,
            reset_cutoff_ts=reset_cutoff_ts,
            customer=customer,
            conversation_id=conversation_id,
        )

        is_post_handover_concierge = bool(agent_result.get("post_handover_concierge"))

        # 8. AI Briefing Summary & Bank Valuer extraction (skip during post-handover concierge turns)
        conversation_summary_text = ""
        valuer_data = None
        if not is_post_handover_concierge:
            (
                conversation_summary_text,
                valuer_data,
            ) = self.generate_summary_and_handle_valuer(
                customer=customer,
                phone_number=phone_number,
                contact_name=contact_name,
                final_prompt_text=turn_text,
                session=session,
                intent=intent,
                handover_initiated=handover_initiated,
                conversation_history=conversation_history,
            )

        # 9. Dynamic Hot Lead Handover
        handover_result = None
        photo_turn = agent_result.get("handover_reason") == "photo_no_match"
        photo_followup = bool(agent_result.get("photo_followup"))
        photo_no_match = photo_turn or bool(session.get("photo_no_match"))
        alert_already_sent = bool(
            session.get("photo_agent_alerted_at") or session.get("admin_alert_sent_at")
        )
        handover_already_active = bool(
            alert_already_sent
            or session.get("photo_handover_in_place")
            or session.get("photo_no_match")
            or session.get("handover_requested") == "photo_no_match"
            or session.get("customer_told_unit_check")
        )
        skip_photo_alert = photo_admin_alert_skipped(
            session.get("photo_agent_alerted_at"),
            bool(session.get("photo_handover_in_place")),
        )
        if photo_turn:
            logger.info(
                "photo handover already_alerted=%s handover_in_place=%s recent_skip=%s action=%s",
                bool(session.get("photo_agent_alerted_at")),
                bool(session.get("photo_handover_in_place")),
                skip_photo_alert,
                "skip_alert" if skip_photo_alert else "run",
            )
        if (
            role not in ["admin", "employee", "agent"]
            and handover_initiated
            and not is_post_handover_concierge
            and photo_turn
        ):
            reject_reason = session.get("photo_reject_reason") or "no_candidate"
            note = build_photo_handover_note(turn_text, messages, reject_reason)
            handover_result = handover_without_specialist(
                conversation_id,
                reason="photo_no_match",
                note=note,
                photo_urls=image_data_urls(messages),
                customer_name=contact_name,
                customer_phone=to_e164(phone_number) or "",
                whatsapp_username=(metadata or {}).get("whatsapp_username"),
                intent=intent,
                conversation_summary=note,
                inbox_id=(metadata or {}).get("inbox_id") or 1,
                skip_admin_alert=skip_photo_alert,
                customer_told_unit_check=True,
                handover_active=handover_already_active,
                alert_already_sent=alert_already_sent,
            )
            if handover_result and (
                handover_result.get("assignment_verified")
                or handover_result.get("unassigned")
                or handover_result.get("team_assigned")
                or handover_result.get("alert_skipped")
            ):
                session["photo_handover_in_place"] = True
            session["photo_handover_conversation_id"] = conversation_id
            session["photo_agent_alerted_at"] = (
                session.get("photo_agent_alerted_at")
                or datetime.datetime.now(datetime.timezone.utc).isoformat()
            )
            session["admin_alert_sent_at"] = (
                session.get("admin_alert_sent_at") or session.get("photo_agent_alerted_at")
            )
            session["photo_agent_alerted"] = True
            session["customer_told_unit_check"] = True
            session["handover_completed"] = True
            session["locked_intent"] = session.get("locked_intent") or intent
            session["locked_lead_temp"] = session.get("locked_lead_temp") or lead_temp or "Warm"
            session["post_handover_concierge"] = True
            try:
                SessionManager.save_session(phone_number, session)
            except Exception:
                pass
        elif (
            role not in ["admin", "employee", "agent"]
            and handover_initiated
            and not is_post_handover_concierge
            and not photo_turn
            and not photo_followup
        ):
            handover_result = self.route_hot_lead(
                conversation_id=conversation_id,
                contact_name=contact_name,
                phone_number=phone_number,
                intent=intent,
                session=session,
                conversation_summary=conversation_summary_text,
                valuer_data=valuer_data,
                metadata=metadata,
                final_prompt_text=turn_text,
            )

        assignment_verified = bool(handover_result and handover_result.get("assignment_verified"))
        assigned_agent_name, assigned_agent_phone = self.verified_specialist_identity(handover_result)

        handover_initiated, lead_temp, response_text = self.gate_public_handover(
            handover_initiated=handover_initiated,
            assignment_verified=assignment_verified,
            intent=intent,
            lead_temp=lead_temp,
            session=session,
            response_text=response_text,
            phone_number=phone_number,
        )
        response_text = filter_unearned_followup(
            response_text,
            handover_happened=bool(handover_initiated),
            photo_no_match=photo_no_match,
            language=session.get("language") or "en",
        )

        if handover_initiated and assignment_verified and (assigned_agent_name or assigned_agent_phone):
            session["assigned_agent_name"] = assigned_agent_name
            session["assigned_agent_phone"] = assigned_agent_phone
            try:
                SessionManager.save_session(phone_number, session)
            except Exception:
                pass

        # Assignee name and phone stay in the private note. The customer hears
        # the signed handover line once, with no further qualification question.
        photo_handover_turn = bool(
            photo_no_match
            or (handover_result or {}).get("reason") == "photo_no_match"
            or agent_result.get("handover_reason") == "photo_no_match"
        )
        just_handed_over = bool(handover_initiated or session.pop("public_handover_line", False))
        if just_handed_over and not handover_initiated and not session.get("handover_event_fired"):
            just_handed_over = False
        if handover_initiated:
            session["handover_event_fired"] = True
        if just_handed_over and not photo_handover_turn and not session.get("post_handover_concierge"):
            from app.services.agent_logic import signed_customer_line

            response_text = signed_customer_line(session.get("language") or "en")
        try:
            stored = SessionManager.get_session(phone_number) or {}
            stored_counts = stored.get("question_ask_counts") if isinstance(stored, dict) else None
            if isinstance(stored_counts, dict):
                current = session.setdefault("question_ask_counts", {})
                for key, value in stored_counts.items():
                    current[key] = max(int(current.get(key) or 0), int(value or 0))
            SessionManager.save_session(phone_number, session)
        except Exception:
            pass

        from app.services.photo_quality import apply_style_contract, guard_unbacked_photo_promise

        turn_has_image = bool(combined_images) or "[photo shows:" in (turn_text or "").lower()
        response_text = guard_unbacked_photo_promise(
            response_text,
            turn_has_image=turn_has_image,
            handover_backed=bool(handover_initiated or photo_turn),
            language=(session.get("language") or "en"),
        )
        first_contact = not bool(
            conversation_history
            and (
                "Assistant:" in conversation_history
                or "Irene Leong" in conversation_history
            )
        )
        response_text = apply_style_contract(
            response_text,
            first_contact=first_contact,
            preserve=bool(photo_turn and turn_has_image),
        )
        if "digital name card" in (response_text or "").lower() or "mecard.my" in (response_text or ""):
            if "https://my.mecard.my/" not in response_text and "mecard.my/" in response_text:
                response_text = response_text.replace("mecard.my/", "https://my.mecard.my/", 1)
        elif (response_text or "").startswith("mecard.my/") or (response_text or "").startswith("https://my.mecard.my/"):
            from app.services.system_prompts import get_multilingual_greeting

            response_text = get_multilingual_greeting(session.get("language") or "en", contact_name)
        from app.services.system_prompts import is_explicit_handover_request

        if handover_result and is_explicit_handover_request(turn_text or ""):
            from app.services.agent_logic import signed_customer_line

            response_text = signed_customer_line(session.get("language") or "en")

        # 10. Dispatch media, response text, and viewing forms.
        # Recheck the human pause here so a staff reply during the debounce
        # or the model call cancels this public reply.
        self._turn_text = turn_text
        response_text = "" if response_text is None else str(response_text)
        reply_token = None
        try:
            from app.services.chatwoot import bind_public_reply_context

            reply_token = bind_public_reply_context(conversation_id, session, turn_text)
        except Exception:
            reply_token = None
        try:
            dispatch_result = self.dispatch_media_and_response(
                conversation_id=conversation_id,
                images_to_send=images_to_send,
                response_text=response_text,
                agent_result=agent_result,
                customer=customer,
                phone_number=phone_number,
                contact_name=contact_name,
            )
        finally:
            try:
                from app.services.chatwoot import reset_public_reply_context

                reset_public_reply_context(reply_token)
            except Exception:
                pass
        if dispatch_result == "paused":
            self.acknowledge_fetched_batch()
            return {"status": "skipped", "reason": "human_takeover_pause", "conversation_id": conversation_id}
        # 11. State and priority persistence
        locked_persona = str(session.get("persona_locked") or "").strip().lower()
        if locked_persona in {"buyer", "seller", "tenant", "landlord", "agent", "renter"}:
            intent = "tenant" if locked_persona in {"tenant", "renter"} else locked_persona
        else:
            from app.services.role_contract import category_evidence

            evidence = category_evidence(getattr(self, "_turn_text", "") or "")
            if evidence:
                intent = evidence
            else:
                collected = session.get("collected_data") if isinstance(session.get("collected_data"), dict) else {}
                held = str(collected.get("customer_category") or "").strip().lower()
                if held in {"buyer", "seller", "tenant", "landlord", "agent", "renter"}:
                    intent = "tenant" if held in {"tenant", "renter"} else held
                elif str(intent or "").strip().lower() in {"buyer", "seller", "tenant", "landlord", "renter"}:
                    intent = "general"
        assignee_email = agent_result.get("assignee_email")
        self.persist_state_and_labels(
            conversation_id=conversation_id,
            customer=customer,
            lead_temp=lead_temp,
            handover_initiated=handover_initiated,
            role=role,
            intent=intent,
            assignee_email=assignee_email,
            assigned_agent=assigned_agent_name or None,
            assigned_agent_phone=assigned_agent_phone or None,
            is_post_handover_concierge=is_post_handover_concierge,
            photo_no_match=photo_no_match,
            assignment_verified=assignment_verified,
            keep_photo_handover_labels=bool(
                photo_no_match
                or session.get("photo_handover_in_place")
                or session.get("photo_agent_alerted_at")
            ),
            photo_handover_in_place=bool(session.get("photo_handover_in_place")),
            admin_alert_sent_at=session.get("admin_alert_sent_at"),
            low_signal_turn=bool(session.get("low_signal_turn")),
        )

        self.acknowledge_fetched_batch()
        if dispatch_result in {"outbound_blocked", "reply_claimed"}:
            return {"status": "skipped", "reason": dispatch_result, "conversation_id": conversation_id}
        return {
            "status": "success",
            "conversation_id": conversation_id,
            "messages_processed": len(messages),
        }
