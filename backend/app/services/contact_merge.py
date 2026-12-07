"""Attach a phone to a phone-less Chatwoot contact without a second customer.

Survivor id is always the canonical E.164 (``to_e164``). Lookup is exact
primary key or ``metadata_json.chatwoot_contact_id``. This path never uses a
digit ``LIKE``.

When both a ``cw:{contact_id}`` row and the E.164 row exist:

* The E.164 row is kept.
* Scalar fields on the E.164 row win when they are non-empty.
* ``lead_temp`` keeps the hotter value (hot > warm > cold). A tie keeps the
  E.164 spelling.
* Activity flags are OR-ed, so a bypass or handover set on either row stays
  set: ``manual_bypass_ai``, ``bypass_ai``, ``handover_completed``,
  ``photo_handover_labels``, ``photo_no_match``, ``customer_told_unit_check``,
  ``nurture_stopped``, ``outbound_blocked``.
* ``phone_missing`` is cleared.
* ``conversation_ids`` and list metadata are unioned, E.164 order first.
* Nested dicts (``collected_data``, ``requirements_profile``,
  ``multi_intent_profile``) take the phone-less values and then overlay the
  E.164 values.
* Child rows whose ``customer_id`` foreign key points at a merged id are
  repointed in the same transaction, then the now-empty duplicate is deleted.
  A different real phone is never deleted.
* Redis ``session:cw:{id}`` is copied onto ``session:<e164>`` after the
  commit. Where both sessions exist, the E.164 session wins on non-empty keys.
  The old key is then removed.

A bare-digit spelling of the same phone (``6012…`` versus ``+6012…``) is the
same person and is rekeyed to the canonical E.164. A row whose id is a
different E.164 is left in place even if its metadata names this contact.
"""

import logging
import zlib
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.attributes import flag_modified

from app.db.models import (
    AcknowledgementForm,
    Customer,
    InteractionLog,
    Lead,
    LeadIntent,
    Order,
    Property,
    RecategorizeSnapshot,
    SessionLocal,
    Transaction,
    ViewingAppointment,
)
from app.services.contact_identity import (
    is_synthetic_customer_id,
    to_e164,
    whatsapp_username,
)
from app.services.session_manager import SessionManager, redis_client

logger = logging.getLogger(__name__)

OR_FLAGS = {
    "manual_bypass_ai",
    "bypass_ai",
    "handover_completed",
    "photo_handover_labels",
    "photo_no_match",
    "customer_told_unit_check",
    "nurture_stopped",
    "outbound_blocked",
}
DICT_KEYS = {"collected_data", "requirements_profile", "multi_intent_profile"}
_TEMP_RANK = {"cold": 0, "warm": 1, "hot": 2}
CHILD_MODELS = (
    Lead,
    Property,
    Transaction,
    Order,
    InteractionLog,
    LeadIntent,
    ViewingAppointment,
    AcknowledgementForm,
    RecategorizeSnapshot,
)
_PLACEHOLDER_NAMES = {"", "unknown", "john doe", "valued customer"}


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _union(primary: Any, extra: Any) -> list:
    found = []
    for item in list(primary or []) + list(extra or []):
        if item not in found:
            found.append(item)
    return found


def _hotter(source_value: Any, survivor_value: Any) -> Any:
    def rank(value: Any) -> int:
        return _TEMP_RANK.get(str(value or "").strip().lower(), -1)

    if _empty(survivor_value):
        return source_value
    if _empty(source_value):
        return survivor_value
    if rank(source_value) > rank(survivor_value):
        return source_value
    return survivor_value


def _usable_name(name: Any) -> str:
    text = str(name or "").strip()
    if text.lower() in _PLACEHOLDER_NAMES:
        return ""
    return text


def merge_metadata(survivor_meta: Optional[dict], source_meta: Optional[dict], contact_id: Any) -> dict:
    """Fold ``source_meta`` into ``survivor_meta`` using the rules in the module docstring."""
    base = dict(source_meta or {})
    over = dict(survivor_meta or {})
    merged = dict(base)
    for key, value in over.items():
        if key in OR_FLAGS:
            merged[key] = bool(merged.get(key)) or bool(value)
            continue
        if key == "lead_temp":
            merged[key] = _hotter(merged.get(key), value)
            continue
        current = merged.get(key)
        if isinstance(value, list) or isinstance(current, list):
            merged[key] = _union(value, current)
            continue
        if key in DICT_KEYS or (isinstance(value, dict) and isinstance(current, dict)):
            combined = dict(current or {})
            combined.update(value or {})
            merged[key] = combined
            continue
        if _empty(value) and not _empty(current):
            continue
        merged[key] = value
    for key in OR_FLAGS:
        if key in base or key in over:
            merged[key] = bool(base.get(key)) or bool(over.get(key))
    if "lead_temp" in base or "lead_temp" in over:
        merged["lead_temp"] = _hotter(base.get("lead_temp"), over.get("lead_temp"))
    merged["phone_missing"] = False
    merged["chatwoot_contact_id"] = contact_id
    return merged


class SqlCustomerStore:
    """Exact-id customer store. ``repoint`` updates foreign keys, then the caller deletes."""

    def __init__(self, db):
        self.db = db

    def get(self, customer_id: Any):
        if customer_id in (None, ""):
            return None
        return self.db.query(Customer).filter(Customer.id == str(customer_id)).first()

    def rows_for_contact(self, contact_id: Any) -> list:
        """Rows whose metadata names this Chatwoot contact. Not a full table load.

        ``metadata_json->>'chatwoot_contact_id'`` can use an expression index.
        No index is created here.
        """
        wanted = str(contact_id).strip()
        if not wanted:
            return []
        # Postgres JSON ->> is sargable by an expression index. No index is created here.
        clause = text(
            "customers.metadata_json->>'chatwoot_contact_id' = :wanted"
        ).bindparams(wanted=wanted)
        return self.db.query(Customer).filter(clause).all()

    def lock_contact(self, contact_id: Any) -> None:
        """Transaction-scoped advisory lock so webhook and worker serialize one contact."""
        wanted = str(contact_id).strip()
        if not wanted:
            return
        key = zlib.crc32(wanted.encode("utf-8")) & 0x7FFFFFFF
        try:
            bind = self.db.get_bind() if hasattr(self.db, "get_bind") else None
            dialect = getattr(getattr(bind, "dialect", None), "name", "") or ""
            if dialect and dialect != "postgresql":
                return
            self.db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": int(key)})
        except Exception as exc:
            logger.warning("Advisory lock skipped contact_id=%s: %s", wanted, exc)

    def lock_ids(self, ids: List[str]) -> None:
        """SELECT … FOR UPDATE in id order so two mergers cannot deadlock."""
        ordered = sorted({str(item) for item in ids if item})
        if not ordered:
            return
        self.db.query(Customer).filter(Customer.id.in_(ordered)).order_by(Customer.id.asc()).with_for_update().all()

    def insert(self, **fields):
        """Insert, or return the existing row if the primary key raced."""
        nested = None
        try:
            nested = self.db.begin_nested()
        except Exception:
            nested = None
        row = Customer(**fields)
        self.db.add(row)
        try:
            self.db.flush()
            return row
        except IntegrityError:
            if nested is not None:
                nested.rollback()
            else:
                raise
            existing = self.get(fields.get("id"))
            if existing is not None:
                return existing
            raise

    def save(self, row) -> None:
        try:
            flag_modified(row, "metadata_json")
        except Exception:
            pass
        try:
            flag_modified(row, "conversation_ids")
        except Exception:
            pass

    def repoint(self, old_id: str, new_id: str) -> None:
        if not old_id or old_id == new_id:
            return
        for model in CHILD_MODELS:
            self.db.query(model).filter(model.customer_id == old_id).update(
                {model.customer_id: new_id},
                synchronize_session=False,
            )

    def delete(self, row) -> None:
        self.db.delete(row)

    def commit(self) -> None:
        self.db.commit()

    def rollback(self) -> None:
        self.db.rollback()


class RedisSessions:
    def get_raw(self, customer_id: Any):
        raw = redis_client.get(SessionManager.get_session_key(customer_id))
        if not raw:
            return None
        try:
            import json
            parsed = json.loads(raw)
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None

    def ttl(self, customer_id: Any):
        try:
            return redis_client.ttl(SessionManager.get_session_key(customer_id))
        except Exception:
            return None

    def set_raw(self, customer_id: Any, payload: dict, ttl: Any = None) -> None:
        body = dict(payload or {})
        key = SessionManager.get_session_key(customer_id)
        if isinstance(ttl, int) and ttl > 0:
            import json
            body["last_active_at"] = body.get("last_active_at")
            redis_client.setex(key, ttl, json.dumps(body))
            return
        SessionManager.save_session(str(customer_id), body)

    def delete(self, customer_id: Any) -> None:
        redis_client.delete(SessionManager.get_session_key(customer_id))

    def lock(self, contact_id: Any):
        return redis_client.lock(f"lock:contact-merge:{contact_id}", timeout=15)


def relocate_session(sessions, old_id: str, new_id: str) -> None:
    """Move ``session:{old}`` onto ``session:{new}``. The destination wins when both exist.

    Remaining TTL is copied. ``save_session`` is used only when the old key has no TTL,
    because that helper always resets the 24h expiry.
    """
    if not old_id or not new_id or old_id == new_id:
        return
    old = sessions.get_raw(old_id)
    if not isinstance(old, dict):
        return
    current = sessions.get_raw(new_id)
    if not isinstance(current, dict):
        merged = old
    else:
        merged = dict(old)
        for key, value in current.items():
            if not _empty(value):
                merged[key] = value
    ttl = None
    if hasattr(sessions, "ttl"):
        try:
            ttl = sessions.ttl(old_id)
        except Exception:
            ttl = None
    if isinstance(ttl, int) and ttl > 0:
        sessions.set_raw(new_id, merged, ttl=ttl)
    else:
        sessions.set_raw(new_id, merged)
    sessions.delete(old_id)


@contextmanager
def _session_move_lock(sessions, contact_id: Any):
    locker = getattr(sessions, "lock", None)
    if locker is None:
        yield
        return
    ctx = locker(contact_id)
    if hasattr(ctx, "__enter__"):
        with ctx:
            yield
        return
    yield


def _row_id(row) -> str:
    return str(getattr(row, "id", "") or "")


def _source_rows(store, contact_id: Any, e164: str) -> List[Any]:
    """Phone-less rows and the bare-digit spelling of this same phone. Not a different E.164.

    Exact primary key ``cw:{contact_id}`` and the bare digits, plus a targeted
    ``metadata_json->>'chatwoot_contact_id'`` lookup. Never loads every customer.
    """
    wanted = str(contact_id).strip()
    cw_id = f"cw:{wanted}"
    found = []
    seen = set()

    def add(row):
        if row is None:
            return
        ident = _row_id(row)
        if not ident or ident == e164 or ident in seen:
            return
        row_phone = to_e164(ident)
        if row_phone and row_phone != e164:
            return
        seen.add(ident)
        found.append(row)

    add(store.get(cw_id))
    if e164.startswith("+"):
        add(store.get(e164[1:]))
    finder = getattr(store, "rows_for_contact", None)
    if finder is not None:
        for row in finder(wanted) or []:
            add(row)
    found.sort(key=_row_id)
    return found


def _prefer_name(current: Any, incoming: Any) -> str:
    return _usable_name(current) or _usable_name(incoming) or str(current or incoming or "").strip()


def _later(left, right):
    if left is None:
        return right
    if right is None:
        return left
    try:
        return left if left >= right else right
    except TypeError:
        return left or right


def adopt_phone_identity(
    contact_id: Any,
    phone: Any,
    *,
    contact_name: Any = None,
    conversation_id: Any = None,
    whatsapp_username: Any = None,
    store=None,
    sessions=None,
) -> Dict[str, Any]:
    """Merge ``cw:{contact_id}`` into ``phone`` when the contact gains an E.164."""
    e164 = to_e164(phone)
    if not e164 or contact_id in (None, ""):
        return {"action": "none", "customer_id": None, "deleted_ids": []}

    own_db = None
    if store is None:
        own_db = SessionLocal()
        store = SqlCustomerStore(own_db)
    if sessions is None:
        sessions = RedisSessions()

    deleted_ids: List[str] = []
    contact_key = str(contact_id).strip()
    try:
        if hasattr(store, "lock_contact"):
            store.lock_contact(contact_key)
        sources = _source_rows(store, contact_key, e164)
        canonical = store.get(e164)
        lock_ids = [e164] + [_row_id(row) for row in sources]
        if hasattr(store, "lock_ids"):
            store.lock_ids(lock_ids)
        sources = _source_rows(store, contact_key, e164)
        canonical = store.get(e164)
        if canonical is None and not sources:
            return {"action": "none", "customer_id": None, "deleted_ids": []}

        meta = dict(getattr(canonical, "metadata_json", None) or {}) if canonical is not None else {}
        convs = list(getattr(canonical, "conversation_ids", None) or []) if canonical is not None else []
        name = getattr(canonical, "contact_name", None) if canonical is not None else None
        email = getattr(canonical, "email", None) if canonical is not None else None
        country = getattr(canonical, "country", None) if canonical is not None else None
        language = getattr(canonical, "language", None) if canonical is not None else None
        last_interaction = getattr(canonical, "last_interaction", None) if canonical is not None else None
        order_ids = dict(getattr(canonical, "order_ids", None) or {}) if canonical is not None else {}
        relationships = list(getattr(canonical, "relationships", None) or []) if canonical is not None else []
        merged_from = list((meta.get("merged_from") or []))

        for source in sources:
            meta = merge_metadata(meta, getattr(source, "metadata_json", None), contact_id)
            convs = _union(convs, getattr(source, "conversation_ids", None))
            name = _prefer_name(name, getattr(source, "contact_name", None))
            if _empty(email):
                email = getattr(source, "email", None)
            source_country = getattr(source, "country", None)
            if _empty(country) or str(country).lower() == "unknown":
                if source_country and str(source_country).lower() != "unknown":
                    country = source_country
            if _empty(language):
                language = getattr(source, "language", None)
            last_interaction = _later(last_interaction, getattr(source, "last_interaction", None))
            source_orders = getattr(source, "order_ids", None) or {}
            if isinstance(source_orders, dict):
                combined = dict(source_orders)
                combined.update(order_ids)
                order_ids = combined
            relationships = _union(relationships, getattr(source, "relationships", None))
            if _row_id(source) not in merged_from:
                merged_from.append(_row_id(source))

        meta = merge_metadata(meta, {}, contact_id)
        meta["merged_from"] = merged_from
        meta["phone_missing"] = False
        meta["chatwoot_contact_id"] = contact_key
        if whatsapp_username:
            meta["whatsapp_username"] = str(whatsapp_username).strip().lstrip("@")
        if conversation_id not in (None, "") and conversation_id not in convs:
            convs.append(conversation_id)
        if (_empty(country) or str(country).lower() == "unknown") and e164.startswith("+60"):
            country = "Malaysia"
        if contact_name and _usable_name(contact_name):
            name = _prefer_name(name, contact_name)
        name = name or contact_name or "Unknown"

        if canonical is None:
            try:
                canonical = store.insert(
                    id=e164,
                    contact_name=name,
                    email=email,
                    country=country,
                    language=language,
                    conversation_ids=convs,
                    order_ids=order_ids,
                    relationships=relationships,
                    last_interaction=last_interaction,
                    metadata_json=meta,
                )
            except IntegrityError:
                canonical = store.get(e164)
                if canonical is None:
                    raise
        canonical.contact_name = name
        canonical.email = email
        canonical.country = country
        canonical.language = language
        canonical.conversation_ids = convs
        canonical.order_ids = order_ids
        canonical.relationships = relationships
        if last_interaction is not None:
            canonical.last_interaction = last_interaction
        canonical.metadata_json = meta
        store.save(canonical)

        for source in sources:
            store.repoint(_row_id(source), e164)
            deleted_ids.append(_row_id(source))
            store.delete(source)

        store.commit()
        move_ids = list(deleted_ids)
        for extra in (f"cw:{contact_key}", e164[1:] if e164.startswith("+") else ""):
            if extra and extra not in move_ids and extra != e164:
                move_ids.append(extra)
        try:
            with _session_move_lock(sessions, contact_key):
                for old_id in move_ids:
                    try:
                        relocate_session(sessions, old_id, e164)
                    except Exception as exc:
                        logger.error(
                            "Phone merge session move failed contact_id=%s cw_id=%s e164=%s old_id=%s: %s",
                            contact_key,
                            f"cw:{contact_key}",
                            e164,
                            old_id,
                            exc,
                        )
        except Exception as exc:
            logger.error(
                "Phone merge session lock failed contact_id=%s cw_id=%s e164=%s: %s",
                contact_key,
                f"cw:{contact_key}",
                e164,
                exc,
            )
        action = "merged" if deleted_ids else "attached"
        return {"action": action, "customer_id": e164, "deleted_ids": deleted_ids, "merged_from": merged_from}
    except Exception as exc:
        logger.error(
            "Phone merge failed contact_id=%s cw_id=%s e164=%s: %s",
            contact_key,
            f"cw:{contact_key}",
            e164,
            exc,
        )
        try:
            store.rollback()
        except Exception:
            pass
        raise
    finally:
        if own_db is not None:
            own_db.close()


def apply_contact_bypass(payload: Dict[str, Any], store=None) -> Dict[str, Any]:
    """Set ``manual_bypass_ai`` on the E.164 row or, when there is no phone, on ``cw:{id}``."""
    custom = payload.get("custom_attributes") or {}
    if "bypass_ai" not in custom:
        return {"action": "ignored"}
    flag = bool(custom.get("bypass_ai"))
    contact_id = payload.get("id")
    e164 = to_e164(payload.get("phone_number"))
    own_db = None
    if store is None:
        own_db = SessionLocal()
        store = SqlCustomerStore(own_db)
    try:
        row = None
        if e164:
            row = store.get(e164) or store.get(e164[1:])
        if row is None and contact_id not in (None, ""):
            row = store.get(f"cw:{contact_id}")
        if row is None:
            if e164:
                row = store.insert(
                    id=e164,
                    contact_name=payload.get("name") or "Unknown",
                    conversation_ids=[],
                    metadata_json={
                        "phone_missing": False,
                        "chatwoot_contact_id": contact_id,
                    },
                )
            elif contact_id not in (None, ""):
                row = store.insert(
                    id=f"cw:{contact_id}",
                    contact_name=payload.get("name") or "Unknown",
                    conversation_ids=[],
                    metadata_json={
                        "phone_missing": True,
                        "chatwoot_contact_id": contact_id,
                    },
                )
            else:
                return {"action": "no_contact"}
        meta = dict(getattr(row, "metadata_json", None) or {})
        meta["manual_bypass_ai"] = flag
        meta["bypass_ai"] = flag
        if contact_id not in (None, ""):
            meta.setdefault("chatwoot_contact_id", contact_id)
        username = whatsapp_username(payload)
        if username:
            meta["whatsapp_username"] = username
        if is_synthetic_customer_id(getattr(row, "id", "")):
            meta.setdefault("phone_missing", True)
        row.metadata_json = meta
        if payload.get("name") and _usable_name(payload.get("name")) and not _usable_name(getattr(row, "contact_name", None)):
            row.contact_name = payload.get("name")
        store.save(row)
        store.commit()
        return {"action": "updated", "customer_id": row.id, "manual_bypass_ai": flag}
    except Exception:
        try:
            store.rollback()
        except Exception:
            pass
        raise
    finally:
        if own_db is not None:
            own_db.close()


def handle_contact_updated(payload: Optional[Dict[str, Any]], store=None, sessions=None) -> Dict[str, Any]:
    """``contact_updated``: adopt a new phone by contact id, then honour bypass_ai."""
    payload = payload if isinstance(payload, dict) else {}
    result: Dict[str, Any] = {"adopt": None, "bypass": None}
    contact_id = payload.get("id")
    e164 = to_e164(payload.get("phone_number"))
    if e164 and contact_id not in (None, ""):
        try:
            result["adopt"] = adopt_phone_identity(
                contact_id=contact_id,
                phone=e164,
                contact_name=payload.get("name"),
                whatsapp_username=whatsapp_username(payload),
                store=store,
                sessions=sessions,
            )
        except Exception as exc:
            # adopt_phone_identity already logged the ERROR with both ids.
            # Fail open so a bypass flag in the same event is still applied.
            result["adopt_error"] = str(exc)
    if "bypass_ai" in (payload.get("custom_attributes") or {}):
        result["bypass"] = apply_contact_bypass(payload, store=store)
    return result


def session_ids_for_reset(conversation: Optional[dict], phone: Any = None) -> List[str]:
    """Session ids a ``/reset`` must clear, including ``cw:{meta.sender.id}``."""
    found = []

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in found:
            found.append(text)

    sender = {}
    if isinstance(conversation, dict):
        meta = conversation.get("meta") or {}
        if isinstance(meta, dict) and isinstance(meta.get("sender"), dict):
            sender = meta.get("sender") or {}
    contact_id = sender.get("id")
    if contact_id not in (None, ""):
        add(f"cw:{contact_id}")
    e164 = to_e164(phone) or to_e164(sender.get("phone_number"))
    if e164:
        add(e164)
        add(e164[1:])
    elif phone:
        add(phone)
    return found
