import logging
import requests
import os
import json
from openai import OpenAI
import re

from app.services.chatwoot import fetch_chatwoot_attachment
from app.services.system_prompts import strip_vision_artifacts

logger = logging.getLogger(__name__)

_vllm_env = os.getenv("VLLM_BASE_URL") or os.getenv("OLLAMA_BASE_URL") or "http://crm-vllm:8000/v1"
if not _vllm_env.endswith("/v1"):
    _vllm_env = f"{_vllm_env.rstrip('/')}/v1"
VLLM_BASE_URL = _vllm_env
WHISPER_API_URL = os.getenv("WHISPER_API_URL", "http://crm-whisper:8000/v1/audio/transcriptions")
LLM_MODEL_NAME = os.getenv("LLM_MODEL_NAME", "google/gemma-4-12B-it")

# Initialize OpenAI client for vLLM
llm_client = OpenAI(
    api_key="EMPTY",
    base_url=VLLM_BASE_URL
)

# One short vision read of a customer photo. Separate from the reply call.
# Default ON. Set PHOTO_VISION_ENABLED=0 to skip the call; failure still
# returns an empty description and the turn continues.
PHOTO_VISION_MAX_TOKENS = 80
_PHOTO_VISION_IMAGES = 2
# Raised read budget is a request parameter only. The vLLM server config is unchanged.
# A call that does not fit the server context still returns "" and the turn continues.
_PHOTO_VISION_TOKENS_RAISED = 160
_PHOTO_VISION_IMAGES_RAISED = 4


def active_vision_max_tokens() -> int:
    from app.services.phase0_flags import vision_read_budget_enabled

    if vision_read_budget_enabled():
        return _PHOTO_VISION_TOKENS_RAISED
    return PHOTO_VISION_MAX_TOKENS


def active_vision_image_limit() -> int:
    from app.services.phase0_flags import vision_read_budget_enabled

    if vision_read_budget_enabled():
        return _PHOTO_VISION_IMAGES_RAISED
    return _PHOTO_VISION_IMAGES
_NO_VISION_TEXT = re.compile(
    r"^(?:none|n/?a|empty|no(?:\s+visible)?\s+text|unreadable|not readable|"
    r"i (?:can(?:not|'t)|could not) (?:read|see)(?:\s+any)?(?:\s+text)?\.?)$",
    re.IGNORECASE,
)


def photo_vision_enabled() -> bool:
    raw = os.getenv("PHOTO_VISION_ENABLED", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def customer_image_part(img):
    """OpenAI image_url part for a base64 string, data/http URL, or {url} dict."""
    if isinstance(img, str) and img.strip():
        if img.startswith(("http://", "https://", "data:")):
            url = img
        else:
            url = f"data:image/jpeg;base64,{img}"
        return {"type": "image_url", "image_url": {"url": url}}
    if isinstance(img, dict) and img.get("url"):
        return {"type": "image_url", "image_url": {"url": img["url"]}}
    return None


def _clean_vision_text(raw: str) -> str:
    text = (raw or "").strip()
    text = re.sub(r"^```(?:text|json)?", "", text, flags=re.IGNORECASE).strip()
    if text.endswith("```"):
        text = text[:-3].strip()
    text = text.strip('"').strip("'").strip()
    text = re.sub(r"\s+", " ", text)
    if not text or _NO_VISION_TEXT.match(text):
        return ""
    return text[:400]


def describe_customer_photos(images) -> str:
    """
    Transcribe a customer photo in one small request: FOR RENT / FOR SALE,
    phone numbers, place names, shop type, and any other visible text.

    Returns "" when vision is off, there is no image, or the call times out
    or errors. Never raises.
    """
    if not photo_vision_enabled() or not images:
        return ""
    parts = [{
        "type": "text",
        "text": (
            "Transcribe only text that is visibly printed on this photo. "
            "Include FOR RENT or FOR SALE (出租/招租/出售), phone numbers, "
            "street or area names, and the shop type. One short line. "
            "If nothing is readable, reply with none. Do not guess and do not ask a question."
        ),
    }]
    added = 0
    for img in list(images)[:active_vision_image_limit()]:
        part = customer_image_part(img)
        if part:
            parts.append(part)
            added += 1
    if added == 0:
        return ""
    try:
        response = llm_client.chat.completions.create(
            model=LLM_MODEL_NAME,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You read visible text on property advertisement photos for Home IHC. "
                        "Output one plain line of transcription and nothing else."
                    ),
                },
                {"role": "user", "content": parts},
            ],
            max_tokens=active_vision_max_tokens(),
            temperature=0.0,
            timeout=12.0,
        )
        content = ""
        if response and response.choices:
            content = response.choices[0].message.content or ""
        description = _clean_vision_text(content)
        logger.info("Photo vision transcribed %s characters", len(description))
        return description
    except Exception as exc:
        logger.warning("Photo vision transcription failed: %s", exc)
        return ""


def _photo_show_note(description: str) -> str:
    description = re.sub(r"\s+", " ", (description or "").strip())
    if not description:
        return ""
    if description[-1] not in ".!?":
        description += "."
    return (
        "[Photo shows: "
        f"{description} "
        + (
            "This is a business card, not a property advertisement.]"
            if "business card" in description.lower() or "name card" in description.lower() or "kad nama" in description.lower()
            else "The customer is asking about this advertisement, not offering their own property.]"
        )
    )


def append_photo_description(text: str, description: str) -> str:
    """Append a [Photo shows: ...] note for classifiers, search, and the reply text."""
    return append_photo_descriptions(text, [description])


def append_photo_descriptions(text: str, descriptions) -> str:
    """One [Photo shows:] note per image, in order. Empty reads are skipped."""
    base = (text or "").strip()
    if "[Photo shows:" in base:
        return base
    notes = [note for note in (_photo_show_note(item) for item in (descriptions or [])) if note]
    if not notes:
        return base
    block = "\n".join(notes)
    if not base:
        return block
    return f"{base}\n{block}"

def transcribe_audio(audio_url: str) -> str:
    """
    Downloads audio and sends to Whisper (or audio transcription engine).
    Uses a targeted multilingual domain prompt covering Malaysian real estate terms
    in Mandarin, Cantonese, Hokkien, Bahasa Melayu, and English.
    """
    logger.info(f"Transcribing audio from {audio_url}")

    # Download failures propagate so the conversation processor can log them
    # and ask the customer to send the photo again. Whisper failures still
    # return an empty transcript.
    audio_resp = fetch_chatwoot_attachment(audio_url, timeout=30)

    try:
        # POST to whisper API with domain vocabulary biasing
        multilingual_prompt = (
            "Irene Leong, ERA Realtor, Home IHC, BentongLand, Pahang, Kuantan, Bentong, Raub, Karak, Temerloh, Mentakab, Triang, Bera. "
            "店面, 铺位, 铺头, 双层排屋, 农业地, 榴莲园, 佣金, 一个月佣金, 租金, 一个月租金, 顶手费, 招租, 出租, 买卖, 一间, 一个月, 订金, 押金, 发展地, 商业地, 睇楼, 屋主, 业主. "
            "Tanah, kedai, sewa, jual, sewa sebulan, komisen agent, deposit 2+1, geran freehold leasehold, Musang King. "
            "Tiàm-thâu, Chhu, Chhut-cho͘, Bóe, Bē, Thô͘-tī. Shoplot, commercial shop, rental, one month advance commission, ROI."
        )
        
        files = {
            'file': ('audio.ogg', audio_resp.content, 'audio/ogg')
        }
        data = {
            'model': 'whisper-1',
            'prompt': multilingual_prompt,
            'temperature': 0.0
        }
        
        logger.info(f"Sending audio to Whisper API with domain prompt biasing: {WHISPER_API_URL}")
        whisper_resp = requests.post(WHISPER_API_URL, files=files, data=data, timeout=120)
        
        if whisper_resp.status_code != 200:
            logger.error(f"Whisper API failed with status {whisper_resp.status_code}: {whisper_resp.text}")
            whisper_resp.raise_for_status()
            
        # 3. Clean and filter transcript
        result = whisper_resp.json()
        transcript = (result.get("text") or "").strip()
        
        # Filter out common Whisper silence/hallucination tokens on short/silent audio
        hallucinations = [
            "[blank_audio]", "[music]", "[applause]", "[laughter]", "(silence)",
            "thank you.", "thanks for watching!", "thanks for watching.", "please subscribe",
            "amara.org", "subtitle by", "subtitles by", "字幕由", "谢谢观看", "感谢观看"
        ]
        if transcript.lower() in hallucinations:
            logger.info(f"Filtered Whisper hallucination artifact: '{transcript}'")
            return ""
            
        logger.info(f"Transcription successful: {transcript}")
        return transcript
        
    except Exception as e:
        logger.error(f"Failed to transcribe audio: {e}")
        return ""

def _parse_json_from_llm(raw_text: str) -> dict:
    """Helper to extract and parse JSON from LLM output with auto-repair fallback."""
    if not raw_text or not raw_text.strip():
        return None
    raw_text = raw_text.replace('“', '"').replace('”', '"').replace("‘", "'").replace("’", "'").strip()
    
    # Strip markdown code blocks if present
    if "```" in raw_text:
        match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', raw_text, re.DOTALL)
        if match:
            raw_text = match.group(1)
        else:
            raw_text = re.sub(r'```(?:json)?', '', raw_text)
            raw_text = raw_text.replace('```', '').strip()

    json_match = re.search(r'\{.*\}', raw_text, re.DOTALL)
    clean_json = json_match.group(0) if json_match else raw_text
    
    try:
        return json.loads(clean_json, strict=False)
    except Exception:
        # Fallback: attempt to repair truncated JSON (e.g. unclosed brackets)
        try:
            repaired = clean_json.rstrip()
            if not repaired.endswith("}"):
                repaired = repaired + "}"
            return json.loads(repaired, strict=False)
        except Exception:
            try:
                # Try trimming up to last comma and adding closing bracket
                last_comma = clean_json.rfind(",")
                if last_comma != -1:
                    repaired_comma = clean_json[:last_comma] + "}"
                    return json.loads(repaired_comma, strict=False)
            except Exception:
                pass
        
        # Regex extraction fallback for a CLOSED response string (unescaped newlines, etc.).
        # An unclosed value means max_tokens cut the reply mid-sentence. Do not return
        # that fragment — callers would send it to the customer as a finished message.
        resp_match = re.search(r'"response"\s*:\s*"([^"]*)', raw_text, re.DOTALL)
        if resp_match:
            end = resp_match.end()
            if end < len(raw_text) and raw_text[end] == '"':
                intent_match = re.search(r'"intent"\s*:\s*"([^"]*)"', raw_text)
                intent = intent_match.group(1) if intent_match else "general"
                return {"intent": intent, "response": resp_match.group(1).strip()}
            logger.error("Discarding truncated unclosed LLM response string")
            return None

        logger.error(f"Failed to parse LLM JSON: {raw_text[:200]}...")
        return None

def generate_response(prompt: str, contact_info: dict, db_context: dict = None, images: list = None, conversation_history: str = "") -> dict:
    """
    Calls the vLLM via OpenAI API spec to categorize and generate a response.
    Returns a dict containing 'intent' and 'response'.
    """
    role = db_context.get("role", "customer") if db_context else "customer"
    context_data = json.dumps(db_context.get("data", {})) if db_context else "{}"
    
    system_prompt = f"""
    You are an expert Real Estate AI CRM assistant for Home IHC Sdn Bhd.
    The current user has the role: {role}.
    
    Recent Conversation History (Chronological):
    {conversation_history}
    
    Database Context:
    {context_data}
    
    Instructions:
    1. Read the Conversation History carefully. The user might change their mind or correct you (e.g. "no, I want X instead of Y"). ALWAYS respect their most recent request and adjust your response accordingly.
    2. DO NOT invent or make up properties. ONLY suggest properties that are explicitly listed in the Database Context. If the Database Context doesn't have matching listings, explicitly tell the user.
    3. Present ALL matching properties provided in the Database Context clearly. Do not artificially limit the number unless the user asks for a specific number.
    4. If the user is a Bank Valuer, ask them for the property location, quoted bank value, and listed selling price so we can log it.
    5. If the user's intent is unclear, ask a polite clarifying question.
    6. Analyze any attached images or documents closely to answer the user's inquiry.
    7. You MUST output your response strictly as a JSON object with exactly four string fields:
       - "intent": Classify the user into one of: "buyer", "seller", "tenant", "agent", "bank valuer", or "general".
       - "lead_temperature": Analyze the user's sentiment ("Hot", "Warm", or "Cooling").
       - "response": Your friendly, helpful, conversational reply to the user.
       - "summary": A brief one or two sentence summary of the conversation so far, capturing the user's main needs or questions.
    """
    
    user_content = []
    if prompt:
        user_content.append({"type": "text", "text": prompt})
    else:
        user_content.append({"type": "text", "text": "Please analyze the attached context."})
        
    if images:
        for img in images:
            user_content.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{img}"}
            })
            
    try:
        response = llm_client.chat.completions.create(
            model=LLM_MODEL_NAME,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content}
            ],
            response_format={"type": "json_object"},
            max_tokens=350,
            timeout=30.0
        )
        raw_text = response.choices[0].message.content
        
        parsed = _parse_json_from_llm(raw_text)
        if parsed:
            # Edge case handling
            if isinstance(parsed.get("response"), str) and '"intent"' in parsed.get("response") and '"response"' in parsed.get("response"):
                try:
                    inner_parsed = json.loads(parsed["response"].replace('“', '"').replace('”', '"'))
                    parsed["response"] = inner_parsed.get("response", parsed["response"])
                except json.JSONDecodeError:
                    match = re.search(r'"response"\s*:\s*"([^"]*)', parsed["response"])
                    if match:
                        parsed["response"] = match.group(1)
            return parsed
        else:
            match = re.search(r'"response"\s*:\s*"([^"]*)', raw_text)
            fallback_response = match.group(1) if match else "I'm sorry, I'm having trouble processing your request completely right now. A senior agent will contact you shortly."
            return {"intent": "general", "lead_temperature": "Warm", "response": fallback_response}
            
    except Exception as e:
        logger.error(f"Failed to communicate with LLM: {e}")
        raise e

_RENT_MARKERS = ("for rent", "untuk disewa", "出租", "招租")
_SALE_MARKERS = ("for sale", "dijual", "出售")
_SHOP_MARKERS = ("shoplot", "shop lot", "shop-lot", "kedai", "店面")


def _blank_criteria_value(value) -> bool:
    return value is None or str(value).strip().lower() in {"", "null", "none"}


_PHOTO_FRAMING = re.compile(
    r"\s*(?:The customer is asking about this advertisement, not offering their own property"
    r"|This is a business card, not a property advertisement)\.?\s*",
    re.IGNORECASE,
)


def photo_show_segments(prompt: str) -> list:
    """OCR inside each [Photo shows:] note, without the framing sentence."""
    from app.services.system_prompts import photo_show_note_bodies

    notes = photo_show_note_bodies(prompt or "")
    segments = []
    for note in notes:
        body = _PHOTO_FRAMING.sub(" ", note or "")
        body = re.sub(r"\s+", " ", body).strip(" .;")
        if body:
            segments.append(body)
    return segments


def photo_shows_body(prompt: str) -> str:
    """Text inside [Photo shows: ...]. The customer's own messages are not included."""
    segments = photo_show_segments(prompt)
    if segments:
        return " ".join(segments).strip()
    from app.services.system_prompts import photo_show_note_bodies

    notes = photo_show_note_bodies(prompt or "")
    parts = [re.sub(r"\s+", " ", note).strip() for note in notes if note and note.strip()]
    return " ".join(parts).strip()


def sign_and_customer_text(prompt: str) -> str:
    """Vision-note body plus the customer's own caption. History is not included."""
    prompt = prompt or ""
    body = photo_shows_body(prompt)
    own = strip_vision_artifacts(prompt)
    parts = [body] if body else []
    if own:
        parts.append(own)
    return " ".join(parts).strip()


def _contains_marker(text: str, markers) -> bool:
    lowered = (text or "").lower()
    for marker in markers:
        if marker.lower() in lowered or marker in (text or ""):
            return True
    return False


def _has_shop_word(text: str) -> bool:
    if _contains_marker(text, _SHOP_MARKERS):
        return True
    if re.search(r"\bshop\b", (text or "").lower()):
        return True
    return "店" in (text or "")


def analyze_advert_text(prompt: str) -> dict:
    """
    Deterministic reading of a sign note plus the customer's own words.
    A rental marker does not require a town. 出租 inside the note is a rental
    enquiry, not a landlord role.
    """
    text = sign_and_customer_text(prompt)
    rental = _contains_marker(text, _RENT_MARKERS)
    sale = _contains_marker(text, _SALE_MARKERS) and not rental
    return {
        "text": text,
        "rental": rental,
        "sale": sale,
        "commercial": _has_shop_word(text),
    }


def apply_deterministic_sign_criteria(criteria: dict, prompt: str) -> dict:
    """Overlay rental/sale/commercial fields the model left null."""
    base = criteria if isinstance(criteria, dict) else {}
    out = {
        "location": None if _blank_criteria_value(base.get("location")) else base.get("location"),
        "property_type": None if _blank_criteria_value(base.get("property_type")) else base.get("property_type"),
        "category": None if _blank_criteria_value(base.get("category")) else base.get("category"),
        "max_price": None if _blank_criteria_value(base.get("max_price")) else base.get("max_price"),
    }
    advert = analyze_advert_text(prompt)
    if advert["rental"]:
        out["transaction"] = "rent"
        out["enquiry"] = "rental"
    elif advert["sale"]:
        out["transaction"] = "sale"
        out["enquiry"] = "sale"
    if advert["commercial"]:
        out["category"] = "commercial"
        if _blank_criteria_value(out.get("property_type")):
            out["property_type"] = "shop"
    return out


def extract_property_search_criteria(prompt: str, conversation_history: str = "") -> dict:
    """
    Extracts property search criteria from the user's prompt using the LLM.
    Returns a dictionary with 'location', 'property_type', and 'max_price'.
    """
    system_prompt = f"""
    You are an intelligent real estate search parser. 
    Analyze the user's latest message and the recent conversation history to extract the property search criteria.
    Pay close attention to corrections (e.g., if the user previously wanted Raub but now wants Bentong, output Bentong).
    
    Recent Conversation History (Chronological):
    {conversation_history}
    
    Current Message:
    {prompt}
    
    Output strictly as a JSON object with these fields:
    - "location": The specific city, state, or area explicitly mentioned by the user. If the user does NOT explicitly mention a location, you MUST output null.
    - "property_type": The type of property explicitly mentioned (e.g., "semi d", "land", "orchard", "house", "shop"). Output null if not specified.
    - "category": High-level category: "residential", "commercial", "industrial", "agricultural", or null. Note: "semi d", "terrace", "bungalow", "house", "home", "condo" MUST be classified as "residential".
    - "max_price": The maximum budget as an integer. Output null if not specified.
    """
    
    try:
        response = llm_client.chat.completions.create(
            model=LLM_MODEL_NAME,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt}
            ],
            response_format={"type": "json_object"},
            max_tokens=300,
            timeout=15.0
        )
        raw_text = response.choices[0].message.content
        parsed = _parse_json_from_llm(raw_text)
        if parsed:
            prop_t = parsed.get("property_type")
            cat = parsed.get("category")
            if not cat and prop_t:
                pt_lower = str(prop_t).lower()
                if any(k in pt_lower for k in ["semi d", "semi-d", "house", "terrace", "bungalow", "home", "condo", "apartment", "residential"]):
                    cat = "residential"
                elif any(k in pt_lower for k in ["shop", "commercial", "office", "retail"]):
                    cat = "commercial"
                elif any(k in pt_lower for k in ["factory", "warehouse", "industrial", "kilang"]):
                    cat = "industrial"
                elif any(k in pt_lower for k in ["land", "durian", "orchard", "agricultural"]):
                    cat = "agricultural"
            parsed_criteria = {
                "location": parsed.get("location"),
                "property_type": prop_t,
                "category": cat,
                "max_price": parsed.get("max_price")
            }
            return apply_deterministic_sign_criteria(parsed_criteria, prompt)
        return apply_deterministic_sign_criteria({}, prompt)
    except Exception as e:
        logger.error(f"Failed to extract search criteria: {e}")
        return apply_deterministic_sign_criteria({}, prompt)

def extract_multi_intent_context(prompt: str, conversation_history: str = "", existing_profile: dict = None) -> dict:
    """
    Analyzes evolving customer preferences, multi-intent switches, budget contradictions,
    and hybrid property opportunities using LLM with deterministic NLP fallback.
    """
    clean_text = (prompt or "").lower()
    existing_profile = existing_profile or {}
    
    # 1. Deterministic NLP extraction baseline (Fast, reliable, offline-ready)
    # Location mapping
    detected_loc = None
    for loc in ["bentong", "raub", "karak", "temerloh", "mentakab", "kuantan", "bukit tinggi", "janda baik", "cheroh", "tras", "lanchang", "maran", "triang", "pahang"]:
        if loc in clean_text:
            detected_loc = loc.title()
            break
            
    # Category mapping
    detected_cat = None
    detected_type_label = None
    if any(k in clean_text for k in ["rumah kedai", "shop-house", "shophouse", "commercial & residential", "live-work", "店屋"]):
        detected_cat = "hybrid"
        detected_type_label = "Dual-Purpose Shop-House"
    elif any(k in clean_text for k in ["shop", "shoplot", "shop lot", "retail", "commercial", "office", "kedai", "店面", "铺位", "店"]):
        detected_cat = "commercial"
        detected_type_label = "Commercial Shop Lot"
    elif any(k in clean_text for k in ["house", "terrace", "semi-d", "semi d", "bungalow", "apartment", "condo", "home", "residential", "排屋", "住宅", "住家"]):
        detected_cat = "residential"
        detected_type_label = "Residential House"
    elif any(k in clean_text for k in ["durian", "orchard", "land", "tanah", "kebun", "ladang", "musang king", "农业地", "果园", "地皮"]):
        detected_cat = "agricultural"
        detected_type_label = "Agricultural Land"
    elif any(k in clean_text for k in ["factory", "warehouse", "kilang", "gudang", "industrial", "工业", "厂房", "仓库"]):
        detected_cat = "industrial"
        detected_type_label = "Industrial Property"
        
    # Budget extraction
    price_match = re.search(r'(?:rm|myr)?\s*(\d+(?:\.\d+)?)\s*(m|million|k|thousand|000|\b)', clean_text)
    detected_budget = None
    if price_match:
        try:
            num = float(price_match.group(1))
            unit = price_match.group(2).lower()
            if unit in ["m", "million"]:
                detected_budget = num * 1_000_000
            elif unit in ["k", "thousand"]:
                detected_budget = num * 1_000
            elif num >= 10000:
                detected_budget = num
        except (ValueError, TypeError):
            pass

    # Power supply (TNB Amp)
    detected_amp = None
    amp_match = re.search(r'(\d+)\s*(?:amp|ampere|a\b)', clean_text)
    if amp_match:
        try:
            detected_amp = int(amp_match.group(1))
        except (ValueError, TypeError):
            pass

    # Role extraction. A photographed 出租 / FOR RENT is the advert, not the sender's role.
    role_text = re.sub(r"\[photo shows:.*?\]", " ", clean_text, flags=re.DOTALL)
    role_text = re.sub(r"\[customer sent a photo\.?\]", " ", role_text)
    detected_role = "buyer"
    if any(k in role_text for k in ["sell", "selling", "list my", "jual", "出让", "想卖", "放盘"]):
        detected_role = "seller"
    elif any(k in role_text for k in ["rent out", "lease out", "for rent", "bagi sewa", "sewakan", "出租", "放租"]):
        detected_role = "landlord"
    elif any(k in role_text for k in ["rent", "renting", "sewa", "租", "想要租"]):
        detected_role = "tenant"

    # Multi-intent switch detection against existing profile
    prior_active = existing_profile.get("active_inquiry") or {}
    prior_cat = prior_active.get("category")
    is_switch = bool(detected_cat and prior_cat and detected_cat != prior_cat)
    
    # Hybrid opportunity detection (both residential and commercial in context)
    all_categories = set()
    if detected_cat:
        all_categories.add(detected_cat)
    if prior_cat:
        all_categories.add(prior_cat)
    for ret in existing_profile.get("retained_inquiries", []):
        if ret.get("category"):
            all_categories.add(ret["category"])
            
    has_hybrid = ("residential" in all_categories and "commercial" in all_categories) or detected_cat == "hybrid"

    fallback_result = {
        "active_inquiry": {
            "category": detected_cat or prior_cat,
            "property_type_label": detected_type_label or prior_active.get("property_type_label"),
            "location": detected_loc or prior_active.get("location"),
            "budget": detected_budget or (prior_active.get("budget") if not is_switch else None),
            "power_amp": detected_amp or prior_active.get("power_amp"),
            "role": detected_role
        },
        "is_intent_switch": is_switch,
        "hybrid_opportunity": has_hybrid,
        "retained_category": prior_cat if is_switch else None
    }

    # 2. LLM parsing enrichment
    system_prompt = f"""You are an advanced real estate conversational memory engine.
Analyze the customer's latest message and conversation history to track multi-intent criteria and preference evolutions.

Existing Profile: {json.dumps(existing_profile)}
Recent History:
{conversation_history}

Customer Message:
{prompt}

Determine:
1. "active_inquiry": Current 1st priority search criteria ({{"category": "commercial"|"residential"|"agricultural"|"industrial"|"hybrid", "property_type_label": string, "location": string, "budget": float|null, "power_amp": int|null, "role": "buyer"|"seller"|"tenant"|"landlord"}}).
2. "is_intent_switch": Boolean (true if customer evolved or switched property categories).
3. "hybrid_opportunity": Boolean (true if profile contains both commercial and residential interest, making dual-purpose shop-houses / live-work suitable).
4. "retained_category": String or null (previous category that must be retained in memory).

Output strictly valid JSON with these keys."""

    try:
        response = llm_client.chat.completions.create(
            model=LLM_MODEL_NAME,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt}
            ],
            response_format={"type": "json_object"},
            max_tokens=350,
            timeout=15.0
        )
        parsed = _parse_json_from_llm(response.choices[0].message.content)
        if parsed and isinstance(parsed, dict) and parsed.get("active_inquiry"):
            # Ensure deterministic fields are preserved if LLM returned null
            active = parsed.get("active_inquiry", {})
            if not active.get("category") and detected_cat:
                active["category"] = detected_cat
            if not active.get("location") and detected_loc:
                active["location"] = detected_loc
            if not active.get("budget") and detected_budget:
                active["budget"] = detected_budget
            if not active.get("power_amp") and detected_amp:
                active["power_amp"] = detected_amp
            parsed["active_inquiry"] = active
            if has_hybrid:
                parsed["hybrid_opportunity"] = True
            return parsed
    except Exception as e:
        logger.warning(f"LLM multi-intent extraction notice (using deterministic fallback): {e}")

    return fallback_result

def extract_valuer_data(prompt: str, conversation_history: str = "") -> dict:
    """
    Extracts Bank Valuer details from the user's prompt using the LLM.
    Returns a dictionary with 'property_location', 'quoted_bank_value', and 'listed_selling_price'.
    """
    system_prompt = f"""
    You are an intelligent data extractor for real estate operations.
    Analyze the user's latest message and the recent conversation history to extract Bank Valuer details.
    
    Recent Conversation History (Chronological):
    {conversation_history}
    
    Current Message:
    {prompt}
    
    Output strictly as a JSON object with these fields:
    - "property_location": The address or location of the property being valued (string). Output null if not specified.
    - "quoted_bank_value": The bank valuation amount (integer or float). Output null if not specified.
    - "listed_selling_price": The listed selling price on the market (integer or float). Output null if not specified.
    """
    
    try:
        response = llm_client.chat.completions.create(
            model=LLM_MODEL_NAME,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt}
            ],
            response_format={"type": "json_object"},
            max_tokens=300,
            timeout=15.0
        )
        raw_text = response.choices[0].message.content
        parsed = _parse_json_from_llm(raw_text)
        if parsed:
            return {
                "property_location": parsed.get("property_location"),
                "quoted_bank_value": parsed.get("quoted_bank_value"),
                "listed_selling_price": parsed.get("listed_selling_price")
            }
        return {}
    except Exception as e:
        logger.error(f"Failed to extract valuer data: {e}")
        return {}

TOWN_COORDINATES = {
    "bentong": (3.5222, 101.9085),
    "raub": (3.7899, 101.8570),
    "karak": (3.4182, 102.0460),
    "temerloh": (3.4485, 102.4173),
    "mentakab": (3.4854, 102.3484),
    "cheroh": (3.9167, 101.8333),
    "tras": (3.7500, 101.8000),
    "bukit tinggi": (3.3500, 101.8333),
    "janda baik": (3.3167, 101.8833),
    "triang": (3.2500, 102.4167),
    "kuala lipis": (4.1833, 102.0500),
    "lipis": (4.1833, 102.0500),
    "teluk intan": (4.0042, 101.0360),
    "kuantan": (3.8077, 103.3260),
}

def extract_wordpress_property(payload: dict) -> dict:
    """
    Extracts structured property details from the raw WordPress webhook payload using
    deterministic NLP + targeted LLM enrichment.
    Populates all 12 database categories without exceeding vLLM 2048-token limits.
    """
    from app.services.embeddings import generate_property_5_embeddings
    from scripts.scrape_and_ingest_all_properties import extract_all_property_details

    title = payload.get("title", "")
    description = payload.get("description", "")
    categories = payload.get("categories", [])
    status = payload.get("status", "For Sale")
    
    # 1. Deterministic baseline (100% reliable, immune to LLM 400 Bad Request)
    det = extract_all_property_details(title, description, initial_categories=categories, initial_status=status)
    
    extracted_data = {
        "title": title,
        "property_type_sub": det.get("property_type_sub"),
        "property_category": categories or det.get("property_category", ["Agricultural Land"]),
        "asking_price_myr": det.get("asking_price_myr") or 0.0,
        "currency": "MYR",
        "monthly_rental_income_myr": det.get("monthly_rental_income_myr"),
        "price_per_acre_myr": det.get("price_per_acre_myr"),
        "price_per_sqft_myr": det.get("price_per_sqft_myr"),
        "implied_yield_pct": det.get("implied_yield_pct"),
        "land_area_acres": det.get("land_area_acres"),
        "land_area_sqft": det.get("land_area_sqft"),
        "land_area_sqm": det.get("land_area_sqm"),
        "built_up_area_sqft": det.get("built_up_area_sqft"),
        "tenure_type": det.get("tenure_type"),
        "zoning_type": det.get("zoning_type"),
        "title_status": det.get("title_status"),
        "crop_types": det.get("crop_types") or [],
        "tree_count_estimate": det.get("tree_count_estimate"),
        "tree_age_years": det.get("tree_age_years"),
        "harvest_readiness": det.get("harvest_readiness"),
        "topography": det.get("topography"),
        "water_source_types": det.get("water_source_types") or [],
        "has_natural_stream": bool(det.get("has_natural_stream", False)),
        "has_pond": bool(det.get("has_pond", False)),
        "has_piping_system": bool(det.get("has_piping_system", False)),
        "is_flood_free": bool(det.get("is_flood_free", True)),
        "power_supply_amp": det.get("power_supply_amp"),
        "utilities_available": det.get("utilities_available") or [],
        "has_office": bool(det.get("has_office", False)),
        "office_features": det.get("office_features"),
        "road_access_quality": det.get("road_access_quality"),
        "is_fenced": bool(det.get("is_fenced", False)),
        "has_worker_quarters": bool(det.get("has_worker_quarters", False)),
        "is_tenanted": False,
        "lease_start_date": None,
        "lease_end_date": None,
        "current_tenant_use": None,
        "street_address": det.get("street_address"),
        "area": det.get("area"),
        "city": det.get("city") or "Bentong",
        "state": det.get("state") or "Pahang",
        "country": "Malaysia",
        "latitude": None,
        "longitude": None,
        "nearby_landmarks": det.get("nearby_landmarks") or [],
        "suitable_industries": det.get("suitable_industries") or [],
        "key_highlights": [],
        "risk_flags": [],
        "listing_status": status,
        "search_corpus_markdown": f"{title}\n\n{description}",
        "agency_name": "HOME IHC SDN. BHD.",
        "agent_name": det.get("agent_name") or "Irene Leong",
        "agent_phone": det.get("agent_phone") or "+6011-65144931",
        "agent_whatsapp_url": det.get("agent_whatsapp_url") or "https://phgland.wasap.my/",
        "image_urls": payload.get("image_urls", []),
        "floor_plan_url": None,
        "months_to_lease_expiry": None,
        "embedding_location": None,
        "embedding_specs": None,
        "embedding_features": None,
        "embedding_suitability": None,
        "embedding_overview": None,
    }
    
    # 2. Targeted concise LLM Enrichment (~250 prompt tokens + ~250 input tokens = well within 2048 max context)
    system_prompt = """You are a real estate analyst in Malaysia. Extract additional qualitative insights from the property.
Return JSON with:
- "property_type_sub": String (e.g. Durian Land, Commercial Land, Terrace House)
- "suitable_industries": List of strings
- "key_highlights": List of 3 concise bullet strings
- "risk_flags": List of strings
- "nearby_landmarks": List of strings"""

    content = f"Title: {title}\nDescription: {description[:1000]}"
    
    try:
        response = llm_client.chat.completions.create(
            model=LLM_MODEL_NAME,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": content}
            ],
            response_format={"type": "json_object"},
            max_tokens=300,
            timeout=15.0
        )
        raw_text = response.choices[0].message.content
        parsed = _parse_json_from_llm(raw_text)
        
        if parsed and isinstance(parsed, dict):
            if parsed.get("property_type_sub") and not extracted_data["property_type_sub"]:
                extracted_data["property_type_sub"] = parsed["property_type_sub"]
            if parsed.get("key_highlights") and isinstance(parsed["key_highlights"], list):
                extracted_data["key_highlights"] = [str(x) for x in parsed["key_highlights"] if x]
            if parsed.get("risk_flags") and isinstance(parsed["risk_flags"], list):
                extracted_data["risk_flags"] = [str(x) for x in parsed["risk_flags"] if x]
            if parsed.get("nearby_landmarks") and isinstance(parsed["nearby_landmarks"], list):
                extracted_data["nearby_landmarks"] = list(set(extracted_data["nearby_landmarks"] + [str(x) for x in parsed["nearby_landmarks"] if x]))
            if parsed.get("suitable_industries") and isinstance(parsed["suitable_industries"], list):
                extracted_data["suitable_industries"] = list(set(extracted_data["suitable_industries"] + [str(x) for x in parsed["suitable_industries"] if x]))
    except Exception as e:
        logger.warning(f"Optional LLM qualitative enrichment note for '{title[:30]}': {e}")

    # Geocoding approximate lat/lng from town/city
    city_lower = (extracted_data["city"] or "").lower().strip()
    area_lower = (extracted_data["area"] or "").lower().strip()
    for town_key, coords in TOWN_COORDINATES.items():
        if town_key in city_lower or town_key in area_lower:
            extracted_data["latitude"] = coords[0]
            extracted_data["longitude"] = coords[1]
            break

    # Generate 5-aspect vector embeddings
    try:
        embeddings_dict = generate_property_5_embeddings(extracted_data)
        extracted_data.update(embeddings_dict)
    except Exception as emb_err:
        logger.warning(f"Could not generate embeddings for {title}: {emb_err}")
        
    return extracted_data

def classify_intent(text: str, conversation_history: str = "") -> str:
    """
    Phase 2 Router Agent logic. Classifies user into:
    PERSONAL_BUYER, AGENT_BROKER, SELLER, TENANT, LANDLORD, VALUER, GENERAL
    """
    system_prompt = f"""
    You are a Real Estate classification assistant. Read the user's message and determine their category from: 
    PERSONAL_BUYER, AGENT_BROKER, SELLER, TENANT, LANDLORD, VALUER, GENERAL.
    
    Recent Conversation History:
    {conversation_history}
    
    User Message:
    {text}
    
    Output strictly as a JSON object with a single field "category".
    """
    
    try:
        response = llm_client.chat.completions.create(
            model=LLM_MODEL_NAME,
            messages=[
                {"role": "system", "content": system_prompt}
            ],
            response_format={"type": "json_object"},
            max_tokens=100,
            timeout=10.0
        )
        raw_text = response.choices[0].message.content
        parsed = _parse_json_from_llm(raw_text)
        if parsed and parsed.get("category"):
            return parsed.get("category").upper()
        return "GENERAL"
    except Exception as e:
        logger.error(f"Failed to classify intent: {e}")
        return "GENERAL"


def _log_turn_intent(category: str, source: str) -> str:
    """One INFO line per classification. source is llm or fallback. No confidence."""
    logger.info("classify_turn_intent category=%s source=%s", category, source)
    return category


def _sign_photo_category(prompt: str, category: str) -> str:
    """A photographed FOR RENT / FOR SALE board is not the customer offering their own unit."""
    if category != "seller_intake":
        return category
    if "[photo shows:" not in (prompt or "").lower():
        return category
    from app.services.role_contract import is_explicit_seller_statement
    if is_explicit_seller_statement(strip_vision_artifacts(prompt or "")):
        return category
    return "buyer_search"


def classify_turn_intent(
    prompt: str, 
    conversation_history: str = "", 
    has_document: bool = False,
    document_extract: dict = None
) -> str:
    """
    Zero-Keyword Single-Pass Semantic Turn Classifier.
    Accurately classifies the user's active message into:
    - 'seller_intake': User wants to sell/let out/list a property or uploaded a land title/blueprint.
    - 'buyer_search': User wants to buy or rent or is inquiring about available properties.
    - 'unidentified_listing': Customer asking about a specific unidentified advertisement/shop/listing without providing name/link/photo.
    - 'agent_inquiry': Fellow real estate agent / co-broke.
    - 'valuer_inquiry': Bank valuer seeking transaction or listing data.
    - 'general': Greetings, company questions, or general inquiry.
    """
    if has_document or (document_extract and any(document_extract.values())):
        return _log_turn_intent("seller_intake", "fallback")
        
    system_prompt = """You are an expert Real Estate intent and turn classifier for Home IHC Sdn Bhd (Pahang, Malaysia).
Analyze the user's current message and conversational context. Output strictly a JSON object with a single string field "category".

Categories:
1. "seller_intake": User is an owner or representative offering a property for sale, rent out, valuation, or submitting land grants/plans (e.g. "酒楼出售 有兴趣了解吗？", "saya nak jual tanah", "can you help me sell my lot?").
2. "buyer_search": User is seeking properties to buy, invest, or rent (e.g. "do you have durian land in Bentong?", "ada rumah sewa?", "looking for factory").
3. "unidentified_listing": User refers to a specific advertisement, listing, or shoplot without identifying the property name, link, or photo (e.g. "你们那一间店面在哪里？", "那个铺位多少钱？", "is the shop still available?", "how much is the rent for that shop?").
4. "agent_inquiry": Fellow agent or broker seeking co-broking.
5. "valuer_inquiry": Bank valuer asking for transaction comparisons or bank values.
6. "general": General greetings, thank you, or conversational pleasantries.

If the message contains "[Photo shows: ...]", the customer already sent a photo of an advertisement. Do not use unidentified_listing just because the caption is empty. FOR RENT / FOR SALE / 出租 / 招租 / 出售 on that sign is buyer_search unless the customer explicitly says they own the property or want to list it.

Output format:
{"category": "seller_intake" | "buyer_search" | "unidentified_listing" | "agent_inquiry" | "valuer_inquiry" | "general"}"""

    user_content = f"Recent History:\n{conversation_history}\n\nCurrent User Message:\n{prompt}"
    try:
        response = llm_client.chat.completions.create(
            model=LLM_MODEL_NAME,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content}
            ],
            response_format={"type": "json_object"},
            max_tokens=60,
            temperature=0.0,
            timeout=10.0
        )
        parsed = _parse_json_from_llm(response.choices[0].message.content)
        if parsed and parsed.get("category"):
            cat = str(parsed["category"]).lower().strip()
            if cat in ["seller_intake", "buyer_search", "unidentified_listing", "agent_inquiry", "valuer_inquiry", "general"]:
                corrected = _sign_photo_category(prompt, cat)
                source = "llm" if corrected == cat else "fallback"
                return _log_turn_intent(corrected, source)
    except Exception as e:
        logger.warning(f"LLM turn classification fallback triggered: {e}")

    # Deterministic semantic fallback
    p_lower = (prompt or "").lower()

    # A photographed advertisement is a question about that listing. A FOR SALE
    # sign must not become seller_intake when the vision call is all we have.
    if "[photo shows:" in p_lower:
        from app.services.role_contract import is_explicit_seller_statement
        # Ownership has to be in the customer's own words. 出售 / 出租 on the sign is the advert.
        if not is_explicit_seller_statement(strip_vision_artifacts(prompt or "")):
            return _log_turn_intent("buyer_search", "fallback")

    # 1. Unidentified listing inquiry (Conversation 71 pattern)
    if any(k in p_lower for k in [
        "哪一间店面", "哪间店面", "哪里的店面", "那个店面", "那间店面", "那一间店面", "那一间店", "那间店", "那一间",
        "那个铺位", "那间铺", "多少钱一个月", "一个月多少钱", "店面在哪里", "店在哪里", "在什么位置", "哪里的店",
        "where is the shop", "where is that shop", "which shop", "how much is the shop", "how much for that shop", "that shop",
        "kedai yang mana", "kedai kat mana", "berapa sewa kedai itu", "is that shop still available", "kedai itu", "kedai tu"
    ]):
        return _log_turn_intent("unidentified_listing", "fallback")

    # 2. Seller intake. Keyword scan uses the customer's own words so a sign's 出售
    # cannot become seller_intake after the photo short-circuit above.
    seller_text = strip_vision_artifacts(prompt or "")
    from app.services.role_contract import is_explicit_seller_statement

    if is_explicit_seller_statement(seller_text):
        return _log_turn_intent("seller_intake", "fallback")
    seller_text = seller_text.lower()
    if any(k in seller_text for k in [
        "出售", "想卖", "放盘", "出让", "割爱", "卖地", "卖屋", "酒楼出售", "厂房出售", "店铺出售",
        "jual", "nak jual", "owner nak jual", "tuan tanah", "valuation", "nilai tanah", "let go", "sell my", "sell land", "sell property"
    ]):
        return _log_turn_intent("seller_intake", "fallback")

    # 3. Buyer search
    if any(k in p_lower for k in [
        "buy", "rent", "cari", "sewa", "beli", "nak cari", "looking for", "interested to buy", "ada tanah", "ada rumah", "ada kedai",
        "买", "租", "找", "想买", "想租", "想找", "有地吗", "有房子吗", "有店面吗", "有榴莲园吗", "有卖吗", "卖吗"
    ]):
        return _log_turn_intent("buyer_search", "fallback")

    return _log_turn_intent("general", "fallback")

