"""Resolve a Chatwoot contact without inventing a phone or sharing ``session:``.

Order: sender phone, conversation meta phone, a digit identifier, then a digit
``source_id``. Anything else (a Meta BSUID such as ``MY.…``) becomes its own
``cw:{contact_id}`` customer and session. Logs name the id kind only.
"""

import logging
import re
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_E164 = re.compile(r"^\+[1-9]\d{1,14}$")
_DIGIT_ID = re.compile(r"^\d{8,15}$")
_BSUID = re.compile(r"^[A-Za-z]{2}\.[A-Za-z0-9]+$")
_AUTH_TEMPLATE = re.compile(
    r"otp|one[_-]?time|authentication|auth[_-]?code|authcode|verify(?:_code)?|verification",
    re.IGNORECASE,
)


def is_e164(value: Any) -> bool:
    return bool(_E164.match(str(value or "").strip()))


def is_digit_identifier(value: Any) -> bool:
    return bool(_DIGIT_ID.match(str(value or "").strip()))


def is_bsuid(value: Any) -> bool:
    text = str(value or "").strip()
    if not text or is_digit_identifier(text) or is_e164(text):
        return False
    if _BSUID.match(text):
        return True
    return "." in text and bool(re.search(r"[A-Za-z]", text))


def is_synthetic_customer_id(value: Any) -> bool:
    return str(value or "").strip().lower().startswith("cw:")


def to_e164(value: Any) -> Optional[str]:
    """Digit wa_id or a local 01x mobile becomes E.164. A BSUID does not."""
    raw = str(value or "").strip()
    if not raw or is_bsuid(raw) or is_synthetic_customer_id(raw):
        return None
    if is_e164(raw):
        return raw
    compact = re.sub(r"[\s().-]", "", raw)
    if not re.fullmatch(r"\+?\d{8,15}", compact):
        return None
    digits = compact[1:] if compact.startswith("+") else compact
    if not _DIGIT_ID.match(digits):
        return None
    if digits.startswith("0"):
        if digits.startswith("01") and len(digits) in (10, 11):
            digits = "60" + digits[1:]
        else:
            return None
    candidate = "+" + digits
    if is_e164(candidate):
        return candidate
    return None


def identity_kind(value: Any) -> str:
    if is_synthetic_customer_id(value):
        return "chatwoot"
    if to_e164(value):
        return "phone"
    if is_bsuid(value):
        return "bsuid"
    if not str(value or "").strip():
        return "empty"
    return "chatwoot"


def is_authentication_template(template_name: str) -> bool:
    """Meta error 131062: authentication templates cannot be sent to a BSUID."""
    return bool(_AUTH_TEMPLATE.search(str(template_name or "")))


def whatsapp_username(sender: Optional[Dict[str, Any]]) -> Optional[str]:
    """WhatsApp username from a Chatwoot contact payload. Not a phone and not a BSUID."""
    if not isinstance(sender, dict):
        return None
    attrs = sender.get("additional_attributes") or {}
    if not isinstance(attrs, dict):
        attrs = {}
    raw = attrs.get("social_whatsapp_user_name")
    if not raw:
        profiles = attrs.get("social_profiles") or {}
        if isinstance(profiles, dict):
            raw = profiles.get("whatsapp")
    text = str(raw or "").strip().lstrip("@")
    # Strict ``CC.token`` only. A dotted handle such as ``aina.land`` is a username.
    if not text or _BSUID.match(text) or is_synthetic_customer_id(text):
        return None
    return text


def alert_phone_label(value: Any, username: Any = None, *, empty_label: str = "no number") -> str:
    """Text for a template phone slot or a briefing. Never a ``cw:`` id or a BSUID.

    A real E.164 is kept. Otherwise the WhatsApp username is used. Anything else
    (blank, ``cw:``, BSUID, the string ``None``) becomes ``empty_label``. An
    explicit non-phone label such as ``N/A (Admin Simulation)`` is kept.
    """
    e164 = to_e164(value)
    if e164:
        return e164
    user = str(username or "").strip().lstrip("@")
    if user and not _BSUID.match(user) and not is_synthetic_customer_id(user):
        return user
    text = str(value or "").strip()
    if text and not is_synthetic_customer_id(text) and not is_bsuid(text):
        if text.lower() in {"n/a", "no phone", "no number", "none"}:
            return empty_label
        return text
    return empty_label


def graph_customer_destination(value: Any) -> Optional[str]:
    """E.164 suitable for Graph ``to``. ``cw:`` ids and BSUIDs are not."""
    if "simulation" in str(value or "").lower():
        return None
    return to_e164(value)


def customer_id_from_chatwoot_contact(contact: Optional[Dict[str, Any]]) -> Optional[str]:
    """CRM primary key for a Chatwoot contact.

    E.164 from ``phone_number``, a digit ``identifier``, or a digit
    ``contact_inboxes.source_id``. A BSUID or other non-E.164 identifier is not
    a customer id. Phone-less contacts with an id are ``cw:{contact id}``.
    """
    if not isinstance(contact, dict):
        return None
    phone = to_e164(contact.get("phone_number"))
    if phone:
        return phone
    if is_digit_identifier(contact.get("identifier")):
        phone = to_e164(contact.get("identifier"))
        if phone:
            return phone
    inboxes = contact.get("contact_inboxes") or []
    if isinstance(inboxes, list):
        for inbox in inboxes:
            if not isinstance(inbox, dict):
                continue
            if is_digit_identifier(inbox.get("source_id")):
                phone = to_e164(inbox.get("source_id"))
                if phone:
                    return phone
    contact_id = contact.get("id")
    if contact_id in (None, ""):
        return None
    return f"cw:{contact_id}"


def transcript_phone_label(
    sender: Optional[Dict[str, Any]] = None,
    *,
    customer_id: Any = None,
    customer_metadata: Optional[Dict[str, Any]] = None,
) -> str:
    """Phone line on a transcript. Username or ``no number``, never a BSUID or ``cw:`` id."""
    sender = sender if isinstance(sender, dict) else {}
    meta = customer_metadata if isinstance(customer_metadata, dict) else {}
    username = whatsapp_username(sender) or meta.get("whatsapp_username")
    e164 = to_e164(sender.get("phone_number"))
    if not e164 and is_digit_identifier(sender.get("identifier")):
        e164 = to_e164(sender.get("identifier"))
    if not e164:
        e164 = to_e164(customer_id)
    return alert_phone_label(e164, username)


def meta_destination_fields(destination: Any) -> Dict[str, str]:
    """Cloud API addressing.

    A BSUID goes in ``recipient``. A real phone stays in ``to`` as digits.
    A ``cw:`` id or any other non-E.164 value is not a destination: the dict is
    empty and the caller must skip the send. Digits are not scraped out of a
    synthetic id, so ``cw:12345678`` never becomes ``to``.
    """
    text = str(destination or "").strip()
    if not text or is_synthetic_customer_id(text):
        return {}
    if is_bsuid(text):
        return {"recipient": text}
    e164 = to_e164(text)
    if e164:
        return {"to": e164[1:]}
    return {}


def log_contact_identity(kind: str) -> None:
    """Kind only. The value is never written."""
    logger.info("contact identity kind=%s value=%s", kind or "empty", "[redacted]")


def _nested(mapping: Dict[str, Any], *keys) -> Dict[str, Any]:
    current = mapping or {}
    for key in keys:
        if not isinstance(current, dict):
            return {}
        current = current.get(key) or {}
    return current if isinstance(current, dict) else {}


def resolve_contact_identity(
    sender: Optional[Dict[str, Any]] = None,
    conversation: Optional[Dict[str, Any]] = None,
    conversation_id: Any = None,
    inbox_id: Any = None,
) -> Dict[str, Any]:
    """Pick one stable customer id. Never the empty string."""
    sender = sender or {}
    conversation = conversation or {}
    meta_sender = _nested(conversation, "meta", "sender")
    contact_inbox = {}
    if isinstance(conversation.get("contact_inbox"), dict):
        contact_inbox = conversation.get("contact_inbox") or {}
    elif isinstance(sender.get("contact_inbox"), dict):
        contact_inbox = sender.get("contact_inbox") or {}

    source_id = contact_inbox.get("source_id") or conversation.get("source_id") or ""
    identifier = sender.get("identifier") or meta_sender.get("identifier") or ""
    contact_id = sender.get("id") or meta_sender.get("id")

    phone = to_e164(sender.get("phone_number")) or to_e164(meta_sender.get("phone_number"))
    if not phone and is_digit_identifier(identifier):
        phone = to_e164(identifier)
    if not phone and is_digit_identifier(source_id):
        phone = to_e164(source_id)

    if phone:
        kind = "phone"
        customer_id = phone
        phone_missing = False
    else:
        raw_other = str(source_id or identifier or "").strip()
        if is_bsuid(raw_other):
            kind = "bsuid"
        elif raw_other:
            kind = "chatwoot"
        else:
            kind = "chatwoot"
        if contact_id not in (None, ""):
            customer_id = f"cw:{contact_id}"
        elif conversation_id not in (None, ""):
            customer_id = f"cw:conv:{conversation_id}"
        else:
            customer_id = "cw:unknown"
        phone_missing = True

    log_contact_identity(kind)
    return {
        "customer_id": customer_id,
        "session_key": customer_id,
        "phone_e164": phone,
        "phone_missing": phone_missing,
        "kind": kind,
        "source_id_kind": identity_kind(source_id) if source_id else identity_kind(identifier),
        "chatwoot_contact_id": contact_id,
        "inbox_id": inbox_id,
        "conversation_id": conversation_id,
    }
