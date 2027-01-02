"""Staging-only harness that drives the real webhook and queue processor.

Outbound Chatwoot and WhatsApp calls are captured in memory. Nothing is
delivered to a customer, which also avoids Meta error 131026 on synthetic
numbers. Each run uses a fresh conversation id at or above 8000000 and a
synthetic phone that is not a real customer number.
"""

import asyncio
import base64
import json
import os
import re
import time
import uuid
from typing import Any, Dict, List, Optional

from app.services.outbound_capture import capture_events, sim_images

MIN_CONVERSATION_ID = 8_000_000
# 1x1 PNG. Synthetic. Not a customer photo.
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class SimulatorRefused(RuntimeError):
    """The process is not allowed to run the staging simulator."""


class SimulatorInputError(ValueError):
    """The request named a conversation that is not a simulator conversation."""


EMPTY_HANDOVER = {
    "fired": False,
    "assignee": None,
    "routing_reason": None,
    "private_note": None,
}
_HANDOVER_REASONS = {
    "below_threshold",
    "intent_incompatible",
    "assignment_failed",
    "irene_agent",
    "photo_no_match",
}


def handover_report(result: Optional[Dict[str, Any]], private_note: Optional[str] = None) -> Dict[str, Any]:
    """Copy the handover service result. Does not score or choose a recipient."""
    if not result:
        return dict(EMPTY_HANDOVER)
    reason = result.get("routing_reason")
    if reason not in _HANDOVER_REASONS:
        reason = None
    assignee = None
    agents = result.get("assigned_agents") or []
    if agents:
        first = agents[0] or {}
        assignee = first.get("name") or first.get("phone_number")
    elif result.get("primary_agent_name"):
        assignee = result.get("primary_agent_name")
    note = private_note if private_note else None
    return {
        "fired": True,
        "assignee": assignee or None,
        "routing_reason": reason,
        "private_note": note,
    }


class SimClock:
    """Injectable clock. advance() moves it without sleeping."""

    def __init__(self, start: Optional[float] = None):
        self.now = time.time() if start is None else float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, minutes: float) -> None:
        self.now += float(minutes) * 60


def _configured_environments() -> List[str]:
    names = []
    for key in ("ENVIRONMENT", "APP_ENV", "ENV"):
        value = os.getenv(key, "").strip().lower()
        if value:
            names.append(value)
    return names


def simulator_enabled() -> bool:
    """On only in staging or dev. Any production marker refuses the simulator."""
    names = _configured_environments()
    if any(name == "production" for name in names):
        return False
    if not any(name in {"staging", "dev", "development"} for name in names):
        return False
    raw = os.getenv("SIMULATOR_ENABLED")
    if raw is None or str(raw).strip() == "":
        return "staging" in names
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def require_simulator() -> None:
    if not simulator_enabled():
        raise SimulatorRefused(
            "Simulator refused. Set ENVIRONMENT=staging and leave SIMULATOR_ENABLED on "
            "(it defaults on for staging only)."
        )


class MemoryRedis:
    """Enough of Redis for the webhook debounce queue. Tests inject this."""

    def __init__(self):
        self.values = {}
        self.lists = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    def setnx(self, key, value):
        return self.set(key, value, nx=True)

    def expire(self, key, seconds):
        return True

    def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)
            self.lists.pop(key, None)
        return 1

    def rpush(self, key, value):
        self.lists.setdefault(key, []).append(value)
        return len(self.lists[key])

    def lrange(self, key, start, end):
        items = self.lists.get(key, [])
        if end == -1:
            end = len(items) - 1
        if start >= len(items) or end < start:
            return []
        return items[start:end + 1]

    def ltrim(self, key, start, end):
        items = self.lists.get(key, [])
        if end == -1:
            end = len(items) - 1
        if start >= len(items) or start > end:
            self.lists[key] = []
            return True
        self.lists[key] = items[start:end + 1]
        return True

    def llen(self, key):
        return len(self.lists.get(key, []))

    def scan_iter(self, match=None, count=100):
        import fnmatch

        keys = list(self.values) + list(self.lists)
        for key in keys:
            if match is None or fnmatch.fnmatch(str(key), match):
                yield key


def simulated_phone(seed: int) -> str:
    """Reserved test numbers: +60000000 plus exactly three digits."""
    return f"+60000000{seed % 1000:03d}"


def simulated_contact_name(label: str, seed: int) -> str:
    """Dashboard-obvious name. Always starts with SIMULATED."""
    cleaned = " ".join(str(label or "lead").replace("SIMULATED", "").split()).strip() or "lead"
    return f"SIMULATED {cleaned} {seed % 1000:03d}"


def _registry_key(conversation_id: int) -> str:
    return f"sim_contact:{conversation_id}"


def _transcript_key(conversation_id: int) -> str:
    return f"sim_transcript:{conversation_id}"


def _load_json(store, key: str):
    raw = store.get(key) if store is not None else None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="ignore")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def _save_registry(store, identity: Dict[str, Any]) -> None:
    if store is None:
        return
    store.set(
        _registry_key(identity["conversation_id"]),
        json.dumps({"conversation_id": identity["conversation_id"], "phone": identity["phone"], "name": identity["name"]}),
    )


_SYNTHETIC_PHONE = re.compile(r"^\+60000000\d{3}$")
_RECENT_IDENTITIES_KEY = "sim_recent_identities"
_RECENT_IDENTITY_LIMIT = 80


def _is_synthetic_identity(phone: str, conversation_id: Any) -> bool:
    try:
        conv = int(conversation_id)
    except (TypeError, ValueError):
        return False
    return bool(_SYNTHETIC_PHONE.match(str(phone or ""))) and conv >= MIN_CONVERSATION_ID


def simulator_purge_keys(phone: str, conversation_id: Any) -> List[str]:
    """Exact Redis keys written for one synthetic phone and conversation."""
    conv = str(int(conversation_id))
    bare = str(phone or "").lstrip("+")
    keys = [
        f"convo_queue_{conv}",
        f"convo_active_{conv}",
        f"convo_processing_{conv}",
        f"convo_reset_at_{conv}",
        f"human_active:{conv}",
        f"human_pause_noted:{conv}",
        f"outbound_blocked:{conv}",
        f"undeliverable_alerted:{conv}:131026",
        f"sim_now:{conv}",
        _transcript_key(int(conv)),
        f"session:{phone}",
        f"session:{bare}",
        f"lock:session:{phone}",
        f"lock:session:{bare}",
        f"lock:contact-merge:{phone}",
        f"lock:contact-merge:{bare}",
    ]
    return list(dict.fromkeys(keys))


def _delete_exact(client, keys: List[str]) -> None:
    if client is None:
        return
    for key in keys:
        try:
            client.delete(key)
        except Exception:
            pass


def _delete_prefixed(client, prefix: str) -> None:
    """Delete keys that start with prefix. The SCAN pattern is anchored at the key start."""
    if client is None or not prefix or not hasattr(client, "scan_iter"):
        return
    try:
        found = list(client.scan_iter(match=f"{prefix}*", count=200))
    except Exception:
        return
    for key in found:
        text = key.decode("utf-8", errors="ignore") if isinstance(key, bytes) else str(key)
        if not text.startswith(prefix):
            continue
        try:
            client.delete(key)
        except Exception:
            pass


def purge_synthetic_identity(phone: str, conversation_id: Any, store=None) -> None:
    """Delete every simulator key and row for one synthetic phone and conversation.

    Refuses any phone that is not +60000000 plus three digits, and any
    conversation id below 8000000.
    """
    phone = str(phone or "")
    if not simulator_enabled():
        logger = __import__("logging").getLogger(__name__)
        logger.error("Refusing simulator purge outside staging/dev or with SIMULATOR_ENABLED off")
        raise SimulatorRefused(
            "Simulator purge refused. ENVIRONMENT must be staging or dev, and SIMULATOR_ENABLED must be on."
        )
    if not _is_synthetic_identity(phone, conversation_id):
        raise SimulatorInputError(
            "Refusing to purge a non-synthetic phone or a conversation id below 8000000."
        )
    conv = str(int(conversation_id))
    exact = simulator_purge_keys(phone, conv)
    clients = [store]
    try:
        from app.services.session_manager import redis_client as session_redis

        clients.append(session_redis)
    except Exception:
        pass
    try:
        from app.api.webhooks import redis_client as webhook_redis

        clients.append(webhook_redis)
    except Exception:
        pass
    try:
        from app.services.outbound_block import _client

        clients.append(_client())
    except Exception:
        pass
    for client in clients:
        _delete_exact(client, exact)
        _delete_prefixed(client, f"convo_reply_once_{conv}_")
        _delete_prefixed(client, f"convo_error_fallback_{conv}_")
    try:
        from app.services.session_manager import SessionManager

        SessionManager.reset_session(phone)
    except Exception:
        pass
    try:
        from sqlalchemy.orm.attributes import flag_modified

        from app.db.models import (
            AcknowledgementForm,
            Customer,
            InteractionLog,
            Lead,
            LeadIntent,
            SessionLocal,
            ViewingAppointment,
        )

        db = SessionLocal()
        try:
            row = db.query(Customer).filter(Customer.id == phone).first()
            if row is not None:
                row.metadata_json = {}
                row.language = None
                try:
                    flag_modified(row, "metadata_json")
                except Exception:
                    pass
            for model in (Lead, LeadIntent, InteractionLog, ViewingAppointment, AcknowledgementForm):
                db.query(model).filter(model.customer_id == phone).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
    except Exception:
        pass


def _remember_identity(store, phone: str, conversation_id: int) -> None:
    if store is None:
        return
    try:
        raw = store.get(_RECENT_IDENTITIES_KEY)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        recent = json.loads(raw) if raw else []
        if not isinstance(recent, list):
            recent = []
    except Exception:
        recent = []
    recent.append({"phone": phone, "conversation_id": int(conversation_id)})
    recent = recent[-_RECENT_IDENTITY_LIMIT:]
    try:
        store.set(_RECENT_IDENTITIES_KEY, json.dumps(recent))
    except Exception:
        pass


def _recent_tokens(store) -> set:
    if store is None:
        return set()
    try:
        raw = store.get(_RECENT_IDENTITIES_KEY)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        recent = json.loads(raw) if raw else []
    except Exception:
        return set()
    tokens = set()
    for item in recent if isinstance(recent, list) else []:
        if isinstance(item, dict):
            tokens.add(str(item.get("phone") or ""))
            tokens.add(str(item.get("conversation_id") or ""))
    return tokens


def _reset_fresh_run(identity: Dict[str, Any], store) -> None:
    """Start a new simulator conversation with no leftover state for that synthetic identity."""
    purge_synthetic_identity(identity.get("phone"), identity.get("conversation_id"), store)


def _identity_for(scenario: Dict[str, Any], store) -> Dict[str, Any]:
    requested = scenario.get("conv_id", scenario.get("conversation_id"))
    if requested is None:
        recent = _recent_tokens(store)
        conversation_id = MIN_CONVERSATION_ID + (uuid.uuid4().int % 100000)
        seed = uuid.uuid4().int % 1000
        for _ in range(40):
            candidate_conv = MIN_CONVERSATION_ID + (uuid.uuid4().int % 100000)
            candidate_seed = uuid.uuid4().int % 1000
            candidate_phone = simulated_phone(candidate_seed)
            if candidate_phone not in recent and str(candidate_conv) not in recent:
                conversation_id = candidate_conv
                seed = candidate_seed
                break
        label = scenario.get("name") or scenario.get("contact_name") or "lead"
        identity = {
            "conversation_id": conversation_id,
            "phone": simulated_phone(seed),
            "name": simulated_contact_name(label, seed),
        }
        _save_registry(store, identity)
        _remember_identity(store, identity["phone"], conversation_id)
        identity["fresh"] = True
        return identity
    conversation_id = int(requested)
    if conversation_id < MIN_CONVERSATION_ID:
        raise SimulatorInputError(
            f"Refusing conversation id {conversation_id}. Simulator ids start at {MIN_CONVERSATION_ID}."
        )
    saved = _load_json(store, _registry_key(conversation_id))
    phone = str((saved or {}).get("phone") or "")
    name = str((saved or {}).get("name") or "")
    if (
        not isinstance(saved, dict)
        or not name.startswith("SIMULATED ")
        or not phone.startswith("+60000000")
        or len(phone) != len("+60000000") + 3
        or not phone[len("+60000000"):].isdigit()
    ):
        raise SimulatorInputError(
            f"Conversation {conversation_id} is not a simulator conversation with a SIMULATED contact."
        )
    return {"conversation_id": conversation_id, "phone": phone, "name": name}


def _payload(identity: Dict[str, Any], turn: Dict[str, Any], message_id: int, images: Dict[str, bytes]) -> Dict[str, Any]:
    role = str(turn.get("role") or "customer").strip().lower()
    text = str(turn.get("text") or "")
    base = {
        "event": "message_created",
        "id": message_id,
        "private": False,
        "content": text,
        "conversation": {"id": identity["conversation_id"], "inbox_id": 4, "status": "open"},
        "inbox": {"id": 4},
    }
    if role in {"agent", "human", "staff"}:
        base["message_type"] = "outgoing"
        base["sender"] = {
            "id": 42,
            "name": turn.get("name") or "Staff",
            "type": "user",
            "email": "staff@example.com",
        }
        return base
    base["message_type"] = "incoming"
    base["sender"] = {
        "id": 900000,
        "name": identity["name"],
        "type": "contact",
        "phone_number": identity["phone"],
    }
    count = int(turn.get("images") or 0)
    if count > 0:
        attachments = []
        for index in range(count):
            url = f"sim-image://{identity['conversation_id']}-{message_id}-{index}"
            images[url] = TINY_PNG
            attachments.append({"file_type": "image", "data_url": url})
        base["attachments"] = attachments
    return base


def _markdown(report: Dict[str, Any]) -> str:
    lines = [
        f"# {report.get('name') or 'scenario'}",
        "",
        f"Conversation {report.get('conversation_id')} · {report.get('contact_name')} · {report.get('phone')}",
        "",
    ]
    for turn in report.get("turns") or []:
        lines.append(f"## {turn.get('index')}. {turn.get('role')} ({turn.get('elapsed_ms')} ms)")
        if turn.get("text"):
            lines.append(turn["text"])
        lines.append("")
        lines.append(f"Outcome: {turn.get('outcome')}")
        if turn.get("processor_status"):
            lines.append(f"Processor: {turn.get('processor_status')}")
        if turn.get("processor_reason"):
            lines.append(f"Processor reason: {turn.get('processor_reason')}")
        if turn.get("webhook_status"):
            lines.append(f"Webhook: {turn.get('webhook_status')}")
        if turn.get("webhook_reason"):
            lines.append(f"Webhook reason: {turn.get('webhook_reason')}")
        if turn.get("skip_reason"):
            lines.append(f"Skip reason: {turn.get('skip_reason')}")
        if turn.get("reply"):
            lines.append("")
            lines.append(turn["reply"])
        if turn.get("labels"):
            lines.append("")
            lines.append("Labels: " + ", ".join(turn["labels"]))
        if turn.get("events"):
            lines.append("")
            rendered = []
            for event in turn["events"]:
                if isinstance(event, dict):
                    rendered.append(f"{event.get('event')} {event.get('recipient') or ''}".strip())
                else:
                    rendered.append(str(event))
            lines.append("Events: " + ", ".join(rendered))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def run_scenario(
    scenario: Dict[str, Any],
    *,
    redis_client=None,
    stub_vision: bool = False,
) -> Dict[str, Any]:
    """
    Play customer and staff turns through the Chatwoot webhook and the queue processor.

    Staff turns set the human-pause key and do not generate a bot reply.
    Customer turns are processed inline. Celery is not scheduled, so a worker
    does not send a second copy.
    """
    require_simulator()
    from unittest.mock import patch

    from app.api import webhooks as webhooks_module
    from app.services.conversation_processor import ConversationQueueProcessor

    store = redis_client if redis_client is not None else webhooks_module.redis_client
    identity = _identity_for(scenario or {}, store)
    if identity.get("fresh"):
        _reset_fresh_run(identity, store)
    events: List[Dict[str, Any]] = []
    images: Dict[str, bytes] = {}
    capture_token = capture_events.set(events)
    image_token = sim_images.set(images)
    original_redis = webhooks_module.redis_client
    webhooks_module.redis_client = store
    scheduled = []

    def _no_celery(*args, **kwargs):
        scheduled.append({"args": args, "kwargs": kwargs})
        return None

    celery_patch = patch.object(
        webhooks_module.process_conversation_queue,
        "apply_async",
        side_effect=_no_celery,
    )
    celery_patch.start()
    from app.services.human_takeover import set_pause_clock

    saved_now = store.get(f"sim_now:{identity['conversation_id']}") if store is not None else None
    if isinstance(saved_now, bytes):
        saved_now = saved_now.decode("utf-8", errors="ignore")
    clock = SimClock(float(saved_now) if saved_now else time.time())
    set_pause_clock(clock)
    history_patch = patch(
        "app.services.conversation_processor.get_conversation_messages",
        side_effect=lambda conversation_id: list(_load_json(store, _transcript_key(conversation_id)) or []),
    )
    history_patch.start()
    from app.services.lead_handover import LeadHandoverService

    captured_handover = {"result": None, "note": None}
    original_dispatch = LeadHandoverService.dispatch

    def _recording_dispatch(self, *args, **kwargs):
        start = len(events)
        result = original_dispatch(self, *args, **kwargs)
        notes = [
            item.get("content")
            for item in events[start:]
            if item.get("kind") == "private_note" and item.get("content")
        ]
        captured_handover["result"] = result
        captured_handover["note"] = notes[-1] if notes else None
        return result

    dispatch_patch = patch.object(LeadHandoverService, "dispatch", _recording_dispatch)
    dispatch_patch.start()
    from app.services import conversation_processor as processor_module

    original_photo_handover = processor_module.handover_without_specialist

    def _recording_photo_handover(*args, **kwargs):
        start = len(events)
        result = original_photo_handover(*args, **kwargs)
        notes = [
            item.get("content")
            for item in events[start:]
            if item.get("kind") == "private_note" and item.get("content")
        ]
        captured = dict(result or {})
        captured["routing_reason"] = captured.get("routing_reason") or "photo_no_match"
        captured_handover["result"] = captured
        captured_handover["note"] = notes[-1] if notes else captured.get("note")
        return result

    photo_patch = patch.object(processor_module, "handover_without_specialist", _recording_photo_handover)
    photo_patch.start()
    report_turns = []
    try:
        for turn in (scenario or {}).get("turns") or []:
            started = time.perf_counter()
            before = len(events)
            role = str(turn.get("role") or "customer").strip().lower()
            reply = ""
            labels: List[str] = []
            extra_events: List[Any] = []
            vision_reads = 0
            webhook_result = None
            processed = None
            if role in {"advance", "advance_minutes"}:
                minutes = turn.get("minutes")
                if minutes is None:
                    raw_minutes = str(turn.get("text") or "0").strip()
                    minutes = float(raw_minutes) if raw_minutes else 0
                clock.advance(minutes)
                outcome = "clock_advanced"
            elif role in {"message_updated", "meta_error_131026", "undeliverable"}:
                last_id = identity.get("last_outbound_id") or _next_message_id()
                payload = {
                    "event": "message_updated",
                    "id": last_id,
                    "status": "failed",
                    "message_type": "outgoing",
                    "private": False,
                    "content_attributes": {"external_error": "131026: Message undeliverable"},
                    "conversation": {
                        "id": identity["conversation_id"],
                        "inbox_id": 4,
                        "status": "open",
                        "meta": {"sender": {"phone_number": identity["phone"], "name": identity["name"]}},
                    },
                    "inbox": {"id": 4},
                    "sender": {
                        "id": 900000,
                        "name": identity["name"],
                        "type": "contact",
                        "phone_number": identity["phone"],
                    },
                }
                webhook_result = asyncio.run(webhooks_module.chatwoot_webhook(_request(payload)))
                outcome = webhook_result.get("status") if isinstance(webhook_result, dict) else "message_updated"
                blocked = isinstance(webhook_result, dict) and webhook_result.get("outbound_blocked")
                processed = {
                    "status": outcome or "undeliverable",
                    "reason": "outbound_blocked_131026" if blocked or outcome in {"undeliverable", "duplicate"} else (webhook_result.get("reason") if isinstance(webhook_result, dict) else ""),
                }
                extra_events.append("message_updated")
                new_events = events[before:]
                replies = [item.get("content") or "" for item in new_events if item.get("kind") == "customer_message"]
                reply = replies[-1] if replies else ""
                for item in new_events:
                    if item.get("kind") == "admin_alert":
                        extra_events.append({
                            "event": "admin_alert",
                            "recipient": item.get("recipient") or "",
                        })
                    elif item.get("kind") == "private_note":
                        extra_events.append("private_note")
                    elif item.get("kind") == "chatwoot_http":
                        extra_events.append({
                            "event": "chatwoot_http",
                            "method": item.get("method") or "",
                            "url": item.get("url") or "",
                        })
                extra_events.append({
                    "event": "alert_routing",
                    "intended": _masked_intended_alert_recipients(),
                    "actual": [
                        item.get("recipient")
                        for item in extra_events
                        if isinstance(item, dict) and item.get("event") == "admin_alert"
                    ],
                })
            elif role in {"resolve", "reopen"}:
                status = "resolved" if role == "resolve" else "open"
                payload = {
                    "event": "conversation_status_changed",
                    "status": status,
                    "id": identity["conversation_id"],
                    "conversation": {
                        "id": identity["conversation_id"],
                        "status": status,
                        "meta": {"sender": {"phone_number": identity["phone"], "name": identity["name"]}},
                    },
                }
                webhook_result = asyncio.run(webhooks_module.chatwoot_webhook(_request(payload)))
                outcome = webhook_result.get("status") if isinstance(webhook_result, dict) else role
                extra_events.append(role)
            else:
                payload = _payload(identity, turn, _next_message_id(), images)
                webhook_result = asyncio.run(webhooks_module.chatwoot_webhook(_request(payload)))
                outcome = webhook_result.get("status") if isinstance(webhook_result, dict) else "unknown"
                if role in {"agent", "human", "staff"}:
                    outcome = "human_outgoing"
                    extra_events.append("pause_set" if webhook_result.get("status") == "human_pause_set" else outcome)
                    _append_transcript(store, identity["conversation_id"], {
                        "content": str(turn.get("text") or ""),
                        "message_type": "outgoing",
                        "private": False,
                        "created_at": clock(),
                        "sender": {"type": "user", "name": turn.get("name") or "Staff"},
                    })
                else:
                    active_key = f"convo_active_{identity['conversation_id']}"
                    # Debounce uses the wall clock. The pause expiry uses the sim clock.
                    store.set(active_key, str(time.time() - 30))
                    vision_text = str(turn.get("vision_text") or "")
                    vision_patch = None
                    if stub_vision or (vision_text and int(turn.get("images") or 0) > 0):
                        def _vision(_images, _text=vision_text):
                            nonlocal vision_reads
                            vision_reads += 1
                            return _text

                        vision_patch = patch(
                            "app.services.conversation_processor.describe_customer_photos",
                            side_effect=_vision,
                        )
                        vision_patch.start()
                    try:
                        processor = ConversationQueueProcessor(
                            redis_client=store,
                            session_factory=_session_factory(),
                            timeout_seconds=10,
                        )
                        try:
                            processed = processor.process(identity["conversation_id"], time.time())
                        except Exception as exc:
                            logger = __import__("logging").getLogger(__name__)
                            logger.warning("Simulator turn failed conv=%s: %s", identity["conversation_id"], exc)
                            processed = {"status": "error", "reason": type(exc).__name__}
                    finally:
                        if vision_patch is not None:
                            vision_patch.stop()
                    outcome = (processed or {}).get("status") or outcome
                    reason = (processed or {}).get("reason") or ""
                    if reason == "human_takeover_pause":
                        outcome = "skipped_paused"
                    new_events = events[before:]
                    replies = [item.get("content") or "" for item in new_events if item.get("kind") == "customer_message"]
                    reply = replies[-1] if replies else ""
                    for item in new_events:
                        if item.get("kind") == "labels":
                            labels.extend(item.get("labels") or [])
                        elif item.get("kind") == "private_note":
                            extra_events.append("private_note")
                        elif item.get("kind") == "admin_alert":
                            extra_events.append({
                                "event": "admin_alert",
                                "recipient": item.get("recipient") or "",
                            })
                        elif item.get("kind") == "listing_image":
                            extra_events.append("listing_image")
                        elif item.get("kind") == "chatwoot_http":
                            extra_events.append({
                                "event": "chatwoot_http",
                                "method": item.get("method") or "",
                                "url": item.get("url") or "",
                            })
                        elif item.get("kind") in {
                            "question_suppressed",
                            "empty_reply_fallback",
                            "sanitizer_removed",
                            "send_invariant_empty",
                            "send_invariant_signed_line",
                            "send_invariant_opening",
                            "send_invariant_midsentence",
                            "send_invariant_question",
                            "send_invariant_language",
                        }:
                            extra_events.append(item.get("kind"))
                    _append_transcript(store, identity["conversation_id"], {
                        "content": str(turn.get("text") or ""),
                        "message_type": "incoming",
                        "private": False,
                        "created_at": clock(),
                        "sender": {"type": "contact", "name": identity["name"]},
                    })
                    if reply:
                        _append_transcript(store, identity["conversation_id"], {
                            "content": reply,
                            "message_type": "outgoing",
                            "private": False,
                            "created_at": clock(),
                            "sender": {"type": "agent_bot"},
                            "content_attributes": {"source": "ihc_backend"},
                        })
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            handover = (
                handover_report(captured_handover["result"], captured_handover["note"])
                if captured_handover["result"]
                else dict(EMPTY_HANDOVER)
            )
            captured_handover["result"] = None
            captured_handover["note"] = None
            webhook_status = None
            webhook_reason = ""
            if isinstance(webhook_result, dict):
                webhook_status = webhook_result.get("status")
                webhook_reason = str(webhook_result.get("reason") or "")
            processor_status = None
            processor_reason = ""
            if isinstance(processed, dict):
                processor_status = processed.get("status")
                processor_reason = str(processed.get("reason") or "")
            skip_reason = None
            if outcome in {"skipped", "skipped_paused", "error"} and processor_reason:
                skip_reason = processor_reason
            elif webhook_status in {"skipped", "ignored"}:
                skip_reason = webhook_reason or str(webhook_status)
            customer_turn = role in {"", "customer"}
            if customer_turn and not str(reply or "").strip():
                silent_reason = processor_reason or skip_reason or webhook_reason or "no customer_message"
                extra_events.append({"event": "sim_turn_silent", "reason": silent_reason})
                if not skip_reason:
                    skip_reason = silent_reason
            report_turns.append({
                "index": len(report_turns) + 1,
                "role": role,
                "text": str(turn.get("text") or ""),
                "outcome": outcome,
                "processor_status": processor_status,
                "processor_reason": processor_reason or None,
                "skip_reason": skip_reason,
                "webhook_status": webhook_status,
                "webhook_reason": webhook_reason or None,
                "reply": reply,
                "labels": labels,
                "events": extra_events,
                "vision_reads": vision_reads,
                "handover": handover,
                "lead_fields": _lead_fields(identity["phone"]),
                "elapsed_ms": elapsed_ms,
            })
    finally:
        if store is not None:
            store.set(f"sim_now:{identity['conversation_id']}", str(clock()))
        photo_patch.stop()
        dispatch_patch.stop()
        history_patch.stop()
        set_pause_clock(time.time)
        celery_patch.stop()
        webhooks_module.redis_client = original_redis
        capture_events.reset(capture_token)
        sim_images.reset(image_token)

    report = {
        "name": (scenario or {}).get("name") or "scenario",
        "conversation_id": identity["conversation_id"],
        "phone": identity["phone"],
        "contact_name": identity["name"],
        "celery_jobs_suppressed": len(scheduled),
        "turns": report_turns,
    }
    report["markdown"] = _markdown(report)
    return report


def _masked_intended_alert_recipients() -> List[str]:
    """Irene, the admin fallback, and active admins, masked. Override is not applied."""
    from app.services.alert_safety import mask_recipient, seed_alert_recipients

    intended = [mask_recipient(item["phone"]) for item in seed_alert_recipients()]
    try:
        from app.db.models import SessionLocal, User

        db = SessionLocal()
        try:
            for user in db.query(User).filter(User.is_active == True, User.role == "admin").all():
                phone = str(getattr(user, "phone_number", None) or "").strip()
                if phone:
                    masked = mask_recipient(phone)
                    if masked not in intended:
                        intended.append(masked)
        finally:
            db.close()
    except Exception:
        pass
    return intended


def _lead_fields(phone: str) -> Dict[str, Any]:
    """Snapshot of the simulator session after this turn. Does not read customer rows."""
    try:
        from app.services.session_manager import SessionManager

        session = SessionManager.get_session(phone) or {}
    except Exception:
        session = {}
    collected = session.get("collected_data") if isinstance(session, dict) else {}
    if not isinstance(collected, dict):
        collected = {}
    answers = collected.get("tenant_answers") if isinstance(collected.get("tenant_answers"), dict) else {}
    return {
        "category": (
            session.get("persona_locked")
            or collected.get("customer_category")
            or session.get("current_agent")
        ),
        "location": collected.get("location") or collected.get("buyer_location"),
        "property_type": collected.get("property_type") or collected.get("buyer_property_type"),
        "budget": (
            collected.get("rent_budget")
            if str(collected.get("customer_category") or "").lower() in {"renter", "tenant"}
            else None
        ) or collected.get("buyer_budget") or collected.get("budget") or collected.get("rent_budget"),
        "asking_price": collected.get("asking_price"),
        "expected_rent": collected.get("expected_rent"),
        "entity": answers.get("tenancy_entity") or answers.get("renting_for"),
        "background": {
            key: answers.get(key)
            for key in ("full_name", "nationality", "occupation", "employer", "move_in", "duration", "pax")
            if answers.get(key)
        },
        "step": session.get("qualification_last_key"),
        "agency": collected.get("company_name"),
        "ren": collected.get("ren_number"),
    }


def _append_transcript(store, conversation_id: int, message: Dict[str, Any]) -> None:
    if store is None:
        return
    key = _transcript_key(conversation_id)
    current = _load_json(store, key) or []
    current.append(message)
    store.set(key, json.dumps(current))


def _session_factory():
    from app.db.session import SessionLocal

    return SessionLocal


def _next_message_id() -> int:
    """A Chatwoot message id that is not reused by the next simulator run.

    The webhook debounce key is the message id alone, so ids that restart at 1
    make a later run look like a duplicate for five minutes.
    """
    message_id = uuid.uuid4().int % 10**15
    return message_id or 1


class _CaseInsensitiveHeaders(dict):
    """request.headers.get in the webhook is case-insensitive. Match that."""

    def get(self, key, default=None):
        wanted = str(key).lower()
        for existing, value in self.items():
            if str(existing).lower() == wanted:
                return value
        return default


def _request(payload: Dict[str, Any]):
    raw = json.dumps(payload).encode("utf-8")
    headers = _CaseInsensitiveHeaders()
    from app.api import webhooks as webhooks_module

    secret = webhooks_module.CHATWOOT_WEBHOOK_SECRET
    if secret:
        timestamp = str(int(time.time()))
        signature = webhooks_module.chatwoot_signature_hex(secret, raw, timestamp)
        headers["X-Chatwoot-Signature"] = f"sha256={signature}"
        headers["X-Chatwoot-Timestamp"] = timestamp

    class _Request:
        def __init__(self):
            self.headers = headers

        async def body(self):
            return raw

    return _Request()


def load_scenario(path: str) -> Dict[str, Any]:
    import yaml

    with open(path, "r", encoding="utf-8") as handle:
        loaded = yaml.safe_load(handle) or {}
    if not isinstance(loaded, dict):
        raise ValueError("Scenario file must be a mapping")
    return loaded
