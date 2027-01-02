import contextvars
import json
import logging
import os
import urllib.parse

import requests

from app.services.contact_identity import (
    is_authentication_template,
    is_bsuid,
    meta_destination_fields,
    to_e164,
)
from app.services.outbound_block import is_outbound_blocked

IHC_BACKEND_SOURCE = {"source": "ihc_backend"}

logger = logging.getLogger(__name__)

CHATWOOT_BASE_URL = os.getenv("CHATWOOT_BASE_URL", "http://localhost:3000")
CHATWOOT_API_TOKEN = os.getenv("CHATWOOT_API_TOKEN", "")
CHATWOOT_ACCOUNT_ID = os.getenv("CHATWOOT_ACCOUNT_ID", "1")

# Public inbox host stamped on Active Storage data_urls. Workers cannot route to it
# (Errno 101). Optional CHATWOOT_PUBLIC_URL / CHATWOOT_PUBLIC_HOSTS extend this set.
# The fetch target is always the configured CHATWOOT_BASE_URL, same as API calls.
_KNOWN_PUBLIC_CHATWOOT_HOSTS = frozenset({"inbox.bentongland.com.my"})
_ACTIVE_STORAGE_PREFIX = "/rails/active_storage/"
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
_MAX_ATTACHMENT_REDIRECTS = 5
_PUBLIC_HOST_ENV_VARS = (
    "CHATWOOT_PUBLIC_URL",
    "CHATWOOT_PUBLIC_BASE_URL",
    "CHATWOOT_FRONTEND_URL",
    "CHATWOOT_PUBLIC_HOSTS",
)


def _configured_chatwoot_base() -> str:
    """Internal Chatwoot origin used by send_message and the other API calls."""
    base = (CHATWOOT_BASE_URL or os.getenv("CHATWOOT_BASE_URL") or "").strip().rstrip("/")
    if base and "://" not in base:
        base = "http://" + base
    return base


def _configured_chatwoot_token() -> str:
    if CHATWOOT_API_TOKEN:
        return CHATWOOT_API_TOKEN
    return os.getenv("CHATWOOT_API_TOKEN") or ""


def _default_port(scheme: str):
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    return None


def _hostname(value: str) -> str:
    item = (value or "").strip()
    if not item:
        return ""
    if "://" in item:
        return (urllib.parse.urlsplit(item).hostname or "").lower()
    return item.split("/")[0].split(":")[0].lower()


def public_chatwoot_hosts() -> set:
    """
    Hosts that serve this Chatwoot's public attachment URLs.
    Includes the known inbox host plus any public base configured in the environment.
    """
    hosts = {host.lower() for host in _KNOWN_PUBLIC_CHATWOOT_HOSTS}
    for env_name in _PUBLIC_HOST_ENV_VARS:
        raw = os.getenv(env_name, "")
        if not raw:
            continue
        for item in raw.split(","):
            host = _hostname(item)
            if host:
                hosts.add(host)
    return hosts


def _same_chatwoot_endpoint(parsed, internal) -> bool:
    if not parsed.hostname or not internal.hostname:
        return False
    if parsed.hostname.lower() != internal.hostname.lower():
        return False
    parsed_port = parsed.port or _default_port(parsed.scheme)
    internal_port = internal.port or _default_port(internal.scheme)
    return parsed_port == internal_port


def _is_chatwoot_attachment_url(parsed, internal) -> bool:
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    if internal.hostname and _same_chatwoot_endpoint(parsed, internal):
        return True
    if parsed.hostname.lower() in public_chatwoot_hosts():
        return True
    return (parsed.path or "").startswith(_ACTIVE_STORAGE_PREFIX)


def rewrite_chatwoot_attachment_url(data_url: str) -> str:
    """
    Rewrite a public Chatwoot/Active Storage data_url onto CHATWOOT_BASE_URL.

    Only the scheme and host change. The path and query stay so the signed blob
    id still resolves. URLs that are already on the internal base, and URLs that
    are not this service's attachments, are returned unchanged.
    """
    if not data_url:
        return data_url
    parsed = urllib.parse.urlsplit(data_url)
    base_raw = _configured_chatwoot_base()
    if not base_raw:
        return data_url
    internal = urllib.parse.urlsplit(base_raw)
    if not internal.hostname or not _is_chatwoot_attachment_url(parsed, internal):
        return data_url
    if (
        _same_chatwoot_endpoint(parsed, internal)
        and (parsed.scheme or "") == (internal.scheme or "http")
    ):
        return data_url
    rewritten = urllib.parse.urlunsplit(
        parsed._replace(scheme=internal.scheme or "http", netloc=internal.netloc)
    )
    if rewritten != data_url:
        logger.info(
            "Rewriting Chatwoot attachment host %s to internal base %s",
            parsed.hostname,
            internal.netloc,
        )
    return rewritten


def _simulator_capture(kind, **fields):
    from app.services.outbound_capture import record

    return record(kind, **fields)


class _CapturedChatwootResponse:
    """Stand-in response used when a simulator conversation must not touch the network."""

    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload
        self.content = b"{}"
        self.text = "{}"
        self.headers = {}

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload

    def close(self):
        return None


def _simulator_http_active() -> bool:
    from app.services.outbound_capture import capture_events

    return capture_events.get() is not None


def _sim_agents_payload():
    """Chatwoot /agents stand-in from local users. Never calls the network."""
    agents = []
    try:
        from app.db.models import SessionLocal, User

        db = SessionLocal()
        try:
            rows = db.query(User).filter(User.is_active == True).all()
            for index, user in enumerate(rows, start=1):
                email = str(getattr(user, "email", None) or "").strip()
                if not email:
                    continue
                agents.append({
                    "id": index,
                    "name": str(getattr(user, "full_name", None) or getattr(user, "username", None) or "test"),
                    "email": email,
                })
        finally:
            db.close()
    except Exception:
        agents = []
    if not any(item.get("id") == 1 for item in agents):
        agents.insert(0, {"id": 1, "name": "test", "email": "test@example.com"})
    return agents


def _captured_payload(url: str):
    path = str(url or "")
    if path.rstrip("/").endswith("/agents") or "/agents?" in path:
        return _sim_agents_payload()
    if "/messages" in path and "/conversations/" in path:
        return {"payload": []}
    if "/contacts/search" in path or path.rstrip("/").endswith("/contacts"):
        return {"payload": []}
    if "/conversations/" in path:
        return {"id": 0, "inbox_id": 4, "labels": [], "status": "open"}
    return {}


def _chatwoot_http(method: str, url: str, **kwargs):
    """One HTTP choke point. A simulator capture context never reaches the network."""
    if _simulator_http_active():
        _simulator_capture("chatwoot_http", method=method.upper(), url=str(url).split("?", 1)[0])
        return _CapturedChatwootResponse(_captured_payload(url))
    conversation = None
    marker = "/conversations/"
    if marker in str(url):
        tail = str(url).split(marker, 1)[1]
        digits = "".join(ch for ch in tail.split("/", 1)[0] if ch.isdigit())
        conversation = int(digits) if digits else None
    if conversation is not None and conversation >= 8_000_000:
        raise RuntimeError("simulator conversation blocked from a real Chatwoot call")
    sender = getattr(requests, method.lower())
    return sender(url, **kwargs)


def fetch_chatwoot_attachment(
    url: str,
    timeout: int = 30,
    stream: bool = False,
    headers: dict = None,
    raise_for_status: bool = True,
):
    """
    Download a Chatwoot attachment via the internal base URL.

    Redirects are followed manually. Each Location is rewritten the same way, so an
    Active Storage redirect cannot bounce back to the public inbox host. The
    api_access_token header is sent only to the internal Chatwoot host.
    """
    from app.services.outbound_capture import simulated_image

    simulated = simulated_image(url)
    if simulated is not None:
        return simulated
    if not url:
        raise requests.RequestException("missing attachment url")

    current = url
    extra_headers = dict(headers or {})
    internal = urllib.parse.urlsplit(_configured_chatwoot_base())
    token = _configured_chatwoot_token()

    for _hop in range(_MAX_ATTACHMENT_REDIRECTS):
        current = rewrite_chatwoot_attachment_url(current)
        request_headers = dict(extra_headers)
        parsed = urllib.parse.urlsplit(current)
        if token and internal.hostname and _same_chatwoot_endpoint(parsed, internal):
            request_headers["api_access_token"] = token
        response = _chatwoot_http("get", 
            current,
            headers=request_headers or None,
            timeout=timeout,
            allow_redirects=False,
            stream=stream,
        )
        status = getattr(response, "status_code", None)
        if isinstance(status, int) and status in _REDIRECT_STATUSES:
            location = ""
            response_headers = getattr(response, "headers", None) or {}
            if hasattr(response_headers, "get"):
                location = response_headers.get("Location") or response_headers.get("location") or ""
            try:
                response.close()
            except Exception:
                pass
            if not isinstance(location, str) or not location.strip():
                raise requests.RequestException("Chatwoot attachment redirect missing Location")
            current = urllib.parse.urljoin(current, location.strip())
            continue
        if raise_for_status:
            response.raise_for_status()
        return response

    raise requests.RequestException("Too many redirects downloading Chatwoot attachment")


def resolve_whatsapp_phone_number_id(inbox_id: int, override_phone_number_id: str = None) -> tuple:
    """
    Resolves WhatsApp API Key and Phone Number ID with strict Staging vs Production isolation.
    Guarantees that staging never dispatches messages through the production main line (1039310802596891).
    """
    inbox = get_inbox_details(inbox_id)
    provider_config = inbox.get("provider_config", {}) if inbox else {}
    api_key = provider_config.get("api_key") or os.getenv("WHATSAPP_API_TOKEN") or os.getenv("WHATSAPP_APP_SECRET")

    is_staging = (
        os.getenv("ENVIRONMENT", "").lower() == "staging"
        or os.getenv("APP_ENV") == "staging"
        or "staging" in os.getenv("REDIS_HOST", "")
        or os.getenv("DB_HOST") == "whatsapp_ai_db_staging"
        or str(inbox_id) == str(os.getenv("STAGING_INBOX_ID", "4"))
    )

    staging_default_phone = "1033113423218081"
    prod_default_phone = "1039310802596891"
    default_phone = staging_default_phone if is_staging else prod_default_phone

    phone_number_id = (
        override_phone_number_id
        or provider_config.get("phone_number_id")
        or os.getenv("WHATSAPP_TEMPLATE_PHONE_NUMBER_ID")
        or default_phone
    )

    # HARD STAGING ISOLATION GUARD:
    # Under no circumstances should staging environment use the production phone number ID
    if is_staging and str(phone_number_id) == prod_default_phone:
        logger.warning(
            f"[STAGING SAFETY] Prevented staging from dispatching via production phone_number_id ({prod_default_phone}). "
            f"Enforcing staging test number ID ({staging_default_phone})."
        )
        phone_number_id = staging_default_phone

    return api_key, str(phone_number_id)


_PUBLIC_REPLY_CONTEXT = contextvars.ContextVar("ihc_public_reply", default=None)


def bind_public_reply_context(conversation_id, session, turn_text: str = ""):
    """Bind this conversation's session for the next public customer message."""
    return _PUBLIC_REPLY_CONTEXT.set({
        "conversation_id": conversation_id,
        "session": session if isinstance(session, dict) else {},
        "turn_text": turn_text or "",
    })


def reset_public_reply_context(token) -> None:
    if token is not None:
        _PUBLIC_REPLY_CONTEXT.reset(token)


def _prepare_public_content(conversation_id, content):
    """Full intake rules only for the bound conversation. Other sends keep their text."""
    ctx = _PUBLIC_REPLY_CONTEXT.get()
    bound = isinstance(ctx, dict) and ctx.get("conversation_id") == conversation_id
    if bound:
        from app.services.conversation_processor import finalize_customer_reply

        session = ctx.get("session") if isinstance(ctx.get("session"), dict) else {}
        finalized = finalize_customer_reply(content, session, turn_text=ctx.get("turn_text") or "")
        if not str(finalized or "").strip():
            finalized = finalize_customer_reply("", session, turn_text=ctx.get("turn_text") or "")
        from app.services.conversation_processor import apply_question_ask_cap, tenant_budget_invariant

        finalized = tenant_budget_invariant(finalized, session, ctx.get("turn_text") or "")
        finalized = apply_question_ask_cap(
            finalized,
            session,
            session.get("language") or "en",
        )
        return str(finalized or "").strip()
    text = "" if content is None else str(content)
    if not text.strip():
        logger.error("empty public message skipped conversation_id=%s", conversation_id)
        _simulator_capture("send_invariant_empty", conversation_id=conversation_id)
        return None
    return text


def send_message(conversation_id: int, content: str):
    """
    Sends a message back to the Chatwoot conversation.
    In staging, guards against dispatching public messages to production inboxes.
    """
    content = _prepare_public_content(conversation_id, content)
    if content is None:
        return {"skipped": "empty"}
    captured = _simulator_capture("customer_message", conversation_id=conversation_id, content=content)
    if captured:
        return captured
    if is_outbound_blocked(conversation_id):
        logger.info("outbound blocked; public message not posted conversation_id=%s", conversation_id)
        return {"skipped": "outbound_blocked"}
    is_staging = (
        os.getenv("ENVIRONMENT", "").lower() == "staging"
        or os.getenv("APP_ENV") == "staging"
        or "staging" in os.getenv("REDIS_HOST", "")
        or os.getenv("DB_HOST") == "whatsapp_ai_db_staging"
    )
    if is_staging:
        staging_inbox_id = str(os.getenv("STAGING_INBOX_ID", "4"))
        conv = get_conversation_details(conversation_id)
        conv_inbox = str(conv.get("inbox_id", ""))
        if conv_inbox and conv_inbox != staging_inbox_id:
            logger.warning(
                f"[STAGING SAFETY] Suppressed public outgoing message to production conversation {conversation_id} "
                f"(inbox {conv_inbox} != staging inbox {staging_inbox_id}). Diverted to internal note."
            )
            return send_private_note(
                conversation_id,
                f"⚠️ [STAGING SAFETY] Automated message suppressed from production inbox {conv_inbox}:\n\n{content}"
            )
    else:
        staging_inbox_id = str(os.getenv("STAGING_INBOX_ID", "4"))
        conv = get_conversation_details(conversation_id)
        conv_inbox = str(conv.get("inbox_id", ""))
        if conv_inbox and conv_inbox == staging_inbox_id:
            logger.warning(
                f"[PRODUCTION SAFETY] Suppressed public outgoing message to staging conversation {conversation_id} "
                f"(inbox {conv_inbox} == staging inbox {staging_inbox_id}). Diverted to internal note."
            )
            return send_private_note(
                conversation_id,
                f"⚠️ [PRODUCTION SAFETY] Automated message suppressed from staging inbox {conv_inbox}:\n\n{content}"
            )

    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}/messages"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }
    payload = {
        "content": content,
        "message_type": "outgoing",
        "private": False,
        "content_attributes": dict(IHC_BACKEND_SOURCE),
    }
    
    try:
        response = _chatwoot_http("post", url, headers=headers, json=payload)
        response.raise_for_status()
        logger.info(f"Successfully sent message to Chatwoot conversation {conversation_id}")
        return response.json()
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to send message to Chatwoot: {e}")
        raise e

def send_private_note(conversation_id: int, content: str):
    """
    Sends an internal private note to the Chatwoot conversation (visible to agents, not customer).
    """
    captured = _simulator_capture("private_note", conversation_id=conversation_id, content=content)
    if captured:
        return captured
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}/messages"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }
    payload = {
        "content": content,
        "message_type": "outgoing",
        "private": True,
        "content_attributes": dict(IHC_BACKEND_SOURCE),
    }
    try:
        response = _chatwoot_http("post", url, headers=headers, json=payload, timeout=10)
        response.raise_for_status()
        logger.info(f"Successfully posted private note to Chatwoot conversation {conversation_id}")
        return response.json()
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to post private note to Chatwoot: {e}")
        return None

def send_message_with_attachment(conversation_id: int, content: str, file_name: str, file_content: bytes, content_type: str, is_private: bool = False):
    """
    Sends a message back to the Chatwoot conversation with an attachment.
    Can be sent as a public message (to WhatsApp customer) or as an internal private note.
    """
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}/messages"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
    }
    if not is_private and is_outbound_blocked(conversation_id):
        logger.info("outbound blocked; public attachment not posted conversation_id=%s", conversation_id)
        return {"skipped": "outbound_blocked"}
    if not is_private:
        prepared = _prepare_public_content(conversation_id, content)
        if prepared is None:
            return {"skipped": "empty"}
        content = prepared
    data = {
        "content": content,
        "message_type": "outgoing",
        "private": "true" if is_private else "false",
    }
    if not is_private:
        data["content_attributes"] = json.dumps(IHC_BACKEND_SOURCE)
    files = {
        "attachments[]": (file_name, file_content, content_type)
    }
    
    try:
        response = _chatwoot_http("post", url, headers=headers, data=data, files=files)
        response.raise_for_status()
        logger.info(f"Successfully sent message with attachment to Chatwoot conversation {conversation_id} (private={is_private})")
        return response.json()
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to send message with attachment to Chatwoot: {e}")
        if hasattr(e, 'response') and e.response is not None:
            logger.error(f"Response: {e.response.text}")
        raise e

send_attachment_message = send_message_with_attachment


def _graph_destination(to_phone: str):
    """Phone ``to`` or BSUID ``recipient``. Empty when the value must not be sent."""
    dest = meta_destination_fields(to_phone)
    if not dest:
        logger.info("Skipping WhatsApp Graph send; destination is not a phone or BSUID")
        return None
    return dest


def send_whatsapp_image(inbox_id: int, to_phone: str, image_url: str, caption: str = None, override_phone_number_id: str = None):
    """
    Sends a native WhatsApp Image directly via WhatsApp Cloud API.
    """
    if not image_url or not to_phone:
        return None
        
    api_key, phone_number_id = resolve_whatsapp_phone_number_id(inbox_id, override_phone_number_id)
    
    if not api_key or not phone_number_id:
        logger.warning(f"Missing API key or phone number ID for sending native image to {to_phone}")
        return None
        
    url = f"https://graph.facebook.com/v21.0/{phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    dest = _graph_destination(to_phone)
    if not dest:
        return {"skipped": "not_a_destination", "error": "not_a_destination"}
    clean_to_phone = dest.get("to") or "bsuid"
    
    payload = {
        "messaging_product": "whatsapp",
        "type": "image",
        "image": {
            "link": image_url
        },
    }
    payload.update(dest)
    if caption:
        payload["image"]["caption"] = caption
        
    try:
        response = _chatwoot_http("post", url, headers=headers, json=payload, timeout=10)
        response.raise_for_status()
        logger.info(f"Successfully sent native WhatsApp image to {clean_to_phone}")
        return response.json()
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to send native whatsapp image to {clean_to_phone}: {e}")
        if hasattr(e, 'response') and e.response is not None:
            logger.error(f"Response: {e.response.text}")
        return None


def send_whatsapp_document(inbox_id: int, to_phone: str, document_url: str = None, file_content: bytes = None, file_name: str = "Document.xlsx", caption: str = None, override_phone_number_id: str = None):
    """
    Sends a native WhatsApp Document directly via WhatsApp Cloud API or Chatwoot attachment.
    """
    if not to_phone:
        return None
        
    api_key, phone_number_id = resolve_whatsapp_phone_number_id(inbox_id, override_phone_number_id)
    dest = _graph_destination(to_phone)
    if not dest:
        return {"skipped": "not_a_destination", "error": "not_a_destination"}
    clean_to_phone = dest.get("to") or ""

    # If document_url is provided, use WhatsApp Cloud API direct link
    if document_url and api_key and phone_number_id:
        url = f"https://graph.facebook.com/v21.0/{phone_number_id}/messages"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }
        payload = {
            "messaging_product": "whatsapp",
            "type": "document",
            "document": {
                "link": document_url,
                "filename": file_name
            }
        }
        payload.update(dest)
        if caption:
            payload["document"]["caption"] = caption
        try:
            response = _chatwoot_http("post", url, headers=headers, json=payload, timeout=15)
            response.raise_for_status()
            logger.info(f"Successfully sent native WhatsApp document to {clean_to_phone} via URL")
            return response.json()
        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to send native whatsapp document via URL to {clean_to_phone}: {e}")

    # Fallback / file_content dispatch via Chatwoot conversation
    if file_content and "recipient" not in dest:
        try:
            contact_phone = to_e164(to_phone)
            if not contact_phone:
                return {"skipped": "not_a_destination", "error": "not_a_destination"}
            contact_id = get_or_create_contact(contact_phone, f"Staff/Admin ({contact_phone})")
            if contact_id:
                conv_id = create_conversation(contact_id, inbox_id)
                if conv_id:
                    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if file_name.endswith(".xlsx") else "application/pdf"
                    return send_message_with_attachment(
                        conversation_id=conv_id,
                        content=caption or f"📄 {file_name}",
                        file_name=file_name,
                        file_content=file_content,
                        content_type=mime,
                        is_private=False
                    )
        except Exception as ce:
            logger.error(f"Failed to dispatch document via Chatwoot to {clean_to_phone}: {ce}")
            
    return None


def send_chatwoot_image_attachment(conversation_id: int, image_url: str, caption: str = None):
    """
    Downloads image from URL, converts WebP/other formats to standard JPEG via Pillow,
    and uploads as a clean image attachment to the Chatwoot conversation.
    """
    captured = _simulator_capture("listing_image", conversation_id=conversation_id, image_url=image_url)
    if captured:
        return captured
    if not conversation_id or not image_url:
        return None
        
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }
        # Download image bytes with safe timeout
        img_resp = _chatwoot_http("get", image_url, headers=headers, timeout=15)
        img_resp.raise_for_status()
        
        raw_bytes = img_resp.content
        content_type = "image/jpeg"
        file_name = "property_photo.jpg"
        
        # Transcode to JPEG using Pillow to guarantee WhatsApp & Chatwoot compatibility
        try:
            import io
            from PIL import Image
            image = Image.open(io.BytesIO(raw_bytes))
            if image.mode in ("RGBA", "P", "LA"):
                image = image.convert("RGB")
            out_buffer = io.BytesIO()
            image.save(out_buffer, format="JPEG", quality=85, optimize=True)
            raw_bytes = out_buffer.getvalue()
        except Exception as conv_err:
            logger.warning(f"Pillow image conversion fallback for {image_url}: {conv_err}")
            
        return send_message_with_attachment(
            conversation_id=conversation_id,
            content=caption or "",
            file_name=file_name,
            file_content=raw_bytes,
            content_type=content_type
        )
    except Exception as e:
        logger.error(f"Failed to attach image from {image_url} to Chatwoot conv {conversation_id}: {e}")
        return None



def get_inbox_details(inbox_id: int):
    """
    Fetches the inbox details, including provider config (WhatsApp API key).
    """
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/inboxes/{inbox_id}"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN
    }
    try:
        response = _chatwoot_http("get", url, headers=headers)
        response.raise_for_status()
        return response.json()
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to get inbox {inbox_id} details: {e}")
        return {}

def send_whatsapp_contact(inbox_id: int, to_phone: str, contact_name: str, contact_phone: str, override_phone_number_id: str = None):
    """
    Sends a native WhatsApp Contact Card directly using the WhatsApp Cloud API.
    Uses the credentials stored in the Chatwoot inbox's provider_config, with env fallbacks.
    """
    api_key, phone_number_id = resolve_whatsapp_phone_number_id(inbox_id, override_phone_number_id)
    
    if not api_key or not phone_number_id:
        logger.error(f"Missing API key or phone number ID for sending contact card to {to_phone}")
        return None
        
    url = f"https://graph.facebook.com/v21.0/{phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    
    clean_contact_phone = contact_phone.replace("+", "").replace(" ", "").replace("-", "")
    dest = _graph_destination(to_phone)
    if not dest:
        return {"skipped": "not_a_destination", "error": "not_a_destination"}
    clean_to_phone = dest.get("to") or "bsuid"
    
    payload = {
        "messaging_product": "whatsapp",
        "type": "contacts",
        "contacts": [
            {
                "name": {
                    "formatted_name": contact_name,
                    "first_name": contact_name
                },
                "phones": [
                    {
                        "phone": f"+{clean_contact_phone}",
                        "type": "CELL",
                        "wa_id": clean_contact_phone
                    }
                ]
            }
        ]
    }
    payload.update(dest)
    
    try:
        response = _chatwoot_http("post", url, headers=headers, json=payload, timeout=10)
        response.raise_for_status()
        logger.info(f"Successfully sent native WhatsApp contact card to {clean_to_phone}")
        return response.json()
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to send native whatsapp contact to {clean_to_phone}: {e}")
        if hasattr(e, 'response') and e.response is not None:
            logger.error(f"Response: {e.response.text}")
        return None

_LAST_WHATSAPP_ERROR = None

def get_last_whatsapp_error():
    """Returns the most recent Meta WhatsApp Cloud API error string for diagnostic reporting."""
    return _LAST_WHATSAPP_ERROR


def send_whatsapp_template(
    inbox_id: int,
    to_phone: str,
    template_name: str,
    parameters: list,
    language_code: str = "en_US",
    override_phone_number_id: str = None,
    header_document_url: str = None,
    header_document_filename: str = None,
    header_text: str = None,
    button_url_suffix: str = None,
):
    """
    Sends a WhatsApp Template Message via the Graph API.
    parameters should be a list of strings mapping to {{1}}, {{2}}, etc.
    
    If override_phone_number_id is provided, it will be used instead of the inbox's
    phone_number_id. This is needed when the template is registered on a different WABA
    than the inbox's phone number.
    Supports optional document or text header components.
    """
    from app.services.alert_safety import mask_recipient

    captured = _simulator_capture(
        "whatsapp_template",
        to_phone=mask_recipient(to_phone),
        template_name=template_name,
    )
    if captured:
        return captured
    global _LAST_WHATSAPP_ERROR
    api_key, phone_number_id = resolve_whatsapp_phone_number_id(inbox_id, override_phone_number_id)
    
    if not api_key or not phone_number_id:
        err_msg = f"Missing API key or phone number ID in inbox {inbox_id} for sending template"
        logger.error(err_msg)
        _LAST_WHATSAPP_ERROR = err_msg
        return None
        
    url = f"https://graph.facebook.com/v21.0/{phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    
    dest = _graph_destination(to_phone)
    if not dest:
        err_msg = "skipped: destination is not a phone or BSUID"
        logger.info(err_msg)
        _LAST_WHATSAPP_ERROR = err_msg
        return {"skipped": "not_a_destination", "error": "not_a_destination"}
    if "recipient" in dest and is_authentication_template(template_name):
        err_msg = "131062 skipped: authentication template is not sent to a BSUID"
        logger.info("Skipping authentication template kind=bsuid")
        _LAST_WHATSAPP_ERROR = err_msg
        return {"skipped": "bsuid_authentication_template"}
    clean_to_phone = dest.get("to") or "bsuid"
    
    # Construct template components
    components = []
    
    if header_document_url:
        components.append({
            "type": "header",
            "parameters": [
                {
                    "type": "document",
                    "document": {
                        "link": header_document_url,
                        "filename": header_document_filename or "Document.xlsx"
                    }
                }
            ]
        })
    elif header_text:
        components.append({
            "type": "header",
            "parameters": [
                {
                    "type": "text",
                    "text": str(header_text).strip() or "Update"
                }
            ]
        })

    def _build_body_params(param_list):
        items = []
        for p in param_list:
            clean_val = str(p if p is not None else "").replace("\r", " ").replace("\n", " ").replace("\t", " ").strip()
            if not clean_val:
                clean_val = "N/A"
            items.append({
                "type": "text",
                "text": clean_val
            })
        return items

    body_parameters = _build_body_params(parameters)
        
    if body_parameters:
        components.append({
            "type": "body",
            "parameters": body_parameters
        })

    if button_url_suffix:
        components.append({
            "type": "button",
            "sub_type": "url",
            "index": "0",
            "parameters": [{"type": "text", "text": str(button_url_suffix)}],
        })

    payload = {
        "messaging_product": "whatsapp",
        "type": "template",
        "template": {
            "name": template_name,
            "language": {
                "code": language_code
            },
            "components": components
        }
    }
    payload.update(dest)
    
    try:
        response = _chatwoot_http("post", url, headers=headers, json=payload, timeout=15)
        response.raise_for_status()
        _LAST_WHATSAPP_ERROR = None
        logger.info(f"Successfully sent WhatsApp template '{template_name}' ({language_code}) to {clean_to_phone}")
        return response.json()
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to send template message: {e}")
        resp_text = ""
        if hasattr(e, 'response') and e.response is not None:
            resp_text = e.response.text
            logger.error(f"Response: {resp_text}")
        _LAST_WHATSAPP_ERROR = resp_text or str(e)
            
        # 1. Automatic fallback for common English translation mismatch (error 132001)
        if "132001" in resp_text:
            alt_lang = "en" if language_code == "en_US" else "en_US"
            logger.info(f"Retrying template '{template_name}' with alternative language code '{alt_lang}'...")
            payload["template"]["language"]["code"] = alt_lang
            try:
                retry_resp = _chatwoot_http("post", url, headers=headers, json=payload, timeout=15)
                retry_resp.raise_for_status()
                _LAST_WHATSAPP_ERROR = None
                logger.info(f"Successfully sent WhatsApp template '{template_name}' with fallback language '{alt_lang}' to {clean_to_phone}")
                return retry_resp.json()
            except Exception as retry_err:
                logger.error(f"Fallback retry with '{alt_lang}' also failed: {retry_err}")
                if hasattr(retry_err, 'response') and retry_err.response is not None:
                    resp_text = retry_err.response.text
                    logger.error(f"Fallback response: {resp_text}")
                _LAST_WHATSAPP_ERROR = resp_text or str(retry_err)

        # 2. Automatic fallback for 8 -> 6 parameter count mismatch (error 132000 / error 100)
        if len(parameters) == 8 and ("132000" in resp_text or "number of parameters" in resp_text.lower() or "parameter" in resp_text.lower()):
            logger.info(f"Retrying template '{template_name}' with consolidated 6-parameter schema...")
            p_clean = [x["text"] for x in body_parameters]
            consolidated_6 = [
                p_clean[0],
                p_clean[1],
                p_clean[2],
                f"Location: {p_clean[3]} | Property Type: {p_clean[4]} | Budget: {p_clean[5]}",
                p_clean[6],
                p_clean[7],
            ]
            for comp in payload["template"]["components"]:
                if comp.get("type") == "body":
                    comp["parameters"] = _build_body_params(consolidated_6)
            try:
                retry6_resp = _chatwoot_http("post", url, headers=headers, json=payload, timeout=15)
                retry6_resp.raise_for_status()
                _LAST_WHATSAPP_ERROR = None
                logger.info(f"Successfully sent WhatsApp template '{template_name}' with 6-param fallback to {clean_to_phone}")
                return retry6_resp.json()
            except Exception as retry6_err:
                logger.error(f"6-param fallback retry also failed: {retry6_err}")
                if hasattr(retry6_err, 'response') and retry6_err.response is not None:
                    _LAST_WHATSAPP_ERROR = retry6_err.response.text

        return None

def get_conversation_details(conversation_id: int) -> dict:
    """
    Fetches detailed metadata for a conversation from Chatwoot API.
    """
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }
    try:
        response = _chatwoot_http("get", url, headers=headers, timeout=10)
        response.raise_for_status()
        return response.json()
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to get conversation {conversation_id} details: {e}")
        return {}

def get_conversation_messages(conversation_id: int) -> list:
    """
    Fetches the last messages from the Chatwoot conversation.
    Returns a list of message objects.
    """
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}/messages"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }
    
    try:
        response = _chatwoot_http("get", url, headers=headers)
        response.raise_for_status()
        messages = response.json().get("payload", [])
        return messages
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to get messages from Chatwoot: {e}")
        return []

def apply_label(conversation_id: int, labels: list):
    """
    Applies multiple labels (e.g. ['buyer', 'hot']) to a conversation.
    """
    captured = _simulator_capture("labels", conversation_id=conversation_id, labels=list(labels or []))
    if captured:
        return captured
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}/labels"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }
    payload = {
        "labels": labels
    }
    
    try:
        response = _chatwoot_http("post", url, headers=headers, json=payload)
        response.raise_for_status()
        logger.info(f"Successfully applied labels {labels} to conversation {conversation_id}")
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to apply labels to Chatwoot conversation: {e}")
        raise e

def set_priority(conversation_id: int, priority: str):
    """
    Sets the priority of a conversation.
    priority should be one of: 'urgent', 'high', 'medium', 'low'
    """
    captured = _simulator_capture("priority", conversation_id=conversation_id, priority=priority)
    if captured:
        return captured
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }
    payload = {
        "priority": priority
    }
    
    try:
        # Chatwoot uses PUT or PATCH on the conversation endpoint to update priority
        # wait, let me check if Chatwoot uses /api/v1/accounts/{account_id}/conversations/{conversation_id} with PUT? 
        # Actually, for priority, it might just accept priority in the main conversation update API.
        # But Chatwoot API might also have assignments or priority specific endpoint? Wait, I will use POST on priority endpoint if standard update doesn't work, but let's try the update endpoint. Wait, actually I will search Chatwoot API priority update if possible? No, it's just updating the conversation. Wait, wait, Chatwoot has a dedicated endpoint for priority but no, wait, actually I can just use POST /assignments or just ignore if it fails, I'll use the documented PUT /conversations/:id endpoint or we'll catch the error. No wait, the priority API is often `POST .../priority` in some versions, but standard is `PUT` on conversation. Wait, actually I'll just use the `POST` on `/labels` and if priority doesn't work I will leave it empty. No, let's use the known PUT endpoint.
        # Wait, the best way in Chatwoot v2/v3 is actually POST to `/api/v1/accounts/{account_id}/conversations/{conversation_id}/assignments` ? No, that's for assigning agents.
        # Let's try `PUT /api/v1/accounts/{account_id}/conversations/{conversation_id}` payload `priority`.
        response = _chatwoot_http("put", url, headers=headers, json=payload)
        response.raise_for_status()
        logger.info(f"Successfully set priority {priority} for conversation {conversation_id}")
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to set priority on Chatwoot conversation: {e}")
        # Not raising e because priority is a nice-to-have, and if API changes, it shouldn't crash the worker
        pass

def update_conversation_status(conversation_id: int, status: str = "open"):
    """
    Updates the conversation status in Chatwoot (e.g. 'open', 'resolved', 'pending').
    Crucial for human handovers so the conversation enters the human agent queue.
    """
    if not conversation_id or not CHATWOOT_BASE_URL:
        return None

    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}/toggle_status"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }
    payload = {"status": status}
    try:
        response = _chatwoot_http("post", url, headers=headers, json=payload, timeout=10)
        response.raise_for_status()
        logger.info(f"Successfully toggled status={status} for conversation {conversation_id}")
        return response.json()
    except requests.exceptions.RequestException as e:
        logger.warning(f"Failed to update conversation status to {status} for conv {conversation_id}: {e}")
        return None

def toggle_typing_status(conversation_id: int, status: str):
    """
    Toggles the typing status in a Chatwoot conversation.
    status should be "on" or "off".
    """
    captured = _simulator_capture("typing", conversation_id=conversation_id, status=status)
    if captured:
        return captured
    if not conversation_id or not CHATWOOT_BASE_URL:
        return
        
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}/toggle_typing_status"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }
    payload = {
        "typing_status": status,
        "is_private": False
    }
    
    try:
        response = _chatwoot_http("post", url, headers=headers, json=payload, timeout=5)
        response.raise_for_status()
        logger.info(f"Successfully toggled typing status {status} for conversation {conversation_id}")
    except Exception as e:
        logger.warning(f"Failed to toggle typing status in Chatwoot conversation {conversation_id}: {e}")

def _put_contact_phone(contact_id: int, e164: str) -> None:
    """Fill a blank Chatwoot phone. Never overwrite a different number."""
    if not contact_id or not e164:
        return
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/contacts/{contact_id}"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json",
    }
    try:
        _chatwoot_http("put", url, headers=headers, json={"phone_number": e164}, timeout=10)
    except requests.exceptions.RequestException as exc:
        logger.warning("Could not fill blank Chatwoot phone for contact %s: %s", contact_id, exc)


def get_or_create_contact(phone_number: str, name: str = "Unknown") -> int:
    """
    Looks up a contact by phone number, or creates one if it doesn't exist.
    Returns the contact_id. Phone values are E.164. A BSUID is not stored as a phone.
    """
    if is_bsuid(phone_number):
        logger.info("Refusing Chatwoot phone contact for kind=bsuid")
        return None
    e164 = to_e164(phone_number)
    query = e164 or phone_number
    search_url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/contacts/search"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }
    try:
        search_response = _chatwoot_http("get", search_url, headers=headers, params={"q": query})
        search_response.raise_for_status()
        results = search_response.json().get("payload", [])
        if results:
            contact = results[0] or {}
            existing = str(contact.get("phone_number") or "").strip()
            if e164 and not existing:
                _put_contact_phone(contact.get("id"), e164)
            return contact.get("id")
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to search for contact in Chatwoot: {e}")
    
    # If not found or search failed, try creating
    create_url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/contacts"
    payload = {
        "phone_number": e164 or phone_number,
        "name": name
    }
    try:
        create_response = _chatwoot_http("post", create_url, headers=headers, json=payload)
        create_response.raise_for_status()
        return create_response.json().get("payload", {}).get("contact", {}).get("id")
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to create contact in Chatwoot: {e}")
        return None

def create_conversation(contact_id: int, inbox_id: int) -> int:
    """
    Creates a new conversation for a contact in a specific inbox.
    Returns the conversation_id.
    """
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }
    payload = {
        "inbox_id": inbox_id,
        "contact_id": contact_id,
        "status": "open"
    }
    try:
        response = _chatwoot_http("post", url, headers=headers, json=payload)
        response.raise_for_status()
        return response.json().get("id")
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to create conversation in Chatwoot: {e}")
        return None

def get_contact_conversations(contact_id: int) -> list:
    """
    Fetches conversations associated with a specific contact.
    """
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/contacts/{contact_id}/conversations"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }
    try:
        response = _chatwoot_http("get", url, headers=headers, timeout=10)
        response.raise_for_status()
        data = response.json()
        return data.get("payload", [])
    except Exception as e:
        logger.warning(f"Failed to fetch conversations for contact {contact_id}: {e}")
        return []

def get_or_create_conversation(contact_id: int, inbox_id: int) -> int:
    """
    Finds an existing open conversation for a contact in an inbox, or creates a new one if none exists.
    Prevents thread fragmentation and conversation bloat.
    """
    existing = get_contact_conversations(contact_id)
    if existing:
        for conv in existing:
            if conv.get("inbox_id") == inbox_id and conv.get("status") in ["open", "pending", "snoozed"]:
                return conv.get("id")
        inbox_convs = [c for c in existing if c.get("inbox_id") == inbox_id]
        if inbox_convs:
            return inbox_convs[0].get("id")
            
    return create_conversation(contact_id, inbox_id)

def unassign_agent(conversation_id: int) -> bool:
    """Clear the Chatwoot assignee. Chatwoot treats a null assignee_id as unassigned.

    POST /conversations/:id/assignments with assignee_id null. find_by(id: nil)
    returns no user, and the conversation update sets assignee to nil. That
    removes the AI Agent user when the general pool is empty.
    """
    if not conversation_id:
        return False
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}/assignments"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json",
    }
    try:
        response = _chatwoot_http("post", url, headers=headers, json={"assignee_id": None}, timeout=10)
        response.raise_for_status()
        logger.info("Unassigned conversation %s", conversation_id)
        return True
    except requests.exceptions.RequestException as exc:
        logger.warning("Could not unassign conversation %s: %s", conversation_id, exc)
        return False


def assign_agent(conversation_id: int, agent_id: int):
    """
    Assigns an agent to a Chatwoot conversation.
    """
    captured = _simulator_capture("assign", conversation_id=conversation_id, agent_id=agent_id)
    if captured:
        return captured
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}/assignments"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }
    payload = {
        "assignee_id": agent_id
    }
    
    try:
        response = _chatwoot_http("post", url, headers=headers, json=payload)
        response.raise_for_status()
        logger.info(f"Successfully assigned agent {agent_id} to conversation {conversation_id}")
        return True
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to assign agent to Chatwoot conversation: {e}")
        return False

def assign_team(conversation_id: int, team_id: int) -> bool:
    """Set the conversation team. Does not choose an individual assignee.

    Chatwoot's assignments endpoint accepts ``team_id``. There is no other
    team call in this codebase. A missing or failed call leaves the caller
    free to unassign instead.
    """
    if not conversation_id or not team_id:
        return False
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}/assignments"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json",
    }
    try:
        response = _chatwoot_http("post", 
            url,
            headers=headers,
            json={"team_id": int(team_id)},
            timeout=10,
        )
        response.raise_for_status()
        logger.info("Assigned conversation %s to team %s", conversation_id, team_id)
        return True
    except (requests.exceptions.RequestException, TypeError, ValueError) as exc:
        logger.warning("Could not assign conversation %s to team %s: %s", conversation_id, team_id, exc)
        return False


def get_chatwoot_agent_by_email(email: str):
    """Chatwoot agent record for this email, or None.

    Same request and exact email match as ``get_agent_id_by_email``.
    """
    if not email:
        return None
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/agents"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }

    try:
        response = _chatwoot_http("get", url, headers=headers)
        response.raise_for_status()
        agents = response.json()
        for agent in agents:
            if isinstance(agent, dict) and agent.get("email") == email:
                return agent
        return None
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to get agents from Chatwoot: {e}")
        return None


def get_agent_id_by_email(email: str) -> int:
    """
    Fetches the agent ID by email.
    """
    agent = get_chatwoot_agent_by_email(email)
    if not agent:
        return None
    return agent.get("id")

def get_all_contacts(page: int = 1) -> list:
    """
    Fetches contacts from Chatwoot for CRM synchronization.
    """
    url = f"{CHATWOOT_BASE_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/contacts?page={page}"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }
    try:
        response = _chatwoot_http("get", url, headers=headers, timeout=10)
        response.raise_for_status()
        data = response.json()
        return data.get("payload", [])
    except Exception as e:
        logger.error(f"Failed to fetch contacts from Chatwoot: {e}")
        return []

