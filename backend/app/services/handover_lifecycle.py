"""Clear an unmatched-sign handover when the conversation is resolved.

Dedupe applies only while that handover is still open. Resolving the chat,
or the next inbound after a resolve the webhook missed, drops the flags,
the in-process alert mark, and the photo handover labels.
"""

import datetime
import logging
from typing import Any, Optional

from app.services.lead_handover import forget_admin_alert

logger = logging.getLogger(__name__)

PHOTO_HANDOVER_LABELS = ("photo-needs-agent", "handover_initiated")

# Session and customer metadata that keep a photo handover "already alerted".
PHOTO_HANDOVER_STATE_KEYS = (
    "photo_no_match",
    "photo_agent_alerted_at",
    "admin_alert_sent_at",
    "photo_handover_in_place",
    "photo_handover_labels",
    "photo_agent_alerted",
    "customer_told_unit_check",
    "photo_followup",
)

_RESOLVE_ACTIVITY = "marked resolved"


def handover_flags_present(state: Optional[dict]) -> bool:
    if not isinstance(state, dict):
        return False
    if any(state.get(key) for key in PHOTO_HANDOVER_STATE_KEYS):
        return True
    if state.get("handover_completed") or state.get("public_handover_line") or state.get("bypass_ai"):
        return True
    return state.get("handover_requested") == "photo_no_match"


def metadata_without_handover(metadata: Optional[dict]) -> dict:
    cleaned = dict(metadata or {})
    for key in PHOTO_HANDOVER_STATE_KEYS:
        cleaned.pop(key, None)
    cleaned["handover_completed"] = False
    cleaned.pop("locked_intent", None)
    cleaned.pop("locked_lead_temp", None)
    cleaned.pop("bypass_ai", None)
    cleaned.pop("public_handover_line", None)
    return cleaned


def clear_handover_flags(session: Optional[dict]) -> dict:
    """Remove photo-handover keys from a session dict. Returns the same dict."""
    if not isinstance(session, dict):
        return {}
    for key in PHOTO_HANDOVER_STATE_KEYS:
        session.pop(key, None)
    if session.get("handover_requested") == "photo_no_match":
        session.pop("handover_requested", None)
    session.pop("photo_followup", None)
    session["handover_completed"] = False
    session.pop("locked_intent", None)
    session.pop("locked_lead_temp", None)
    session.pop("post_handover_concierge", None)
    session.pop("public_handover_line", None)
    session.pop("handover_event_fired", None)
    session.pop("human_pause", None)
    # The persona the customer stated stays locked across resolve and reopen.
    session.pop("bypass_ai", None)
    session["handover"] = False
    if session.get("state") == "HANDED_OVER":
        session["state"] = "IN_PROGRESS"
    return session


def labels_without_photo_handover(labels) -> list:
    drop = set(PHOTO_HANDOVER_LABELS)
    return [label for label in (labels or []) if label not in drop]


def _as_utc(value) -> Optional[datetime.datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime.datetime):
        parsed = value
    elif isinstance(value, (int, float)) or str(value).strip().isdigit():
        raw = float(value)
        if raw > 10_000_000_000:
            raw = raw / 1000.0
        return datetime.datetime.fromtimestamp(raw, tz=datetime.timezone.utc)
    else:
        text = str(value).strip().replace("Z", "+00:00")
        try:
            parsed = datetime.datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _message_time(message: dict):
    if not isinstance(message, dict):
        return None
    return _as_utc(message.get("created_at") or message.get("created_at_ms"))


def _message_says_resolved(message: dict) -> bool:
    if not isinstance(message, dict):
        return False
    content = str(message.get("content") or "").lower()
    if _RESOLVE_ACTIVITY in content:
        return True
    conversation = message.get("conversation") if isinstance(message.get("conversation"), dict) else {}
    status = str(message.get("status") or conversation.get("status") or "").strip().lower()
    return status == "resolved"


def reopened_handover_should_clear(messages, alerted_at) -> bool:
    """True when this inbound follows a resolve that is newer than the open handover.

    A resolve that happened before the current alert does not clear it. That is
    a later photo inside the same open handover and stays deduped.
    """
    latest = None
    saw_resolved_status = False
    for message in messages or []:
        if not _message_says_resolved(message):
            continue
        content = str((message or {}).get("content") or "").lower()
        conversation = message.get("conversation") if isinstance(message, dict) and isinstance(message.get("conversation"), dict) else {}
        status = str((message or {}).get("status") or conversation.get("status") or "").strip().lower()
        # The triggering payload can still say resolved even when it has no activity text.
        if status == "resolved" and _RESOLVE_ACTIVITY not in content:
            saw_resolved_status = True
        moment = _message_time(message)
        if moment is not None and (latest is None or moment > latest):
            latest = moment
    if saw_resolved_status and latest is None:
        return True
    if latest is None:
        return False
    alert_time = _as_utc(alerted_at)
    if alert_time is None:
        return True
    return latest > alert_time


def status_event_resolved(payload: Optional[dict]) -> tuple:
    """Return (conversation_id, phone, resolved)."""
    payload = payload if isinstance(payload, dict) else {}
    conversation = payload.get("conversation") if isinstance(payload.get("conversation"), dict) else payload
    conversation_id = conversation.get("id") or payload.get("id")
    status = str(payload.get("status") or conversation.get("status") or "").strip().lower()
    changed = payload.get("changed_attributes") or conversation.get("changed_attributes") or []
    if isinstance(changed, list):
        for item in changed:
            if not isinstance(item, dict):
                continue
            status_change = item.get("status")
            if isinstance(status_change, dict) and status_change.get("current_value"):
                status = str(status_change.get("current_value") or "").strip().lower()
    sender = {}
    meta = conversation.get("meta") if isinstance(conversation.get("meta"), dict) else {}
    if isinstance(meta.get("sender"), dict):
        sender = meta.get("sender") or {}
    phone = str(sender.get("phone_number") or "").strip()
    try:
        conversation_id = int(conversation_id) if conversation_id is not None else None
    except (TypeError, ValueError):
        conversation_id = None
    return conversation_id, phone, status == "resolved"


def clear_photo_handover_state(
    conversation_id,
    *,
    phone_number: str = "",
    session: Optional[dict] = None,
    metadata: Optional[dict] = None,
    save_session=None,
    save_metadata=None,
    read_labels=None,
    write_labels=None,
    reason: str = "resolved",
) -> dict:
    """Forget the open photo handover for this conversation.

    Callers inject the IO. The defaults used by the webhook and the queue
    processor are wired in ``clear_photo_handover_for_conversation``.
    """
    forget_admin_alert(conversation_id)
    cleared_session = clear_handover_flags(session if isinstance(session, dict) else None)
    if save_session and isinstance(session, dict):
        save_session(cleared_session)
    cleaned_meta = metadata_without_handover(metadata)
    if save_metadata:
        save_metadata(cleaned_meta)
    removed = []
    if read_labels and write_labels:
        current = read_labels()
        if isinstance(current, list):
            kept = labels_without_photo_handover(current)
            removed = [label for label in current if label not in kept]
            if removed:
                write_labels(kept)
    logger.info(
        "Photo handover cleared conv=%s reason=%s phone=%s labels_removed=%s",
        conversation_id,
        reason,
        phone_number or "",
        removed,
    )
    return {
        "cleared": True,
        "conversation_id": conversation_id,
        "reason": reason,
        "labels_removed": removed,
        "metadata": cleaned_meta,
        "session": cleared_session,
    }


def _phone_variants(phone: str) -> list:
    raw = str(phone or "").strip()
    digits = raw.replace("+", "").replace(" ", "").replace("-", "")
    found = []
    for item in (raw, digits, f"+{digits}" if digits else ""):
        if item and item not in found:
            found.append(item)
    return found


def _labels_from_details(details) -> Optional[list]:
    if not isinstance(details, dict) or not details:
        return None
    labels = details.get("labels")
    if labels is None and isinstance(details.get("payload"), dict):
        labels = details["payload"].get("labels")
    if isinstance(labels, list):
        return list(labels)
    return None


def clear_photo_handover_for_conversation(
    conversation_id,
    phone_number: str = "",
    *,
    reason: str = "resolved",
    customer=None,
) -> dict:
    """Clear session, customer metadata, dedupe memory, and Chatwoot handover labels."""
    from sqlalchemy.orm.attributes import flag_modified

    from app.db.models import Customer, SessionLocal
    from app.services.chatwoot import apply_label, get_conversation_details
    from app.services.session_manager import SessionManager

    variants = _phone_variants(phone_number)
    held_session = None
    for variant in variants:
        try:
            loaded = SessionManager.get_session(variant)
        except Exception as exc:
            logger.warning("Could not read session for %s: %s", variant, exc)
            continue
        if not isinstance(loaded, dict):
            continue
        clear_handover_flags(loaded)
        try:
            SessionManager.save_session(variant, loaded)
        except Exception as exc:
            logger.warning("Could not save cleared session for %s: %s", variant, exc)
        held_session = loaded

    meta_source = {}
    if customer is not None and isinstance(getattr(customer, "metadata_json", None), dict):
        meta_source = customer.metadata_json
    row = None
    db = None
    try:
        db = SessionLocal()
        if customer is not None and getattr(customer, "id", None):
            row = db.query(Customer).filter(Customer.id == customer.id).first()
        if row is None and variants:
            row = db.query(Customer).filter(Customer.id.in_(variants)).first()
        if row is None and conversation_id:
            try:
                row = db.query(Customer).filter(
                    Customer.conversation_ids.contains([conversation_id])
                ).first()
            except Exception as exc:
                logger.warning("Could not look up customer by conversation %s: %s", conversation_id, exc)
        if row is not None and isinstance(row.metadata_json, dict):
            meta_source = row.metadata_json
            for variant in _phone_variants(str(row.id)):
                if variant in variants:
                    continue
                try:
                    loaded = SessionManager.get_session(variant)
                    if isinstance(loaded, dict):
                        clear_handover_flags(loaded)
                        SessionManager.save_session(variant, loaded)
                        held_session = loaded
                except Exception:
                    pass
    except Exception as exc:
        logger.warning("Could not open customer row for conv %s: %s", conversation_id, exc)
        row = None

    def _save_metadata(cleaned):
        if row is not None and db is not None:
            row.metadata_json = cleaned
            try:
                flag_modified(row, "metadata_json")
            except Exception:
                pass
            db.commit()
        if customer is not None:
            customer.metadata_json = cleaned

    def _read_labels():
        try:
            return _labels_from_details(get_conversation_details(conversation_id))
        except Exception as exc:
            logger.warning("Could not read labels for conv %s: %s", conversation_id, exc)
            return None

    def _write_labels(kept):
        apply_label(conversation_id, kept)

    try:
        return clear_photo_handover_state(
            conversation_id,
            phone_number=phone_number or (str(getattr(row, "id", "") or "")),
            session=held_session if isinstance(held_session, dict) else {},
            metadata=meta_source,
            save_session=None,
            save_metadata=_save_metadata,
            read_labels=_read_labels,
            write_labels=_write_labels,
            reason=reason,
        )
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass


def handle_status_changed(payload: Optional[dict]) -> dict:
    """Chatwoot conversation_status_changed. Only a resolve ends the handover."""
    conversation_id, phone, resolved = status_event_resolved(payload)
    if not resolved or not conversation_id:
        return {"status": "ignored", "reason": "not a resolved conversation"}
    try:
        clear_photo_handover_for_conversation(
            conversation_id,
            phone_number=phone,
            reason="resolved",
        )
    except Exception as exc:
        logger.warning("Could not clear photo handover on resolve conv=%s: %s", conversation_id, exc)
        return {"status": "error", "conversation_id": conversation_id, "reason": str(exc)}
    return {"status": "handover_cleared", "conversation_id": conversation_id}
