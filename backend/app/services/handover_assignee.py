"""Shared notify step for photo no-match and undeliverable sends.

The WhatsApp alert uses the same recipient list as a specialist no-match:
Irene, then the other admin number, then every active admin. That list is
``LeadHandoverService.get_admin_recipients`` with the untagged-pool flag left
off. The general pool is still resolved so the conversation can be assigned
to the admin team, or left unassigned when that team is unset. Nobody from
the pool is assigned individually. Specialist score, tie, and
intent_incompatible routing does not come through here.
"""

import logging
import os
from typing import Any, Dict, List, Optional

from app.services.chatwoot import assign_team, unassign_agent
from app.services.general_assignee import (
    is_general_pool_member,
    notification_recipients,
    resolve_general_pool,
)
from app.services.lead_handover import LeadHandoverService, admin_alert_should_suppress

logger = logging.getLogger(__name__)

NO_GENERAL_ASSIGNEE = "No general assignee was found."
NO_POOL_MEMBER_NOTE = "no pool member"
UNASSIGNED_OK = "The conversation stays open and is unassigned."
UNASSIGNED_FAILED = "Unassign failed; the previous assignee is unchanged."


def configured_admin_team_id() -> Optional[int]:
    """Chatwoot team for the admin pool. Unset, blank, or non-numeric means none.

    Compose is not changed here. Set ``CHATWOOT_ADMIN_TEAM_ID`` on the API
    and worker when Ops has created the team. Until then the assignee is cleared.
    """
    raw = (os.getenv("CHATWOOT_ADMIN_TEAM_ID") or "").strip()
    if not raw:
        return None
    try:
        team_id = int(raw)
    except ValueError:
        logger.warning("CHATWOOT_ADMIN_TEAM_ID is not an integer (%s). Team assign skipped.", raw)
        return None
    if team_id <= 0:
        logger.warning("CHATWOOT_ADMIN_TEAM_ID must be a positive id. Team assign skipped.")
        return None
    return team_id


def image_data_urls(messages) -> list:
    """Chatwoot image attachment data_urls from queued webhook messages."""
    found = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        for attachment in message.get("attachments") or []:
            if not isinstance(attachment, dict):
                continue
            if str(attachment.get("file_type") or "").lower() != "image":
                continue
            url = str(attachment.get("data_url") or attachment.get("thumb_url") or "").strip()
            if url and url not in found:
                found.append(url)
    return found


def with_photo_links(note: str, photo_urls) -> str:
    """Append photo links. None means this handover is not a photo turn."""
    if photo_urls is None:
        return note
    urls = []
    for url in photo_urls:
        text = str(url or "").strip()
        if text and text not in urls:
            urls.append(text)
    if urls:
        lines = "\n".join(f"Photo: {url}" for url in urls)
    else:
        lines = "Photo: no attachment URL on the triggering message."
    return f"{(note or '').rstrip()}\n{lines}"


def combined_recipient_names(pool_recipients, admin_list) -> List[str]:
    """One display list covering the pool note and the admin-alert note.

    Names are kept in pool order, then alert order. The same display name is
    listed once. Phone dedupe stays in the WhatsApp send, not in this line,
    so a pool member who shares Irene's number is still named.
    """
    names = []
    seen = set()
    for item in list(pool_recipients or []) + list(admin_list or []):
        name = str((item or {}).get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


def _clear_assignee(conversation_id: int) -> bool:
    if not conversation_id:
        return False
    try:
        return bool(unassign_agent(conversation_id))
    except Exception as exc:
        logger.warning("Could not unassign conversation %s: %s", conversation_id, exc)
        return False


def handover_without_specialist(
    conversation_id: int,
    *,
    reason: str,
    note: str,
    customer_name: str = "",
    customer_phone: str = "",
    whatsapp_username: str = "",
    intent: str = "",
    location: str = "",
    property_type: str = "",
    budget: str = "",
    conversation_summary: str = "",
    cw_link: str = "",
    inbox_id: int = 1,
    service: Optional[LeadHandoverService] = None,
    assignees: Optional[List[Any]] = None,
    photo_urls: Optional[List[str]] = None,
    skip_admin_alert: bool = False,
    customer_told_unit_check: bool = False,
    handover_active: bool = False,
    alert_already_sent: bool = False,
    db: Optional[Any] = None,
) -> Dict[str, Any]:
    """Alert the no-match admin list. Do not assign a specialist."""
    service = service or LeadHandoverService()
    note = with_photo_links(note, photo_urls)
    duplicate_alert = skip_admin_alert or admin_alert_should_suppress(
        conversation_id, handover_active, alert_already_sent
    )
    if duplicate_alert:
        body = (
            f"{note}\nPhoto handover is already in place. Duplicate admin alert skipped."
        ).strip()
        if conversation_id:
            try:
                service.send_private_note_func(conversation_id, body)
            except Exception as exc:
                logger.warning("Could not post duplicate photo note: %s", exc)
        logger.info(
            "Admin alert suppressed conv=%s reason=handover_active",
            conversation_id,
        )
        logger.info("photo handover duplicate admin alert skipped conversation_id=%s", conversation_id)
        return {
            "assignment_verified": False,
            "assigned_agents": [],
            "admin_alert": False,
            "alert_skipped": True,
            "alert_suppressed": True,
            "unassigned": False,
            "reason": reason,
        }
    lookup_error = None
    if assignees is None:
        pool = resolve_general_pool(db)
        raw_members = list(pool.get("users") or [])
        lookup_error = pool.get("error")
    else:
        raw_members = list(assignees)
    qualifying = [] if lookup_error else [user for user in raw_members if is_general_pool_member(user)]
    recipients = notification_recipients(qualifying) if qualifying else []
    pool_empty = lookup_error is None and not qualifying

    team_id = configured_admin_team_id()
    team_assigned = False
    cleared = False
    if team_id and conversation_id:
        try:
            team_assigned = bool(assign_team(conversation_id, team_id))
        except Exception as exc:
            logger.warning("Could not assign conversation %s to team %s: %s", conversation_id, team_id, exc)
            team_assigned = False
    if not team_assigned:
        cleared = _clear_assignee(conversation_id)

    if lookup_error:
        lead = f"General pool lookup failed ({lookup_error})."
        tail = UNASSIGNED_OK if cleared else UNASSIGNED_FAILED
        context = f"{note}\n{lead} {tail}".strip()
    elif pool_empty:
        tail = UNASSIGNED_OK if cleared else UNASSIGNED_FAILED
        context = f"{note}\n{NO_GENERAL_ASSIGNEE} {tail}".strip()
    elif not recipients:
        context = f"{note}\nNo pool admin has a phone on file.".strip()
    else:
        context = (note or "").strip()
    alert = {}
    alert_db = db
    close_alert_db = False
    if alert_db is None:
        try:
            alert_db = service.session_factory()
            close_alert_db = True
        except Exception as exc:
            logger.warning("Could not open a session for admin alert recipients: %s", exc)
            alert_db = None
    try:
        told_check = bool(customer_told_unit_check) or reason == "photo_no_match"
        alert = service._alert_admins_no_specialist(
            conversation_id=conversation_id,
            reason=reason,
            score=0,
            db=alert_db,
            customer_name=customer_name,
            customer_phone=customer_phone or "",
            whatsapp_username=whatsapp_username,
            intent=intent or "TENANT",
            location=location or "Not Specified",
            property_type=property_type or "General Inquiry",
            budget=budget or "Not Specified",
            conversation_summary=conversation_summary or note,
            cw_link=cw_link,
            inbox_id=inbox_id,
            template_phone_number_id="",
            customer_told_unit_check=told_check,
            handover_active=handover_active,
            alert_already_sent=alert_already_sent,
            post_private_note=False,
        )
    except Exception as exc:
        logger.warning("Admin alert failed for %s: %s", reason, exc)
        alert = {"error": str(exc)}
    finally:
        if close_alert_db and alert_db is not None:
            try:
                alert_db.close()
            except Exception:
                pass
    names = combined_recipient_names(
        [],
        (alert or {}).get("admin_alert_recipients") or [],
    )
    parts = [context]
    if not (alert or {}).get("alert_suppressed") and not (alert or {}).get("error"):
        told_check = bool(customer_told_unit_check) or reason == "photo_no_match"
        promise_line = (
            "The customer was told we will check this unit and update them in this chat."
            if told_check
            else "No customer contact was promised."
        )
        score = (alert or {}).get("winning_score", 0)
        parts.append(
            f"Admin-only handover ({reason}, score {score}). "
            "No specialist covers this location and property type. "
            "No specialist was named. "
            f"{promise_line}"
        )
    if names:
        parts.append("Notified: " + ", ".join(names) + ".")
    body = "\n".join(part for part in parts if part).strip()
    if conversation_id and body:
        try:
            service.send_private_note_func(conversation_id, body)
        except Exception as exc:
            logger.warning("Could not post handover note: %s", exc)
        if pool_empty:
            try:
                service.send_private_note_func(conversation_id, NO_POOL_MEMBER_NOTE)
            except Exception as exc:
                logger.warning("Could not post empty-pool note: %s", exc)
    if conversation_id:
        try:
            service.update_status_func(conversation_id, "open")
        except Exception as exc:
            logger.warning("Could not leave conversation open: %s", exc)
    suppressed = bool((alert or {}).get("alert_suppressed"))
    return {
        "assignment_verified": False,
        "assigned_agents": [],
        "admin_alert": not suppressed and not (alert or {}).get("error"),
        "alert_suppressed": suppressed,
        "unassigned": cleared,
        "team_assigned": team_assigned,
        "team_id": team_id if team_assigned else None,
        "notified": names,
        "reason": reason,
        "alert": alert,
    }
