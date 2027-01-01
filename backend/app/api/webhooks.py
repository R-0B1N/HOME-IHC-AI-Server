import os
import json
import time
import datetime
import logging
import hmac
import hashlib
from fastapi import APIRouter, Request, BackgroundTasks, HTTPException, Response
import redis
from app.worker.tasks import process_conversation_queue, process_whatsapp_message

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

router = APIRouter()


def _unsigned_webhooks_allowed() -> bool:
    """True when WEBHOOK_ALLOW_UNSIGNED is unset (the default) or explicitly on.

    Set WEBHOOK_ALLOW_UNSIGNED=0 to reject webhooks whose signing secret is not configured.
    A configured secret is always verified; this flag does not bypass a bad signature.
    """
    from app.core.security import unsigned_webhook_allowed
    return unsigned_webhook_allowed("WEBHOOK_ALLOW_UNSIGNED")

# Setup Redis connection for debouncing
REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
redis_client = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, db=0)

CHATWOOT_WEBHOOK_SECRET = os.getenv("CHATWOOT_WEBHOOK_SECRET")


def chatwoot_signed_bytes(raw_body: bytes, timestamp: str | None) -> bytes:
    """Bytes Chatwoot signs. A timestamp signs ``{timestamp}.{body}``; otherwise the raw body."""
    if timestamp:
        return f"{timestamp}.".encode("utf-8") + raw_body
    return raw_body


def chatwoot_signature_hex(secret: str, raw_body: bytes, timestamp: str | None) -> str:
    """Hex HMAC-SHA256 the webhook verifier accepts for this body and timestamp."""
    return hmac.new(
        secret.encode("utf-8"),
        chatwoot_signed_bytes(raw_body, timestamp),
        hashlib.sha256,
    ).hexdigest()
WHATSAPP_APP_SECRET = os.getenv("WHATSAPP_APP_SECRET", "")
WHATSAPP_VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
TIMEOUT_SECONDS = 10

@router.get("/whatsapp")
async def verify_whatsapp_webhook(request: Request):
    """
    Handles WhatsApp Webhook Verification (Hub Challenge).
    """
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")
    
    if mode and token:
        if mode == "subscribe" and token == WHATSAPP_VERIFY_TOKEN:
            logger.info("WhatsApp WEBHOOK_VERIFIED")
            return Response(content=challenge, media_type="text/plain", status_code=200)
        else:
            raise HTTPException(status_code=403, detail="Verification failed")
    raise HTTPException(status_code=400, detail="Missing parameters")

@router.post("/whatsapp")
async def whatsapp_webhook(request: Request):
    """
    Handles WhatsApp Webhook Event Notifications.
    Validates HMAC SHA256 signature using raw body and offloads to Celery.
    """
    if not WHATSAPP_APP_SECRET and not _unsigned_webhooks_allowed():
        logger.error(
            "WHATSAPP_APP_SECRET is not configured and WEBHOOK_ALLOW_UNSIGNED is off; "
            "rejecting WhatsApp webhook."
        )
        raise HTTPException(status_code=403, detail="Webhook signature verification not configured")

    if not WHATSAPP_APP_SECRET:
        logger.warning(
            "Accepting unsigned WhatsApp webhook because WHATSAPP_APP_SECRET is unset "
            "and WEBHOOK_ALLOW_UNSIGNED defaults to on."
        )

    if WHATSAPP_APP_SECRET:
        signature = request.headers.get("X-Hub-Signature-256") or ""
        raw_body = await request.body()
        expected_sig = "sha256=" + hmac.new(
            WHATSAPP_APP_SECRET.encode("utf-8"),
            raw_body,
            hashlib.sha256
        ).hexdigest()
        try:
            signature_ok = bool(signature) and hmac.compare_digest(expected_sig, signature)
        except Exception:
            signature_ok = False
        if not signature_ok:
            logger.error("Invalid WhatsApp webhook signature.")
            raise HTTPException(status_code=403, detail="Invalid signature")

    payload = await request.json()
    
    # Extract entries
    entries = payload.get("entry", [])
    for entry in entries:
        changes = entry.get("changes", [])
        for change in changes:
            value = change.get("value", {})
            messages = value.get("messages", [])
            
            for message in messages:
                wamid = message.get("id")
                
                if wamid:
                    # Idempotency check
                    lock_key = f"whatsapp_lock_msg_{wamid}"
                    is_new = redis_client.setnx(lock_key, "1")
                    if not is_new:
                        logger.info(f"Skipping duplicate WhatsApp message: {wamid}")
                        continue
                    redis_client.expire(lock_key, 300)
                
                # Offload to Celery
                process_whatsapp_message.apply_async(args=[payload])
                
    return Response(content="OK", status_code=200)

@router.post("/chatwoot")
@router.post("/chatwoot-ai")
async def chatwoot_webhook(request: Request):
    """
    Receives webhooks from Chatwoot.
    Implements signature validation and sliding window message batching.
    """
    raw_body = await request.body()
    
    if not CHATWOOT_WEBHOOK_SECRET and not _unsigned_webhooks_allowed():
        logger.error(
            "CHATWOOT_WEBHOOK_SECRET is not configured and WEBHOOK_ALLOW_UNSIGNED is off; "
            "ignoring Chatwoot webhook."
        )
        return {"status": "ignored", "reason": "Webhook signature verification not configured"}

    if not CHATWOOT_WEBHOOK_SECRET:
        logger.warning(
            "Accepting unsigned Chatwoot webhook because CHATWOOT_WEBHOOK_SECRET is unset "
            "and WEBHOOK_ALLOW_UNSIGNED defaults to on."
        )

    if CHATWOOT_WEBHOOK_SECRET:
        signature = request.headers.get("X-Chatwoot-Signature")
        if not signature:
            logger.warning("Missing X-Chatwoot-Signature header")
            return {"status": "ignored", "reason": "Missing signature"}
            
        import base64
        timestamp = request.headers.get("X-Chatwoot-Timestamp")
        signed_payload = chatwoot_signed_bytes(raw_body, timestamp)

        expected_hex = chatwoot_signature_hex(CHATWOOT_WEBHOOK_SECRET, raw_body, timestamp)
        
        expected_b64 = base64.b64encode(hmac.new(
            CHATWOOT_WEBHOOK_SECRET.encode('utf-8'),
            signed_payload,
            hashlib.sha256
        ).digest()).decode()
        
        # Backward compatibility fallback for legacy direct raw body signing
        legacy_expected_hex = hmac.new(
            CHATWOOT_WEBHOOK_SECRET.encode('utf-8'),
            raw_body,
            hashlib.sha256
        ).hexdigest()
        
        # Chatwoot sends signature as "sha256=..."
        received_hash = signature
        if signature.startswith("sha256="):
            received_hash = signature[7:]
            
        try:
            valid = (
                hmac.compare_digest(expected_hex, received_hash) or
                hmac.compare_digest(expected_b64, received_hash) or
                hmac.compare_digest(legacy_expected_hex, received_hash)
            )
        except Exception:
            valid = False

        if not valid:
            logger.error(
                f"Invalid Chatwoot webhook signature. Received: {signature}, "
                f"Expected Hex (with ts={timestamp}): {expected_hex}, "
                f"Expected Hex (raw body): {legacy_expected_hex}"
            )
            return {"status": "ignored", "reason": "Invalid signature"}

    try:
        payload = json.loads(raw_body)
    except Exception:
        logger.error("Invalid or empty JSON payload in webhook")
        return {"status": "ignored", "reason": "invalid or empty json payload"}
    
    event_name = payload.get("event")
    
    # Handle typing events for faster dispatch
    if event_name == "conversation_typing_on":
        conversation_id = payload.get("conversation", {}).get("id")
        if conversation_id:
            active_key = f"convo_active_{conversation_id}"
            redis_client.set(active_key, time.time())
            redis_client.expire(active_key, 3600)
        return {"status": "typing_on_recorded"}

    if event_name == "conversation_typing_off":
        return {"status": "typing_off_recorded"}
        
    # Handle conversation metadata events
    if event_name == "message_updated":
        from app.services.delivery_failure import handle_message_updated
        return handle_message_updated(payload)

    if event_name == "conversation_status_changed":
        from app.services.handover_lifecycle import handle_status_changed
        from app.services.human_takeover import clear_pause_on_status

        clear_pause_on_status(payload, redis_client)
        return handle_status_changed(payload)

    if event_name in ["conversation_created", "conversation_updated", "webwidget_triggered", "contact_created"]:
        logger.info(f"Received metadata event: {event_name}. No immediate action required by AI.")
        return {"status": "ignored", "reason": f"metadata event {event_name} not handled"}

    if event_name == "contact_updated":
        # Adopt a newly shared phone onto cw:{id}, then sync bypass_ai even when phone is null.
        try:
            from app.services.contact_merge import handle_contact_updated
            handle_contact_updated(payload)
        except Exception as e:
            logger.error(f"Failed to sync contact_updated: {e}")
        
        return {"status": "contact_updated_processed"}

    # We only care about message creation events below this point
    if event_name != "message_created":
        logger.info(f"Ignoring webhook, not a message_created event (was {event_name})")
        return {"status": "ignored", "reason": "not a message_created event"}
        
    # Intercept Private Note Agent Commands (e.g., /acknowledgement or /transcript)
    is_private = payload.get("private") is True
    content = (payload.get("content") or "").strip()
    conversation = payload.get("conversation", {})
    conversation_id = conversation.get("id")

    if is_private and conversation_id and content.lower().startswith("/resume"):
        from app.services.chatwoot import send_private_note
        from app.services.human_takeover import clear_human_pause, conversation_language, resume_note_text

        language = conversation_language(payload, redis_client)
        clear_human_pause(redis_client, conversation_id)
        try:
            send_private_note(conversation_id, resume_note_text(language))
        except Exception as resume_err:
            logger.warning("Could not confirm /resume conv=%s: %s", conversation_id, resume_err)
        return {"status": "command_executed", "command": "/resume"}

    if is_private and conversation_id and (
        content.startswith("/acknowledgement") or 
        content.startswith("/transcript") or 
        content.startswith("/reset") or
        content.startswith("/report") or
        content.startswith("/nurture") or
        content.startswith("/handover-test") or
        content.startswith("/test-handover")
    ):
        logger.info(f"Agent command detected in private note for conv {conversation_id}: {content}")
        try:
            if content.startswith("/acknowledgement"):
                from app.services.acknowledgement import generate_viewing_acknowledgement, get_blank_acknowledgement_data
                from app.services.viewing_service import get_next_form_number, compute_file_sha256
                from app.services.chatwoot import send_private_note, send_message_with_attachment
                from app.db.models import SessionLocal, Customer, AcknowledgementForm
                
                args = content.split()
                should_send_customer = "send" in args
                
                from app.services.contact_identity import (
                    alert_phone_label,
                    resolve_contact_identity,
                    to_e164,
                    whatsapp_username,
                )
                contact_info = conversation.get("meta", {}).get("sender", {}) or payload.get("sender", {}) or {}
                if not isinstance(contact_info, dict):
                    contact_info = {}
                identity = resolve_contact_identity(
                    sender=contact_info,
                    conversation=conversation if isinstance(conversation, dict) else {},
                    conversation_id=conversation_id,
                )
                username = whatsapp_username(contact_info)
                display_phone = alert_phone_label(identity.get("phone_e164"), username)
                phone = to_e164(identity.get("phone_e164")) or ""
                cust_name = contact_info.get("name") or "Customer"
                
                # Fetch next sequential form number from database (Item a)
                form_no = "0191"
                cust = None
                try:
                    db = SessionLocal()
                    try:
                        form_no = get_next_form_number(db)
                        cust = db.query(Customer).filter(Customer.id == identity["customer_id"]).first()
                    finally:
                        db.close()
                except Exception as dbe:
                    logger.warning(f"Could not calculate form_no or load customer from DB for acknowledgement: {dbe}")
                
                # Start with pure blank data (Items e & f - no hallucinated sample data)
                ack_data = get_blank_acknowledgement_data(form_no=form_no)
                if cust and cust.contact_name:
                    cust_name = cust.contact_name
                if cust_name:
                    ack_data["customer_name"] = cust_name
                    ack_data["customer_signer"] = cust_name
                if phone:
                    ack_data["phone"] = phone
                
                if cust and cust.metadata_json:
                    meta = cust.metadata_json
                    if meta.get("company_name"): ack_data["company_name"] = meta["company_name"]
                    if meta.get("company_reg_no"): ack_data["company_reg_no"] = meta["company_reg_no"]
                    if meta.get("company_address"): ack_data["company_address"] = meta["company_address"]
                    if meta.get("car_plate"): ack_data["car_plate"] = meta["car_plate"]
                    if meta.get("location"): ack_data["target_location"] = meta["location"]
                    if meta.get("budget"): ack_data["remarks"] = f"Budget: {meta['budget']}"
                    if meta.get("property_type"): ack_data["property_types"] = [meta["property_type"]]
                    if meta.get("customer_request"): ack_data["customer_request"] = meta["customer_request"]
                
                res = generate_viewing_acknowledgement(ack_data)
                docx_path = res["docx_path"]
                pdf_path = res.get("pdf_path")
                form_no = res["form_no"]
                
                dispatch_path = pdf_path if pdf_path and os.path.exists(pdf_path) else docx_path
                doc_hash = compute_file_sha256(dispatch_path) if dispatch_path and os.path.exists(dispatch_path) else "pending"

                # Persist generated form record into database
                try:
                    db = SessionLocal()
                    try:
                        existing_form = db.query(AcknowledgementForm).filter(AcknowledgementForm.form_no == form_no).first()
                        if not existing_form:
                            new_ack = AcknowledgementForm(
                                form_no=form_no,
                                customer_id=cust.id if cust is not None else None,
                                viewing_date=datetime.datetime.utcnow(),
                                status="PENDING_SIGNATURE",
                                file_path=dispatch_path,
                                document_hash=doc_hash or "pending",
                                metadata_json={
                                    "conversation_id": conversation_id,
                                    "docx_path": docx_path,
                                    "pdf_path": pdf_path,
                                    "customer_name": cust_name,
                                    "phone": phone
                                }
                            )
                            db.add(new_ack)
                            db.commit()
                    finally:
                        db.close()
                except Exception as dbe:
                    logger.warning(f"Could not persist AcknowledgementForm record: {dbe}")
                
                mime = "application/pdf" if dispatch_path and dispatch_path.endswith(".pdf") else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                filename = os.path.basename(dispatch_path) if dispatch_path else f"Viewing_Acknowledgement_{form_no}.docx"
                file_bytes = b""
                if dispatch_path and os.path.exists(dispatch_path):
                    try:
                        with open(dispatch_path, "rb") as f:
                            file_bytes = f.read()
                    except Exception as fe:
                        logger.warning(f"Could not read dispatch file {dispatch_path}: {fe}")

                if should_send_customer and not phone:
                    send_private_note(
                        conversation_id,
                        f"Cannot send the acknowledgement to {cust_name}: no number on this contact.",
                    )
                    return {
                        "status": "command_executed",
                        "command": "/acknowledgement",
                        "whatsapp_sent": False,
                    }

                if should_send_customer:
                    if file_bytes:
                        send_message_with_attachment(
                            conversation_id=conversation_id,
                            content=f"Dear {cust_name}, here is your Customer Property Viewing Acknowledgement (Form No: {form_no}). Please review prior to our appointment. 😊",
                            file_name=filename,
                            file_content=file_bytes,
                            content_type=mime
                        )
                    send_private_note(
                        conversation_id,
                        f"✅ **Acknowledgement Form {form_no} Dispatched to Customer via WhatsApp.**\nFile: `{filename}`"
                    )
                else:
                    backend_url = os.getenv("BACKEND_PUBLIC_URL", "https://api.bentongland.com.my").rstrip("/")
                    from app.core.security import append_link_token
                    view_url = append_link_token(
                        f"{backend_url}/api/v1/documents/view/{doc_hash or form_no}",
                        "doc_view",
                        doc_hash or form_no,
                    )
                    download_url = append_link_token(
                        f"{backend_url}/api/v1/acknowledgements/{form_no}/download",
                        "ack_download",
                        form_no,
                    )

                    note_msg = (
                        f"📄 **Customer Property Viewing Acknowledgement Generated**\n\n"
                        f"• **Form No**: {form_no}\n"
                        f"• **Customer**: {cust_name} ({display_phone})\n"
                        f"• **View Inline**: [Open PDF Preview]({view_url})\n"
                        f"• **Direct Download**: [Download File]({download_url})\n\n"
                        f"💡 *To dispatch directly to customer on WhatsApp, reply with: `/acknowledgement send`*"
                    )
                    if file_bytes:
                        try:
                            send_message_with_attachment(
                                conversation_id=conversation_id,
                                content=note_msg,
                                file_name=filename,
                                file_content=file_bytes,
                                content_type=mime,
                                is_private=True
                            )
                        except Exception as att_err:
                            logger.warning(f"Could not send attachment note, falling back to text note: {att_err}")
                            send_private_note(conversation_id, note_msg)
                    else:
                        send_private_note(conversation_id, note_msg)
                return {"status": "command_executed", "command": "/acknowledgement"}

            elif content.startswith("/report"):
                from app.services.reporting import WeeklyDatabaseReportManager
                from app.services.chatwoot import send_private_note, send_message_with_attachment
                args = content.split()
                should_send_admins = "send" in args
                
                report_mgr = WeeklyDatabaseReportManager()
                result = report_mgr.generate_and_dispatch(send_to_admins=should_send_admins)
                
                consolidated_file = result.get("consolidated_file")
                buyer_file = result.get("buyer_file")
                owner_file = result.get("owner_file")
                
                dispatch_status = (
                    "✅ Dispatched via Meta Template utility digest to admin WhatsApp numbers"
                    if should_send_admins
                    else "ℹ️ Private note view only (Use `/report send` to dispatch to WhatsApp)"
                )
                
                full_summary = (
                    f"📊 **Weekly Business Report & Executive Summary**\n\n"
                    f"• Customers: {result.get('customers_count', 0)} ({result.get('hot_count', 0)} hot)\n"
                    f"• Buyer {result.get('buyers_count', 0)}, Seller {result.get('sellers_count', 0)}, "
                    f"Agent {result.get('agents_count', 0)}, Tenant {result.get('tenants_count', 0)}, "
                    f"Landlord {result.get('landlords_count', 0)}, Uncertain {result.get('uncertain_count', 0)}\n"
                    f"• Workbook: `{os.path.basename(consolidated_file) if consolidated_file else 'N/A'}`\n"
                    f"• WhatsApp Dispatch: {dispatch_status}\n\n"
                    f"• Tab 1: Executive KPI Summary\n"
                    f"• Tab 2: Buyer\n"
                    f"• Tab 3: Seller\n"
                    f"• Tab 4: Agent\n"
                    f"• Tab 5: Tenant\n"
                    f"• Tab 6: Landlord\n"
                    f"• Tab 7: Uncertain"
                )
                
                if consolidated_file and os.path.exists(consolidated_file):
                    with open(consolidated_file, "rb") as cf:
                        send_message_with_attachment(
                            conversation_id=conversation_id,
                            content=full_summary,
                            file_name=os.path.basename(consolidated_file),
                            file_content=cf.read(),
                            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            is_private=True
                        )
                else:
                    target_file = buyer_file if (buyer_file and os.path.exists(buyer_file)) else owner_file
                    if target_file and os.path.exists(target_file):
                        with open(target_file, "rb") as tf:
                            send_message_with_attachment(
                                conversation_id=conversation_id,
                                content=full_summary,
                                file_name=os.path.basename(target_file),
                                file_content=tf.read(),
                                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                is_private=True
                            )
                    else:
                        send_private_note(conversation_id, full_summary)
                
                return {"status": "command_executed", "command": "/report"}

            elif content.startswith("/nurture"):
                from app.services.lead_nurturing import LeadNurturingService
                from app.services.chatwoot import send_private_note
                from app.db.models import SessionLocal, Customer
                
                args = content.split()
                forced_temp = args[1].lower() if len(args) > 1 and args[1].lower() in ["hot", "warm", "cold"] else None
                
                db = SessionLocal()
                try:
                    cust = db.query(Customer).filter(Customer.conversation_ids.contains([conversation_id])).first()
                    if not cust:
                        contact_info = conversation.get("meta", {}).get("sender", {}) or payload.get("sender", {})
                        phone = (contact_info.get("phone_number") or "").replace("+", "").strip()
                        if phone:
                            cust = db.query(Customer).filter((Customer.id == phone) | (Customer.id.like(f"%{phone}%"))).first()
                    
                    if not cust:
                        send_private_note(conversation_id, f"⚠️ Cannot execute `/nurture`: Customer not found for conversation {conversation_id}.")
                        return {"status": "command_executed", "command": "/nurture"}
                    
                    nurture_service = LeadNurturingService()
                    cadence = forced_temp or (cust.metadata_json or {}).get("lead_temp") or "warm"
                    eval_res = nurture_service.evaluate_single_lead(cust, forced_cadence=cadence, db=db)
                    
                    summary_msg = (
                        f"🌱 **Lead Nurturing Follow-up Evaluated**\n\n"
                        f"• **Customer**: {cust.contact_name} ({cust.id})\n"
                        f"• **Cadence Strategy**: {cadence.upper()} (Forced: {bool(forced_temp)})\n"
                        f"• **Action Taken**: `{eval_res.get('action', 'none')}`\n"
                        f"• **Details**: {eval_res.get('details')}"
                    )
                    send_private_note(conversation_id, summary_msg)
                finally:
                    db.close()
                return {"status": "command_executed", "command": "/nurture"}

            elif content.startswith("/transcript"):
                from app.services.transcript import generate_conversation_transcript_pdf
                from app.services.chatwoot import send_private_note, send_message_with_attachment
                
                args = content.split()
                should_send_customer = "send" in args
                pdf_bytes, filename = generate_conversation_transcript_pdf(conversation_id)
                
                if should_send_customer:
                    send_message_with_attachment(
                        conversation_id=conversation_id,
                        content="Here is a verified PDF transcript of our WhatsApp conversation for your records. 😊",
                        file_name=filename,
                        file_content=pdf_bytes,
                        content_type="application/pdf"
                    )
                    send_private_note(
                        conversation_id,
                        f"📄 **Conversation Transcript {filename} dispatched to customer via WhatsApp.**"
                    )
                else:
                    send_private_note(
                        conversation_id,
                        f"📄 **Conversation Transcript Generated**\n\n"
                        f"• File: `{filename}` ({len(pdf_bytes):,} bytes)\n\n"
                        f"💡 *To dispatch directly to customer on WhatsApp, reply with: `/transcript send`*"
                    )
                return {"status": "command_executed", "command": "/transcript"}

            elif content.startswith("/reset"):
                from app.services.session_manager import SessionManager
                from app.services.chatwoot import send_private_note, get_conversation_details
                from app.db.models import SessionLocal, Customer
                
                # In private notes, payload['sender'] is the agent, not the customer!
                contact_info = conversation.get("meta", {}).get("sender", {})
                phone = contact_info.get("phone_number") or ""
                if not phone:
                    try:
                        c_details = get_conversation_details(conversation_id)
                        if c_details:
                            c_sender = (c_details.get("meta", {}) or {}).get("sender", {}) or {}
                            phone = c_sender.get("phone_number") or ""
                            if not phone and "contact" in c_details:
                                phone = (c_details.get("contact", {}) or {}).get("phone_number") or ""
                    except Exception as c_err:
                        logger.warning(f"Could not fetch conversation details for conv {conversation_id}: {c_err}")
                
                reset_now = time.time()
                # 1. Set Conversation Reset Cutoff Timestamp in Redis (valid for 7 days)
                try:
                    redis_client.set(f"convo_reset_at_{conversation_id}", str(reset_now), ex=604800)
                    redis_client.delete(f"convo_active_{conversation_id}")
                    redis_client.delete(f"convo_queue_{conversation_id}")
                    from app.services.contact_merge import session_ids_for_reset
                    for session_id in session_ids_for_reset(conversation, phone):
                        SessionManager.reset_session(session_id)
                except Exception as rerr:
                    logger.warning(f"Could not clear Redis session (Redis may be offline): {rerr}")
                
                # 2. Reset Customer in DB (introduced=False, bypass_ai=False, clear profiles)
                try:
                    db = SessionLocal()
                    try:
                        cust = None
                        sender_id = (contact_info or {}).get("id")
                        if sender_id not in (None, ""):
                            cust = db.query(Customer).filter(Customer.id == f"cw:{sender_id}").first()
                        if not cust and phone:
                            from app.services.contact_identity import to_e164
                            e164_phone = to_e164(phone)
                            if e164_phone:
                                cust = db.query(Customer).filter(
                                    (Customer.id == e164_phone) | (Customer.id == e164_phone[1:])
                                ).first()
                        if not cust:
                            cust = db.query(Customer).filter(Customer.conversation_ids.contains([conversation_id])).first()
                        
                        if cust:
                            cust_phone = str(cust.id)
                            clean_cphone = cust_phone.replace("+", "").replace(" ", "").replace("-", "")
                            SessionManager.reset_session(cust_phone)
                            SessionManager.reset_session(clean_cphone)
                            SessionManager.reset_session(f"+{clean_cphone}")
                            meta = dict(cust.metadata_json or {})
                            meta["bypass_ai"] = False
                            meta["manual_bypass_ai"] = False
                            meta["handover_completed"] = False
                            meta.pop("locked_intent", None)
                            meta.pop("locked_lead_temp", None)
                            meta["introduced"] = False
                            meta["lead_temp"] = "Warm"
                            meta["collected_data"] = {}
                            meta["requirements_profile"] = {}
                            meta["multi_intent_profile"] = {}
                            meta["intent_progression"] = []
                            meta["interested_property"] = None
                            meta["presented_properties"] = []
                            meta["shortlisted_properties"] = []
                            meta["viewing_acknowledgement"] = None
                            meta["last_reset_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                            cust.metadata_json = meta
                            try:
                                from sqlalchemy.orm.attributes import flag_modified
                                flag_modified(cust, "metadata_json")
                            except Exception:
                                pass
                            db.commit()
                            logger.info(f"Reset customer {cust.id} metadata for conversation {conversation_id}")
                    finally:
                        db.close()
                except Exception as dbe:
                    logger.warning(f"Error resetting customer in DB: {dbe}")
                
                send_private_note(
                    conversation_id,
                    "🔄 **Session & AI State Reset Complete**\n\n"
                    "• Redis session & conversation queues cleared.\n"
                    f"• Reset timestamp recorded: `{reset_now:.2f}` (all prior messages purged).\n"
                    "• `bypass_ai` reset to `False` & `introduced` reset to `False`.\n"
                    "• Next customer message will trigger a completely fresh greeting."
                )
                return {"status": "command_executed", "command": "/reset"}

            elif content.startswith("/handover-test") or content.startswith("/test-handover"):
                from app.services.lead_handover import LeadHandoverService
                from app.services.chatwoot import send_private_note
                
                service = LeadHandoverService()
                test_lead = {
                    "conversation_id": conversation_id,
                    "customer_name": "[TEST] Verification Lead",
                    "customer_phone": "N/A (Admin Simulation)",
                    "intent": "TENANT",
                    "city": "Bentong",
                    "property_category": ["Rental / Commercial"],
                    "budget": "RM 2,500 / month",
                    "title": "Bentong Rental Inquiry (Simulation)",
                    "inquiry_text": "🧪 Admin Handover Verification Test: Testing Meta WhatsApp Template 'new_lead_alert_utility'.",
                    "admin_only": True,
                }
                result = service.dispatch(test_lead, admin_only=True)
                
                delivery_details = result.get("delivery_details") or {}
                breakdown_lines = []
                for phone, det in delivery_details.items():
                    if det.get("status") == "sent":
                        breakdown_lines.append(f"  - `{phone}`: ✅ Sent (`{det.get('message_id', 'wamid.ok')}`)")
                    else:
                        breakdown_lines.append(f"  - `{phone}`: ❌ Failed ({det.get('error', 'Error')})")
                breakdown_str = "\n".join(breakdown_lines) if breakdown_lines else f"  - {', '.join(result.get('routed_to', [])) or 'None'}"

                summary = (
                    f"🧪 **Handover Simulation Dispatched**\n\n"
                    f"• 📋 **Template**: `new_lead_alert_utility` (en)\n"
                    f"• 📲 **Targeted Numbers**: {', '.join(result.get('targeted_numbers', result.get('routed_to', [])))}\n"
                    f"• ⚡ **Status**: `{result.get('status')}`\n"
                    f"• 📡 **Delivery Breakdown**:\n{breakdown_str}\n"
                    f"• ℹ️ **Safety**: Customer phone omitted; zero customer cards sent."
                )
                send_private_note(conversation_id, summary)
                return {"status": "command_executed", "command": "/handover-test"}

        except Exception as cmd_err:
            logger.error(f"Failed to execute agent command '{content}': {cmd_err}")
            from app.services.chatwoot import send_private_note
            try:
                send_private_note(conversation_id, f"⚠️ Failed to execute command `{content}`: {cmd_err}")
            except Exception:
                pass
            return {"status": "command_error", "error": str(cmd_err)}

    message_type = payload.get("message_type")
    # message_type == "incoming" means incoming message from customer.
    # Outgoing rows are not queued. A human agent send or a phone-app echo
    # pauses auto-replies. The bot's own sends do not.
    if message_type != "incoming" and message_type != 0:
        from app.services.human_takeover import handle_non_incoming_message

        inbox_id = payload.get("inbox", {}).get("id") or payload.get("conversation", {}).get("inbox_id")
        runtime_env = os.getenv("ENVIRONMENT", "production").lower()
        staging_inbox_id = str(os.getenv("STAGING_INBOX_ID", "4"))
        inbox_allowed = True
        if runtime_env == "staging" and str(inbox_id) != staging_inbox_id:
            inbox_allowed = False
        elif runtime_env == "production" and str(inbox_id) == staging_inbox_id:
            inbox_allowed = False
        if not inbox_allowed:
            logger.info(
                "Ignoring outgoing webhook for the other environment (inbox_id=%s env=%s)",
                inbox_id,
                runtime_env,
            )
            return {"status": "skipped", "reason": "environment inbox isolation"}
        return handle_non_incoming_message(payload, redis_client)
        
    # Master AI Toggle — if disabled, do NOT queue messages or trigger typing
    try:
        master_ai_raw = redis_client.get("master_ai_enabled")
        master_ai_on = master_ai_raw.decode("utf-8") == "true" if master_ai_raw else True
        if not master_ai_on:
            logger.info(f"Master AI is OFF. Ignoring incoming message (event: {event_name}).")
            return {"status": "skipped", "reason": "master_ai_disabled"}
    except Exception as e:
        logger.error(f"Error checking master AI status: {e}. Failing closed to protect production.")
        return {"status": "skipped", "reason": "master_ai_error_fail_closed"}

    inbox_id = payload.get("inbox", {}).get("id") or payload.get("conversation", {}).get("inbox_id")
    
    # Environment Isolation: Prevent Staging AI and Production AI cross-firing on inappropriate inboxes
    runtime_env = os.getenv("ENVIRONMENT", "production").lower()
    staging_inbox_id = str(os.getenv("STAGING_INBOX_ID", "4"))
    if runtime_env == "staging":
        # Staging must strictly ignore messages from production inboxes (including Inbox 3, which is Voon's live number)
        if str(inbox_id) != staging_inbox_id:
            logger.info(f"Staging environment ignoring production inbox message (inbox_id: {inbox_id}).")
            return {"status": "skipped", "reason": "staging_ignores_production_inbox"}
    elif runtime_env == "production":
        # Production must strictly ignore messages from staging/test inboxes (e.g. Inbox 4)
        if str(inbox_id) == staging_inbox_id:
            logger.info(f"Production environment ignoring staging inbox message (inbox_id: {inbox_id}).")
            return {"status": "skipped", "reason": "production_ignores_staging_inbox"}
    
    conversation = payload.get("conversation", {})
    conversation_id = conversation.get("id")
    message_id = payload.get("id")
    
    if not message_id or not conversation_id:
        logger.info("Ignoring webhook, no message or conversation id found")
        return {"status": "ignored", "reason": "no message or conversation id"}
        
    # Strictly debounce duplicate message_ids to prevent processing the exact same webhook twice
    message_lock_key = f"chatwoot_lock_msg_{message_id}"
    is_new = redis_client.setnx(message_lock_key, "1")
    if not is_new:
        return {"status": "skipped", "reason": "exact message already processed (debounced)"}
    redis_client.expire(message_lock_key, 300)
    
    # 1. Append message payload to conversation queue
    queue_key = f"convo_queue_{conversation_id}"
    redis_client.rpush(queue_key, json.dumps(payload))
    # Ensure queue doesn't stay in redis forever if something fails
    redis_client.expire(queue_key, 3600)
    
    # 2. Update the last active timestamp
    active_key = f"convo_active_{conversation_id}"
    current_time = time.time()
    redis_client.set(active_key, current_time)
    redis_client.expire(active_key, 3600)
    
    # 3. Immediately trigger typing indicator so customer sees AI is active
    try:
        from app.services.chatwoot import toggle_typing_status
        toggle_typing_status(conversation_id, "on")
    except Exception as te:
        logger.warning(f"Could not immediately trigger typing indicator for conv {conversation_id}: {te}")
    
    # 4. Schedule the Celery task to check the queue in 10 seconds
    process_conversation_queue.apply_async(
        args=[conversation_id, current_time], 
        countdown=TIMEOUT_SECONDS
    )
    
    return {"status": "queued", "conversation_id": conversation_id, "message_id": message_id}
