"""General Pool assignees for photo no-match and undeliverable handovers.

Nick, 2 Dec 2026: the default pool is admins in ``crm_users`` who are not marked
with any tags. A tag is a non-blank ``assigned_locations`` or
``assigned_property_types`` value. NULL, ``[]``, ``''``, and a list of only
blank strings are untagged. The dashboard shows that same empty state as
"General Pool" (``property-dashboard/src/pages/UsersManagement.jsx``).

The previous pool was active, approved employees and agents with
``receive_lead_handovers`` true and no tags. Admins were excluded by role, so
the pool was empty and every photo or undeliverable handover unassigned.

There is no round-robin. One assignee is chosen: the qualifying admin with
the earliest ``created_at``, then the lowest id string, who maps to a real
Chatwoot agent that is not the bot. ``handover_without_specialist`` still
assigns every user it is given; this resolver gives it that one user.

Legacy ``specialization_*`` columns are not a second tag set. On ``User`` they
are properties over ``assigned_*`` (``models.py``).
"""

import logging
import os
import re
from typing import Any, List, Optional

from sqlalchemy import func, or_

from app.db.models import SessionLocal, User
from app.services.chatwoot import get_chatwoot_agent_by_email

logger = logging.getLogger(__name__)

_POOL_ROLE = "admin"

# Nick's rule is "admins not marked with any tags", not an opt-in flag.
# ``receive_lead_handovers`` defaults to TRUE (``User`` column default and the
# ``ADD COLUMN ... DEFAULT TRUE`` migration in models.py). The dashboard and
# the user API never read or write it (UsersManagement.jsx, users.py, auth.py),
# so an admin cannot see or clear it. Requiring it would only drop an admin
# whose column was cleared outside the UI, which recreates an empty pool.
# Specialist scoring does not use the column either. Leave the requirement off.
# Set this to True to restore the old opt-in check for the admin pool.
GENERAL_POOL_REQUIRES_RECEIVE_LEAD_HANDOVERS = False

# Chatwoot display name of the bot account. Compacted so "AI Agent",
# "ai_agent", and "ai-agent" match. No production agent id is hard-coded:
# staging's AI Agent is id 1, and that id is applied only when this process
# looks like staging or when CHATWOOT_BOT_AGENT_ID is set.
_BOT_COMPACT_NAMES = frozenset({"aiagent"})
_COMPACT_RE = re.compile(r"[^a-z0-9]+")


def _is_staging_env() -> bool:
    return (
        os.getenv("DB_HOST") == "whatsapp_ai_db_staging"
        or "staging" in os.getenv("REDIS_HOST", "")
        or os.getenv("APP_ENV") == "staging"
        or os.getenv("ENVIRONMENT", "").lower() == "staging"
    )


def configured_bot_agent_ids() -> set:
    """Chatwoot user ids that are the bot, never a human assignee.

    ``CHATWOOT_BOT_AGENT_ID`` (comma-separated) wins. When it is unset and the
    process is staging, id 1 is included. Otherwise no id is assumed, so a
    production agent who happens to be id 1 is not dropped on name-miss.
    """
    raw = (os.getenv("CHATWOOT_BOT_AGENT_ID") or "").strip()
    if raw:
        ids = set()
        for part in raw.replace(";", ",").split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                ids.add(int(part))
        return ids
    if _is_staging_env():
        return {1}
    return set()


def configured_bot_emails() -> set:
    raw = (os.getenv("CHATWOOT_BOT_AGENT_EMAIL") or "").strip()
    if not raw:
        return set()
    return {part.strip().casefold() for part in raw.replace(";", ",").split(",") if part.strip()}


def _compact(value: Any) -> str:
    return _COMPACT_RE.sub("", str(value or "").casefold())


def _identity_is_bot(name: str = "", email: str = "", username: str = "", agent_id: Any = None) -> bool:
    if agent_id is not None and agent_id != "":
        try:
            if int(agent_id) in configured_bot_agent_ids():
                return True
        except (TypeError, ValueError):
            pass
    if _compact(name) in _BOT_COMPACT_NAMES or _compact(username) in _BOT_COMPACT_NAMES:
        return True
    email_norm = str(email or "").strip().casefold()
    if email_norm and email_norm in configured_bot_emails():
        return True
    local = email_norm.split("@", 1)[0]
    return _compact(local) in _BOT_COMPACT_NAMES


def crm_user_is_bot(user: Any) -> bool:
    """True when this crm user is the bot's own account, by name or email."""
    if user is None:
        return False
    if isinstance(user, dict):
        name = user.get("full_name") or user.get("name") or ""
        email = user.get("email") or ""
        username = user.get("username") or ""
        agent_id = user.get("chatwoot_agent_id")
    else:
        name = getattr(user, "full_name", None) or getattr(user, "name", None) or ""
        email = getattr(user, "email", None) or ""
        username = getattr(user, "username", None) or ""
        agent_id = getattr(user, "chatwoot_agent_id", None)
    return _identity_is_bot(name=name, email=email, username=username, agent_id=agent_id)


def chatwoot_agent_is_bot(agent: Any) -> bool:
    if not isinstance(agent, dict):
        return False
    return _identity_is_bot(
        name=agent.get("name") or agent.get("available_name") or "",
        email=agent.get("email") or "",
        agent_id=agent.get("id"),
    )


def _is_empty_tag_list(value: Any) -> bool:
    """NULL, ``''``, ``[]``, and lists of only blank strings are untagged."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    try:
        items = list(value)
    except TypeError:
        return False
    for item in items:
        if item is None:
            continue
        if isinstance(item, str) and item.strip() == "":
            continue
        return False
    return True


def _user_log_id(user: Any) -> str:
    if isinstance(user, dict):
        value = user.get("id")
    else:
        value = getattr(user, "id", None)
    if value is None or value == "":
        return "unknown"
    return str(value)


def _email(user: Any) -> str:
    if isinstance(user, dict):
        return str(user.get("email") or "").strip()
    return str(getattr(user, "email", "") or "").strip()


def _pool_sort_key(user: Any):
    """Earliest created_at, then lowest id. Missing timestamps sort last."""
    if isinstance(user, dict):
        created = user.get("created_at")
    else:
        created = getattr(user, "created_at", None)
    if created is None:
        return (1, "", _user_log_id(user))
    return (0, str(created), _user_log_id(user))


def _field(user: Any, name: str, default: Any = None) -> Any:
    if isinstance(user, dict):
        return user.get(name, default)
    return getattr(user, name, default)


def is_general_pool_member(user: Any) -> bool:
    """True for an active, approved, untagged admin who is not the bot.

    ``receive_lead_handovers`` is required only when
    ``GENERAL_POOL_REQUIRES_RECEIVE_LEAD_HANDOVERS`` is true. Employees,
    agents, and viewers are not in this pool. Legacy ``specialization_*``
    values are not read.
    """
    if user is None:
        return False
    if _field(user, "is_active") is not True:
        return False
    if _field(user, "is_approved") is not True:
        return False
    role = str(_field(user, "role", "") or "").strip().lower()
    if role != _POOL_ROLE:
        return False
    if GENERAL_POOL_REQUIRES_RECEIVE_LEAD_HANDOVERS and _field(user, "receive_lead_handovers") is not True:
        return False
    if not _is_empty_tag_list(_field(user, "assigned_locations")):
        return False
    if not _is_empty_tag_list(_field(user, "assigned_property_types")):
        return False
    if crm_user_is_bot(user):
        return False
    return True


def _untagged(column):
    """SQL for NULL, empty, or blank-only Postgres text arrays.

    ``array_remove(..., '')`` drops empty strings. Whitespace-only entries
    stay in SQL and are removed by ``is_general_pool_member``.
    """
    stripped = func.array_remove(column, "")
    return or_(
        column.is_(None),
        func.coalesce(func.cardinality(stripped), 0) == 0,
    )


def general_pool_filters():
    filters = [
        User.is_active.is_(True),
        User.is_approved.is_(True),
        func.lower(User.role) == _POOL_ROLE,
        _untagged(User.assigned_locations),
        _untagged(User.assigned_property_types),
    ]
    if GENERAL_POOL_REQUIRES_RECEIVE_LEAD_HANDOVERS:
        filters.append(User.receive_lead_handovers.is_(True))
    return tuple(filters)


def general_pool_query(db):
    return db.query(User).filter(*general_pool_filters())


def _chatwoot_agent_for_user(user: Any):
    email = _email(user)
    if not email:
        return None
    try:
        return get_chatwoot_agent_by_email(email)
    except Exception as exc:
        logger.warning(
            "General pool chatwoot lookup failed user=%s: %s",
            _user_log_id(user),
            exc,
        )
        return None


def _agent_id(agent: Any):
    if not isinstance(agent, dict):
        return None
    agent_id = agent.get("id")
    if agent_id is None or agent_id == "":
        return None
    return agent_id


def select_pool_assignee(users: List[Any]) -> Optional[Any]:
    """One assignee. No round-robin exists.

    Walk qualifying users by earliest ``created_at``, then lowest id. Skip a
    user with no Chatwoot agent (``General pool skip user=<id>
    reason=no_chatwoot_agent``) and skip the bot account. The first user who
    remains is the assignee.
    """
    for user in sorted(users or [], key=_pool_sort_key):
        if crm_user_is_bot(user):
            logger.info("General pool skip user=%s reason=bot_account", _user_log_id(user))
            continue
        agent = _chatwoot_agent_for_user(user)
        if _agent_id(agent) is None:
            logger.info(
                "General pool skip user=%s reason=no_chatwoot_agent",
                _user_log_id(user),
            )
            continue
        if chatwoot_agent_is_bot(agent):
            logger.info("General pool skip user=%s reason=bot_account", _user_log_id(user))
            continue
        return user
    return None


def resolve_general_pool(db: Optional[Any] = None) -> dict:
    """Return ``{"users": [...], "error": None}``. ``error`` is set when the query fails.

    ``users`` is either empty or the one selected admin. A failed lookup is not
    the same as an empty pool. Callers must not tell agents that nobody matched
    when the database query itself failed.
    """
    own_session = db is None
    if own_session:
        try:
            db = SessionLocal()
        except Exception as exc:
            logger.warning("General pool lookup could not open a session: %s", exc)
            logger.info("General pool lookup users=%s error=%s", 0, exc)
            return {"users": [], "error": str(exc)}
    try:
        rows = general_pool_query(db).all()
    except Exception as exc:
        logger.warning("General pool lookup failed: %s", exc)
        logger.info("General pool lookup users=%s error=%s", 0, exc)
        return {"users": [], "error": str(exc)}
    finally:
        if own_session and db is not None:
            try:
                db.close()
            except Exception:
                pass
    members = [row for row in rows if is_general_pool_member(row)]
    chosen = select_pool_assignee(members)
    users = [chosen] if chosen is not None else []
    logger.info("General pool lookup users=%s error=%s", len(users), None)
    return {"users": users, "error": None}


def resolve_general_handover_assignees(db: Optional[Any] = None) -> List[Any]:
    """The one selected untagged admin, or an empty list."""
    return list(resolve_general_pool(db).get("users") or [])
