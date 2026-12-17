"""Pause auto-replies when a human agent speaks, and label them in history.

The bot's own sends are stamped with content_attributes.source = ihc_backend
and/or sent as the AI Agent identity. Those must not start the pause.
A Chatwoot UI send from a staff user, and an outgoing echo with no bot
identity, does.
"""

import json
import logging
import re
import time
from typing import Any, Callable, Dict, Optional

from app.services.chatwoot import IHC_BACKEND_SOURCE
from app.services.general_assignee import _identity_is_bot
from app.services.phase0_flags import (
    history_human_label_enabled,
    human_pause_minutes,
    human_takeover_pause_enabled,
)

logger = logging.getLogger(__name__)

PAUSE_KEY = "human_active:{conversation_id}"
PAUSE_NOTED_KEY = "human_pause_noted:{conversation_id}"
BOT_SOURCE = IHC_BACKEND_SOURCE["source"]

_PHONE_RUN = re.compile(r"\d{6,}")
_EMAIL = re.compile(r"@", re.IGNORECASE)
_ECHO_KEYS = {
    "echo",
    "is_echo",
    "external_echo",
    "smb_message_echo",
    "smb_message_echoes",
    "whatsapp_echo",
    "from_echo",
}
_ECHO_SOURCES = {"echo", "whatsapp_echo", "smb_message_echoes", "smb_message_echo"}
_ACTIVITY_TYPES = {2, "2", "activity"}
_TEMPLATE_TYPES = {3, "3", "template"}
_INCOMING_TYPES = {0, "0", "incoming"}
_OUTGOING_TYPES = {1, "1", "outgoing"}

PAUSE_NOTE = (
    "AI replies are paused because a teammate sent a message in this chat. "
    "Post a private note /resume, or resolve and reopen the conversation, to let the bot reply again."
)
RESUME_NOTE = "AI replies resumed for this conversation."


_pause_now = time.time


def set_pause_clock(clock) -> None:
    """Tests and the simulator inject a clock. Production uses time.time."""
    global _pause_now
    _pause_now = clock or time.time


def pause_note_text(language: str = "en") -> str:
    from app.services.canned_lines import line

    return line("staff.pause_note", language, PAUSE_NOTE) or PAUSE_NOTE


def resume_note_text(language: str = "en") -> str:
    from app.services.canned_lines import line

    return line("staff.resume_note", language, RESUME_NOTE) or RESUME_NOTE


def _conversation_id(payload: Dict[str, Any]) -> Optional[int]:
    conversation = payload.get("conversation") if isinstance(payload.get("conversation"), dict) else {}
    raw = conversation.get("id") or payload.get("conversation_id")
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _sender(payload: Dict[str, Any]) -> Dict[str, Any]:
    sender = payload.get("sender")
    return sender if isinstance(sender, dict) else {}


def _attributes(payload: Dict[str, Any]) -> Dict[str, Any]:
    attrs = payload.get("content_attributes")
    return attrs if isinstance(attrs, dict) else {}


def _message_type(payload: Dict[str, Any]):
    return payload.get("message_type")


def outgoing_is_bot(payload: Dict[str, Any]) -> bool:
    """True for a send the bot itself made."""
    attrs = _attributes(payload)
    source = str(attrs.get("source") or "").strip().lower()
    if source == BOT_SOURCE:
        return True
    sender = _sender(payload)
    sender_type = str(sender.get("type") or "").strip().lower()
    if sender_type in {"agent_bot", "agentbot"}:
        return True
    return _identity_is_bot(
        name=str(sender.get("name") or ""),
        email=str(sender.get("email") or ""),
        username=str(sender.get("available_name") or sender.get("username") or ""),
        agent_id=sender.get("id"),
    )


def outgoing_is_echo(payload: Dict[str, Any]) -> bool:
    """WhatsApp phone-app echoes, when Chatwoot stores them as outgoing."""
    attrs = _attributes(payload)
    for key, value in attrs.items():
        if str(key).strip().lower() in _ECHO_KEYS and value not in (None, "", False, 0):
            return True
    source = str(attrs.get("source") or "").strip().lower()
    if source in _ECHO_SOURCES:
        return True
    sender = payload.get("sender")
    message_type = _message_type(payload)
    if message_type in _OUTGOING_TYPES and not payload.get("private") and sender in (None, "", {}):
        return True
    return False


def is_human_outgoing(payload: Dict[str, Any]) -> bool:
    """
    A customer-visible message from a person on the team, or a phone-app echo.

    Private notes, activity rows, templates, and the bot's own sends are not this.
    """
    if payload.get("private") is True:
        return False
    message_type = _message_type(payload)
    if message_type in _ACTIVITY_TYPES or message_type in _TEMPLATE_TYPES:
        return False
    if message_type not in _OUTGOING_TYPES:
        return False
    if outgoing_is_bot(payload):
        return False
    if outgoing_is_echo(payload):
        return True
    sender = _sender(payload)
    sender_type = str(sender.get("type") or "").strip().lower()
    if sender_type == "contact":
        return False
    if sender_type in {"user", "agent"}:
        return True
    # An outgoing row with no bot identity and no contact sender is treated as staff
    # so a phone-app echo is not ignored.
    return sender_type == "" or not sender


def safe_agent_name(sender: Any) -> str:
    """A short staff display name with no phone number and no email."""
    if not isinstance(sender, dict):
        return ""
    name = str(sender.get("name") or sender.get("available_name") or "").strip()
    if not name or _EMAIL.search(name) or _PHONE_RUN.search(name):
        return ""
    if len(name) > 40:
        return ""
    return name


def history_label(message: Dict[str, Any]) -> str:
    """
    User, Assistant, or Agent (human).

    Activity rows return "" so the caller skips them. Bot sends stay Assistant
    so existing Assistant: checks keep working.
    """
    message_type = message.get("message_type")
    if message_type in _ACTIVITY_TYPES:
        return ""
    if message_type in _INCOMING_TYPES:
        return "User"
    if message_type not in _OUTGOING_TYPES | _TEMPLATE_TYPES:
        # Unknown non-incoming rows are not customer text.
        if message_type not in _OUTGOING_TYPES:
            return ""
    if not history_human_label_enabled() or outgoing_is_bot(message):
        return "Assistant"
    name = safe_agent_name(message.get("sender"))
    if name:
        return f"Agent (human, {name})"
    return "Agent (human)"


def log_outgoing_sender(payload: Dict[str, Any]) -> None:
    """INFO log of sender shape. No message body and no phone number."""
    sender = _sender(payload)
    attrs = _attributes(payload)
    sender_id = sender.get("id")
    if isinstance(sender_id, str) and sender_id.isdigit():
        sender_id_log = sender_id
    elif isinstance(sender_id, int) and not isinstance(sender_id, bool):
        sender_id_log = str(sender_id)
    else:
        sender_id_log = "none"
    source = str(attrs.get("source") or "")
    if _PHONE_RUN.search(source) or _EMAIL.search(source) or len(source) > 40:
        source_log = "redacted" if source else ""
    else:
        source_log = source
    attr_keys = sorted(
        str(key) for key in attrs.keys()
        if "phone" not in str(key).lower() and "content" not in str(key).lower()
    )
    logger.info(
        "outgoing_sender conv=%s message_type=%s private=%s sender_type=%s sender_id=%s "
        "source=%s attr_keys=%s echo=%s bot=%s human=%s",
        _conversation_id(payload),
        _message_type(payload),
        bool(payload.get("private")),
        sender.get("type") or "",
        sender_id_log,
        source_log,
        ",".join(attr_keys),
        outgoing_is_echo(payload),
        outgoing_is_bot(payload),
        is_human_outgoing(payload),
    )


def _pause_key(conversation_id: int) -> str:
    return PAUSE_KEY.format(conversation_id=conversation_id)


def _noted_key(conversation_id: int) -> str:
    return PAUSE_NOTED_KEY.format(conversation_id=conversation_id)


_pause_now = time.time


def set_pause_clock(clock) -> None:
    """Tests and the simulator inject a clock. Production uses time.time."""
    global _pause_now
    _pause_now = clock or time.time


def mark_human_pause(redis_client, conversation_id: int) -> bool:
    if not human_takeover_pause_enabled() or not conversation_id:
        return False
    ttl = human_pause_minutes() * 60
    try:
        redis_client.set(_pause_key(conversation_id), str(_pause_now()), ex=ttl)
        return True
    except Exception as exc:
        logger.warning("Could not set human pause conv=%s: %s", conversation_id, exc)
        return False


def clear_human_pause(redis_client, conversation_id: int) -> None:
    if not conversation_id or redis_client is None:
        return
    try:
        redis_client.delete(_pause_key(conversation_id))
        redis_client.delete(_noted_key(conversation_id))
    except Exception as exc:
        logger.warning("Could not clear human pause conv=%s: %s", conversation_id, exc)


def human_pause_active(redis_client, conversation_id: int) -> bool:
    if not human_takeover_pause_enabled() or not conversation_id or redis_client is None:
        return False
    try:
        raw = redis_client.get(_pause_key(conversation_id))
    except Exception as exc:
        logger.warning("Could not read human pause conv=%s: %s", conversation_id, exc)
        return False
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="ignore")
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        started = float(raw.strip())
    except ValueError:
        return True
    if _pause_now() - started >= human_pause_minutes() * 60:
        clear_human_pause(redis_client, conversation_id)
        return False
    return True


def conversation_language(payload: Optional[dict], redis_client) -> str:
    """Language stored on the customer's session, else English."""
    payload = payload if isinstance(payload, dict) else {}
    conversation = payload.get("conversation") if isinstance(payload.get("conversation"), dict) else {}
    meta = conversation.get("meta") if isinstance(conversation.get("meta"), dict) else {}
    sender = meta.get("sender") if isinstance(meta.get("sender"), dict) else {}
    phone = str(sender.get("phone_number") or "").strip()
    if phone and redis_client is not None:
        try:
            raw = redis_client.get(f"session:{phone}")
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="ignore")
            if isinstance(raw, str) and raw.strip().startswith("{"):
                language = json.loads(raw).get("language")
                if language in {"en", "ms", "zh"}:
                    return language
        except Exception:
            logger.warning("Could not read conversation language")
    return "en"


def note_pause_once(
    redis_client,
    conversation_id: int,
    note_fn: Optional[Callable[[int, str], Any]] = None,
    language: str = "en",
) -> bool:
    """Post one private note per pause window. Failures do not raise."""
    if not conversation_id or redis_client is None or note_fn is None:
        return False
    ttl = human_pause_minutes() * 60
    try:
        first = redis_client.set(_noted_key(conversation_id), "1", nx=True, ex=ttl)
    except Exception as exc:
        logger.warning("Could not record pause note conv=%s: %s", conversation_id, exc)
        return False
    if not first:
        return False
    try:
        note_fn(conversation_id, pause_note_text(language or "en"))
        return True
    except Exception as exc:
        logger.warning("Could not post pause note conv=%s: %s", conversation_id, exc)
        return False


def handle_non_incoming_message(payload: Dict[str, Any], redis_client) -> Dict[str, Any]:
    """
    Outgoing webhook branch. Never queues a customer reply.

    A human send or echo sets the pause. The bot's own send does not.
    """
    log_outgoing_sender(payload)
    conversation_id = _conversation_id(payload)
    if is_human_outgoing(payload) and human_takeover_pause_enabled():
        marked = mark_human_pause(redis_client, conversation_id) if conversation_id else False
        return {
            "status": "human_pause_set" if marked else "ignored",
            "reason": "human_outgoing",
            "conversation_id": conversation_id,
        }
    message_type = _message_type(payload)
    logger.info("Ignoring webhook, not an incoming customer message (was %s)", message_type)
    return {"status": "ignored", "reason": "not an incoming customer message"}


def status_resumes_bot(payload: Optional[dict]) -> Optional[int]:
    """Conversation id when a resolve or reopen should clear the pause."""
    payload = payload if isinstance(payload, dict) else {}
    conversation = payload.get("conversation") if isinstance(payload.get("conversation"), dict) else payload
    status = str(payload.get("status") or conversation.get("status") or "").strip().lower()
    changed = payload.get("changed_attributes") or conversation.get("changed_attributes") or []
    if isinstance(changed, list):
        for item in changed:
            if not isinstance(item, dict):
                continue
            status_change = item.get("status")
            if isinstance(status_change, dict) and status_change.get("current_value"):
                status = str(status_change.get("current_value") or "").strip().lower()
    if status not in {"resolved", "open"}:
        return None
    raw = conversation.get("id") or payload.get("id")
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def clear_pause_on_status(payload: Optional[dict], redis_client) -> Optional[int]:
    conversation_id = status_resumes_bot(payload)
    if conversation_id:
        clear_human_pause(redis_client, conversation_id)
        logger.info("human pause cleared conv=%s reason=status", conversation_id)
    return conversation_id
