import logging
import json
import re
import os
import datetime
import redis
from app.db.models import SessionLocal, Property, Customer
from app.services.llm import (
    llm_client,
    LLM_MODEL_NAME,
    _parse_json_from_llm,
    analyze_advert_text,
    apply_deterministic_sign_criteria,
    classify_turn_intent,
    sign_and_customer_text,
    customer_image_part,
)
from app.services.role_contract import (
    apply_role_evidence,
    hot_lead_qualified,
    is_explicit_buy,
    is_explicit_renter,
    is_explicit_seller_statement,
    is_listing_question,
    is_title_document,
    own_asking_price,
    sanitize_unverified_reply,
    seller_is_earned,
    stated_towns,
    stated_type,
    UNVERIFIED_REPLY_FALLBACK,
)
from app.services.db_services import (
    default_suppression_numbers,
    extract_phone_candidates,
    find_matching_property,
    find_similar_properties,
    reply_quotes_printed_number,
    resolve_sign_contact,
    search_properties,
    suppressed_phone_like,
)
from app.services.system_prompts import (
    detect_customer_language,
    is_explicit_handover_request,
    is_handover_promised,
    get_multilingual_greeting,
    get_multilingual_fallback,
    get_multilingual_premature_questions,
    get_multilingual_out_of_scope_redirect,
    get_multilingual_handover_wrapup,
    get_multilingual_disambiguation_request,
    build_system_prompt,
    IMAGE_TURN_NO_MEDIA_REQUEST,
    OWN_LISTING_PHONE_RULE,
    IRENE_MAIN_PHONE,
    IRENE_DISPLAY_PHONE,
    ADMIN_EMAIL,
    resolve_customer_language,
    strip_vision_artifacts,
)

logger = logging.getLogger(__name__)

# vLLM on this stack is started with a 2048-token context. chars/2.5 is the
# conservative input estimate used after real overflows (a looser divisor
# produced HTTP 400s). The full system prompt is ~7.2k characters, so that
# estimate exceeds the budget and the old floor of 50 completion tokens cut
# seller Turn-1 replies mid-sentence (conversation 233: "...Kuantan and Bentong").
CONTEXT_TOKEN_BUDGET = 2030
MIN_COMPLETION_TOKENS = 400
MAX_COMPLETION_TOKENS = 480
IMAGE_TOKEN_RESERVE = 512
_CHARS_PER_TOKEN = 2.5
_SENTENCE_ENDINGS = (".", "!", "?", "。", "！", "？", "😊", "🤝")

REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
redis_client = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, db=0)


def is_valid_name(name: str) -> bool:
    """Checks if a name string looks like a real person's name rather than a phone number, greeting, or exclamation."""
    if not name or not isinstance(name, str):
        return False
    name_clean = name.strip()
    if len(name_clean) < 2 or len(name_clean) > 50:
        return False
    if re.match(r'^\+?[0-9\s\-]+$', name_clean):
        return False
    if re.search(r'[!?@#$%^&*~+=]{2,}', name_clean):
        return False
    cleaned_alpha = re.sub(r'[^a-zA-Z0-9\u4e00-\u9fff\s]', '', name_clean).strip().lower()
    if not cleaned_alpha:
        return False
    generic = {
        "unknown", "john doe", "whatsapp user", "customer", "lead", "null", "none", "n/a", ".", "user",
        "yes", "no", "ok", "okay", "hi", "hello", "hey", "good", "thanks", "thank you", "admin", "test"
    }
    if cleaned_alpha in generic:
        return False
    return True


def extract_self_introduced_name(text: str) -> str:
    """Extracts explicit self-introductions from customer messages (e.g., 'I am Miss Lee', 'My name is Mr Tan')."""
    if not text or not isinstance(text, str):
        return None
    patterns = [
        r"\b(?:i\s+am|i'm|my\s+name\s+is|this\s+is|saya)\s+((?:miss|mr\.?|mrs\.?|ms\.?|mdm\.?|dr\.?|dato'?|datuk|tan\s+sri|puan|encik|tuan|cik)\s+[a-zA-Z]{2,20}(?:\s+[a-zA-Z]{2,20})?)\b",
        r"\b(?:my\s+name\s+is|nama\s+saya)\s+([A-Z][a-zA-Z]{1,20}(?:\s+[A-Z][a-zA-Z]{1,20}){0,2})\b",
        r"(?:我是|我姓|我叫)\s*([\u4e00-\u9fff]{1,4}(?:先生|小姐|女士|太太|老板|哥|姐)?)",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            candidate = m.group(1).strip()
            candidate = re.split(r'\b(?:talked|spoke|calling|from|looking|want|need|will|here|just|now|who|that|and)\b', candidate, flags=re.IGNORECASE)[0].strip()
            if is_valid_name(candidate) and candidate.lower() not in {"buyer", "seller", "agent", "owner", "tenant", "broker", "interested"}:
                return candidate
    return None


_ASKING_PRICE_PLACEHOLDERS = {
    "property inquiry",
    "to be advised",
    "pahang (to be advised)",
    "not specified",
    "general inquiry",
    "n/a",
    "none",
    "null",
    "unknown",
    "to be discussed in meeting",
}


def _has_real_asking_price(collected_data: dict) -> bool:
    collected = collected_data or {}
    for key in ("asking_price", "seller_asking_price", "expected_rental"):
        value = collected.get(key)
        if value and str(value).strip().lower() not in _ASKING_PRICE_PLACEHOLDERS:
            return True
    return False


def _customer_stated_price(raw_text: str) -> bool:
    """True when this message itself contains a price, not a model-extracted one."""
    text = raw_text or ""
    if re.search(r"\b(?:rm|myr|ringgit)\b", text, re.IGNORECASE):
        return True
    if re.search(r"\b\d[\d,.]*(?:\s*(?:k|juta|million|mil))\b", text, re.IGNORECASE):
        return True
    if re.search(r"\d", text) and re.search(
        r"(?:harga|asking|bajet|budget|售价|叫价|预期售价)", text, re.IGNORECASE
    ):
        return True
    return False


def premature_seller_hot_lead(
    collected_data: dict,
    conversation_history: str = "",
    raw_text: str = "",
    role: str = None,
) -> bool:
    """
    Seller Turn-1 that names land and a town is not a hot lead yet.

    Conversation 233 stayed quiet only because the reply was cut off before
    promises_handover / asked_meeting were generated. A finished reply (PR #8)
    lets those flags through. Location plus property type, without an asking
    price or an explicit request for a human, must not open HOT LEAD.
    """
    collected = collected_data or {}
    role_clean = str(role or collected.get("customer_category") or "").strip().lower()
    if role_clean not in {"seller", "owner", "landlord"}:
        return False
    from app.services.role_contract import grounded_town, grounded_type, own_landlord_rent

    # A landlord who already stated type, location, and expected rent may hand over.
    if role_clean == "landlord":
        if (
            grounded_type(collected, raw_text or "")
            and grounded_town(collected, raw_text or "")
            and (own_landlord_rent(raw_text or "") or collected.get("expected_rent_grounded"))
        ):
            return False
    if is_explicit_handover_request(raw_text or ""):
        return False
    raw_lower = (raw_text or "").lower()
    if any(marker in raw_lower for marker in (
        "安排看房", "预约看房", "睇楼", "tengok rumah", "tengok tanah",
        "arrange viewing", "schedule viewing", "book viewing",
    )):
        return False
    history = conversation_history or ""
    if any(marker in history for marker in ("Assistant:", "AI:", "Agent:")):
        return False
    if _has_real_asking_price(collected) and _customer_stated_price(raw_text):
        return False
    return True


def check_completeness(persona: str, collected_data: dict) -> float:
    """Calculates data completeness ratio for lead scoring."""
    required_keys = {
        "buyer": ["buyer_location", "buyer_property_type", "buyer_budget"],
        "seller": ["location", "property_type", "asking_price"],
        "tenant": ["current_location", "property_type", "budget"],
        "agent": ["company_name", "coverage_area"]
    }
    required = required_keys.get(persona.lower(), ["buyer_location", "buyer_property_type"])
    if not required:
        return 1.0
    placeholders = {"property inquiry", "to be advised", "pahang (to be advised)", "not specified", "general inquiry", "n/a", "none", "null"}
    filled = sum(
        1 for k in required
        if collected_data.get(k) and str(collected_data.get(k)).strip().lower() not in placeholders
    )
    return filled / len(required)


class MultiIntentMemoryTracker:
    """
    Enterprise Conversational Multi-Intent Context & Priority Memory Tracker.
    Manages evolving customer preferences, priority queues, hybrid dual-purpose suggestions,
    and handles complex edge cases like budget contradictions, changing locations, and role switches.
    """

    @staticmethod
    def extract_intent_entities(text: str, existing_role: str = None) -> dict:
        clean = (text or "").lower()
        
        # 1. Categories & property types
        cat = None
        type_label = None
        if any(k in clean for k in ["rumah kedai", "shop-house", "shophouse", "commercial & residential", "live-work", "店屋", "商住"]):
            cat = "hybrid"
            type_label = "Dual-Purpose Shop-House"
        elif any(k in clean for k in ["shop", "shoplot", "shop lot", "retail", "commercial", "office", "kedai", "店面", "铺位", "店", "商铺"]):
            cat = "commercial"
            type_label = "Commercial Shop Lot"
        elif any(k in clean for k in ["house", "terrace", "semi-d", "semi d", "bungalow", "apartment", "condo", "residence", "home", "residential", "排屋", "住宅", "住家", "半独立", "公寓"]):
            cat = "residential"
            type_label = "Residential House"
        elif any(k in clean for k in ["durian", "orchard", "land", "tanah", "kebun", "ladang", "musang king", "农业地", "果园", "地皮", "农地"]):
            cat = "agricultural"
            type_label = "Agricultural Land"
        elif any(k in clean for k in ["factory", "warehouse", "kilang", "gudang", "industrial", "工业", "厂房", "仓库"]):
            cat = "industrial"
            type_label = "Industrial Property"

        # 2. Locations (only extract explicitly mentioned locations, never default to Bentong)
        loc = None
        for town in ["bentong", "raub", "karak", "temerloh", "mentakab", "kuantan", "bukit tinggi", "janda baik", "cheroh", "tras", "lanchang", "maran", "triang", "kota bharu", "pahang"]:
            if re.search(rf'\b{re.escape(town)}\b', clean):
                loc = town.title()
                break

        # 3. Budget (MYR)
        budget = None
        price_match = re.search(r'(?:rm|myr)\s*(\d+(?:\.\d+)?)\s*(m|million|k|thousand|000|\b)|(\d+(?:\.\d+)?)\s*(m|million|k|thousand)\b', clean)
        if price_match:
            try:
                if price_match.group(1):
                    num = float(price_match.group(1))
                    unit = (price_match.group(2) or "").lower()
                else:
                    num = float(price_match.group(3))
                    unit = (price_match.group(4) or "").lower()
                if unit in ["m", "million"]:
                    budget = num * 1_000_000
                elif unit in ["k", "thousand"]:
                    budget = num * 1_000
                elif num >= 1000:
                    budget = num
            except (ValueError, TypeError):
                pass

        # 4. Power requirements (TNB Amp)
        power_amp = None
        amp_match = re.search(r'(\d+)\s*(?:amp|ampere|a\b)', clean)
        if amp_match:
            try:
                power_amp = int(amp_match.group(1))
            except (ValueError, TypeError):
                pass

        # 5. Role: Only assign role when explicitly indicated or preserve existing_role (never blindly default to buyer).
        # A photographed sign is the advertisement they asked about, not their own role.
        role_text = re.sub(r"\[photo shows:.*?\]", " ", clean, flags=re.DOTALL)
        role = existing_role
        if any(k in role_text for k in ["property agent", "ejen hartanah", "我是中介", "我是经纪", "我是agent", "co-broke", "cobroke"]) or re.search(r'\b(?:i\s+am\s+(?:a\s+)?agent|agent\s*/\s*broker)\b', role_text):
            role = "agent"
        elif any(k in role_text for k in ["sell", "selling", "list my", "jual", "出让", "想卖", "放盘", "委托出售", "property owner", "pemilik hartanah", "我是业主", "我是卖家", "send u the piece of land", "geran"]):
            role = "seller"
        elif any(k in role_text for k in ["rent out", "lease out", "bagi sewa", "sewakan", "出租", "放租", "招租"]):
            role = "landlord"
        elif is_listing_question(role_text):
            role = existing_role
        elif any(k in role_text for k in ["rent", "renting", "sewa", "租", "想要租"]):
            role = "tenant"
        elif any(k in role_text for k in ["buy", "buying", "beli", "cari", "looking for", "personal buyer", "pembeli", "想买", "要买", "我是买家"]):
            role = "buyer"

        # 6. Check for concurrent multi-intent in a single prompt
        is_concurrent = False
        concurrent_inquiries = []
        has_res = any(k in clean for k in ["house", "residential", "semi-d", "terrace", "住家", "排屋"])
        has_com = any(k in clean for k in ["shop", "shoplot", "commercial", "office", "店面", "铺位"])
        has_land = any(k in clean for k in ["durian", "orchard", "land", "tanah", "农业地"])
        
        types_detected = []
        if has_res: types_detected.append(("residential", "Residential House"))
        if has_com: types_detected.append(("commercial", "Commercial Shop Lot"))
        if has_land: types_detected.append(("agricultural", "Agricultural Land"))

        if len(types_detected) > 1:
            is_concurrent = True
            for c_cat, c_label in types_detected:
                concurrent_inquiries.append({
                    "category": c_cat,
                    "property_type_label": c_label,
                    "location": loc,
                    "budget": budget,
                    "power_amp": power_amp,
                    "role": role
                })

        return {
            "category": cat,
            "property_type_label": type_label,
            "location": loc,
            "budget": budget,
            "power_amp": power_amp,
            "role": role,
            "is_concurrent": is_concurrent,
            "concurrent_inquiries": concurrent_inquiries
        }

    @classmethod
    def update_session_memory(cls, session: dict, text: str, conversation_history: str = "") -> dict:
        """
        Updates session and returns structured multi-intent memory context.
        Enforces:
        - Priority 1: Active inquiry takes first priority in search and response.
        - Previous inquiries retained in customer profile memory.
        - Intelligent hybrid opportunity detection (dual-purpose properties).
        - Edge cases: Budget contradiction separation, location switching, role switches.
        """
        now_iso = datetime.datetime.utcnow().isoformat()
        req_profile = session.setdefault("requirements_profile", {})
        intent_progression = session.setdefault("intent_progression", [])
        
        active_inq = req_profile.get("active_inquiry") or {}
        retained_inqs = req_profile.get("retained_inquiries") or []
        
        # Derive existing role to preserve context across turns
        current_existing_role = (
            session.get("collected_data", {}).get("customer_category")
            or (session.get("current_agent", "").lower() if session.get("current_agent") in ["SELLER", "BUYER", "AGENT", "TENANT"] else None)
            or active_inq.get("role")
        )
        extracted = cls.extract_intent_entities(text, existing_role=current_existing_role)
        new_cat = extracted.get("category")
        new_label = extracted.get("property_type_label")
        new_loc = extracted.get("location")
        new_budget = extracted.get("budget")
        new_amp = extracted.get("power_amp")
        new_role = extracted.get("role") or current_existing_role
        
        # 1. Handle Concurrent Multi-Intent Search
        if extracted.get("is_concurrent") and extracted.get("concurrent_inquiries"):
            inqs = extracted["concurrent_inquiries"]
            primary_inq = inqs[0]
            secondary_inqs = inqs[1:]
            
            # Archive old active inquiry if different
            if active_inq and active_inq.get("category") not in [i["category"] for i in inqs]:
                retained_inqs.append(active_inq)
                
            active_inq = {
                "category": primary_inq["category"],
                "property_type_label": primary_inq["property_type_label"],
                "location": primary_inq["location"] or active_inq.get("location"),
                "budget": primary_inq["budget"] or active_inq.get("budget"),
                "budget_formatted": f"RM {int(primary_inq['budget']):,}" if primary_inq["budget"] else "To be advised",
                "power_amp": primary_inq["power_amp"] or active_inq.get("power_amp"),
                "role": primary_inq["role"] or current_existing_role,
                "updated_at": now_iso
            }
            for sec in secondary_inqs:
                retained_inqs.append({
                    "category": sec["category"],
                    "property_type_label": sec["property_type_label"],
                    "location": sec["location"] or active_inq.get("location"),
                    "budget": sec["budget"],
                    "budget_formatted": f"RM {int(sec['budget']):,}" if sec["budget"] else "To be advised",
                    "power_amp": sec["power_amp"],
                    "role": sec["role"] or current_existing_role,
                    "updated_at": now_iso
                })
                
            intent_progression.append({
                "timestamp": now_iso,
                "event_type": "concurrent_search",
                "title": "Multiple Concurrent Inquiries Registered",
                "description": f"Customer initiated concurrent search for {active_inq['property_type_label']} (1st Priority) and {', '.join([s['property_type_label'] for s in secondary_inqs])} (Secondary Memory).",
                "active_priority": f"{active_inq['property_type_label']} ({active_inq.get('location') or 'Unspecified'})",
                "retained_context": ", ".join([s['property_type_label'] for s in secondary_inqs]),
                "hybrid_opportunity": any(s['category'] in ['commercial', 'residential'] for s in secondary_inqs) and active_inq['category'] in ['commercial', 'residential']
            })
            
        # 2. Handle Intent Switch / Category Evolution
        elif new_cat and active_inq.get("category") and new_cat != active_inq.get("category"):
            old_inq = dict(active_inq)
            # Retain old active inquiry in memory (preventing data loss)
            retained_inqs.append(old_inq)
            
            # Formulate new active inquiry (1st Priority)
            # Budget Contradiction Handling: Keep separate budget for new category, do not inherit old budget
            active_budget = new_budget
            active_budget_fmt = f"RM {int(active_budget):,}" if active_budget else "To be advised"
            
            active_inq = {
                "category": new_cat,
                "property_type_label": new_label or new_cat.title(),
                "location": new_loc or old_inq.get("location"),
                "budget": active_budget,
                "budget_formatted": active_budget_fmt,
                "power_amp": new_amp or old_inq.get("power_amp"),
                "role": new_role,
                "updated_at": now_iso
            }
            
            # Check for hybrid opportunity
            hybrid_opp = (
                (new_cat == "residential" and any(r.get("category") == "commercial" for r in retained_inqs + [old_inq])) or
                (new_cat == "commercial" and any(r.get("category") == "residential" for r in retained_inqs + [old_inq])) or
                new_cat == "hybrid"
            )
            
            intent_progression.append({
                "timestamp": now_iso,
                "event_type": "intent_switch",
                "title": f"Intent Shift: {old_inq.get('property_type_label', 'Inquiry')} → {active_inq['property_type_label']}",
                "description": (
                    f"Customer shifted focus to {active_inq['property_type_label']} in {active_inq.get('location') or 'Unspecified'} (Budget: {active_budget_fmt}). "
                    f"Prior inquiry for {old_inq.get('property_type_label')} in {old_inq.get('location') or 'Unspecified'} (Budget: {old_inq.get('budget_formatted', 'N/A')}) retained in memory."
                ),
                "active_priority": f"{active_inq['property_type_label']} ({active_inq.get('location') or 'Unspecified'})",
                "retained_context": f"{old_inq.get('property_type_label')} ({old_inq.get('location') or 'Unspecified'})",
                "hybrid_opportunity": hybrid_opp
            })
            
        # 3. Handle Role Switch (e.g. Buyer to Seller / Landlord)
        elif new_role in ["seller", "landlord"] and active_inq.get("role") == "buyer":
            retained_inqs.append(dict(active_inq))
            active_inq["role"] = new_role
            if new_cat:
                active_inq["category"] = new_cat
                active_inq["property_type_label"] = new_label or new_cat.title()
            if new_loc:
                active_inq["location"] = new_loc
            if new_budget:
                active_inq["budget"] = new_budget
                active_inq["budget_formatted"] = f"RM {int(new_budget):,}"
            active_inq["updated_at"] = now_iso
            
            intent_progression.append({
                "timestamp": now_iso,
                "event_type": "role_switch",
                "title": f"Role Expansion: Buyer → {new_role.title()}",
                "description": f"Customer expanded engagement as a {new_role.title()} to list/rent property. Prior buyer requirements preserved.",
                "active_priority": f"{new_role.title()} ({active_inq.get('property_type_label', 'Property')})",
                "retained_context": "Buyer Portfolio",
                "hybrid_opportunity": False
            })
            
        # 4. Refinement or First Inquiry
        else:
            if not active_inq:
                active_inq = {
                    "category": new_cat,
                    "property_type_label": new_label,
                    "location": new_loc,
                    "budget": new_budget,
                    "budget_formatted": f"RM {int(new_budget):,}" if new_budget else None,
                    "power_amp": new_amp,
                    "role": new_role,
                    "updated_at": now_iso
                }
                if new_cat or new_loc or new_budget:
                    intent_progression.append({
                        "timestamp": now_iso,
                        "event_type": "initial_inquiry",
                        "title": f"Initial Inquiry: {active_inq.get('property_type_label') or 'General'}",
                        "description": f"Customer initiated inquiry for {active_inq.get('property_type_label') or 'property'} in {active_inq.get('location') or 'Unspecified'}.",
                        "active_priority": f"{active_inq.get('property_type_label') or 'Inquiry'} ({active_inq.get('location') or 'Unspecified'})",
                        "retained_context": None,
                        "hybrid_opportunity": False
                    })
            else:
                # Update with refinement if specified
                if new_loc:
                    active_inq["location"] = new_loc
                if new_budget:
                    active_inq["budget"] = new_budget
                    active_inq["budget_formatted"] = f"RM {int(new_budget):,}"
                if new_amp:
                    active_inq["power_amp"] = new_amp
                if new_label and not active_inq.get("property_type_label"):
                    active_inq["property_type_label"] = new_label
                if new_cat and not active_inq.get("category"):
                    active_inq["category"] = new_cat
                if new_role and not active_inq.get("role"):
                    active_inq["role"] = new_role
                active_inq["updated_at"] = now_iso

        # Calculate Hybrid Opportunity (Dual-purpose shop-house)
        categories_in_profile = {active_inq.get("category")} | {r.get("category") for r in retained_inqs}
        has_hybrid_potential = ("residential" in categories_in_profile and "commercial" in categories_in_profile) or (active_inq.get("category") == "hybrid")

        # Compile Aggregated Requirements Profile
        target_locations = list(dict.fromkeys(filter(None, [active_inq.get("location")] + [r.get("location") for r in retained_inqs])))
        preferred_types = list(dict.fromkeys(filter(None, [active_inq.get("property_type_label")] + [r.get("property_type_label") for r in retained_inqs])))
        
        # Formatted Budget Breakdown (Resolving Contradictions)
        budget_parts = []
        if active_inq.get("budget"):
            budget_parts.append(f"{active_inq.get('budget_formatted')} ({active_inq.get('property_type_label')})")
        for r in retained_inqs:
            if r.get("budget"):
                budget_parts.append(f"{r.get('budget_formatted')} ({r.get('property_type_label')})")
        formatted_budget_str = " | ".join(budget_parts) if budget_parts else (active_inq.get("budget_formatted") or "To be advised")
        
        # Power supply
        power_str = f"⚡ {active_inq.get('power_amp')} Amp (3-Phase)" if active_inq.get("power_amp") else "Standard Residential / Commercial"
        
        req_profile["active_inquiry"] = active_inq
        req_profile["retained_inquiries"] = retained_inqs
        req_profile["target_locations"] = target_locations
        req_profile["preferred_property_types"] = preferred_types
        req_profile["target_budget_myr"] = active_inq.get("budget")
        req_profile["target_budget_formatted"] = formatted_budget_str
        req_profile["power_requirements_amp"] = power_str
        req_profile["hybrid_opportunity"] = has_hybrid_potential
        
        session["requirements_profile"] = req_profile
        session["intent_progression"] = intent_progression
        
        # Map criteria for primary and hybrid searches
        primary_criteria = {
            "location": active_inq.get("location"),
            "property_type": active_inq.get("property_type_label") or active_inq.get("property_type") or active_inq.get("category"),
            "category": active_inq.get("category"),
            "max_price": active_inq.get("budget"),
            "min_power_amp": active_inq.get("power_amp")
        }
        hybrid_criteria = {
            "location": active_inq.get("location") or "Bentong",
            "is_hybrid": True
        } if has_hybrid_potential else None

        return {
            "active_inquiry": active_inq,
            "retained_inquiries": retained_inqs,
            "hybrid_opportunity": has_hybrid_potential,
            "has_multi_intent": bool(retained_inqs),
            "primary_criteria": primary_criteria,
            "hybrid_criteria": hybrid_criteria,
            "requirements_profile": req_profile,
            "intent_progression": intent_progression
        }

    @staticmethod
    def persist_customer_memory(phone_number: str, session: dict):
        """Persists multi-intent profile, progression timeline, and properties into Customer table."""
        if not phone_number:
            return
        try:
            db = SessionLocal()
            try:
                cust = db.query(Customer).filter(Customer.id == phone_number).first()
                if cust:
                    from app.services.customer_classification import enforce_classification_lock
                    enforce_classification_lock(session)
                    locked = str(session.get("persona_locked") or "").strip().lower()
                    if locked in {"buyer", "seller", "landlord", "tenant", "agent", "renter"}:
                        from app.services.role_contract import category_evidence

                        evidence = category_evidence(strip_vision_artifacts(session.get("last_customer_text") or ""))
                        kept = "tenant" if locked in {"tenant", "renter"} else locked
                        if not evidence or evidence == kept:
                            collected = session.setdefault("collected_data", {})
                            collected["customer_category"] = kept
                            session["current_agent"] = "RENTER" if kept == "tenant" else kept.upper()
                    meta = dict(cust.metadata_json or {})
                    meta["requirements_profile"] = session.get("requirements_profile")
                    meta["intent_progression"] = session.get("intent_progression")
                    meta["presented_properties"] = session.get("presented_properties")
                    meta["shortlisted_properties"] = session.get("shortlisted_properties")
                    if session.get("seller_track"):
                        meta["seller_track"] = session.get("seller_track")
                    if session.get("buyer_track"):
                        meta["buyer_track"] = session.get("buyer_track")
                    if session.get("intake_properties"):
                        meta["intake_properties"] = session.get("intake_properties")
                    if session.get("viewing_acknowledgement"):
                        meta["viewing_acknowledgement"] = session.get("viewing_acknowledgement")
                    if session.get("current_agent"):
                        meta["intent_category"] = session.get("current_agent").lower()
                    if session.get("lead_temp"):
                        meta["intention_tag"] = session.get("lead_temp")
                    if session.get("previous_role"):
                        meta["previous_role"] = session.get("previous_role")
                        meta["previous_role_at"] = session.get("previous_role_at")
                        meta["previous_role_source"] = session.get("previous_role_source")
                    if session.get("role_override"):
                        meta["customer_category"] = meta.get("intent_category")
                        meta["locked_intent"] = meta.get("intent_category")
                        meta["locked_category"] = meta.get("intent_category")
                        meta["classification_source"] = "live"
                        meta["classification_locked"] = True
                    elif session.get("role_override_queued"):
                        meta["role_override_queued"] = session.get("role_override_queued")
                    cust.metadata_json = meta
                    db.commit()
            finally:
                db.close()
        except Exception as e:
            logger.warning(f"Failed to persist customer memory for {phone_number}: {e}")


def parse_viewing_schedule_datetime(text: str) -> datetime.datetime:
    """
    Parses natural language date/time references into a concrete upcoming datetime.
    Supports English, Malay, and Chinese date/time phrases with standard business hours fallback.
    """
    now = datetime.datetime.now()
    text_lower = (text or "").lower()
    target_dt = now + datetime.timedelta(days=1)
    
    # 1. Day offsets
    if any(w in text_lower for w in ["tomorrow", "esok", "besok", "明天"]):
        target_dt = now + datetime.timedelta(days=1)
    elif any(w in text_lower for w in ["day after tomorrow", "lusa", "后天"]):
        target_dt = now + datetime.timedelta(days=2)
    elif any(w in text_lower for w in ["saturday", "sabtu", "周六", "星期六"]):
        days_ahead = (5 - now.weekday()) % 7
        if days_ahead == 0: days_ahead = 7
        target_dt = now + datetime.timedelta(days=days_ahead)
    elif any(w in text_lower for w in ["sunday", "ahad", "周日", "星期日", "礼拜天"]):
        days_ahead = (6 - now.weekday()) % 7
        if days_ahead == 0: days_ahead = 7
        target_dt = now + datetime.timedelta(days=days_ahead)
    elif any(w in text_lower for w in ["monday", "isnin", "周一", "星期一"]):
        days_ahead = (0 - now.weekday()) % 7
        if days_ahead == 0: days_ahead = 7
        target_dt = now + datetime.timedelta(days=days_ahead)
    elif any(w in text_lower for w in ["tuesday", "selasa", "周二", "星期二"]):
        days_ahead = (1 - now.weekday()) % 7
        if days_ahead == 0: days_ahead = 7
        target_dt = now + datetime.timedelta(days=days_ahead)
    elif any(w in text_lower for w in ["wednesday", "rabu", "周三", "星期三"]):
        days_ahead = (2 - now.weekday()) % 7
        if days_ahead == 0: days_ahead = 7
        target_dt = now + datetime.timedelta(days=days_ahead)
    elif any(w in text_lower for w in ["thursday", "khamis", "周四", "星期四"]):
        days_ahead = (3 - now.weekday()) % 7
        if days_ahead == 0: days_ahead = 7
        target_dt = now + datetime.timedelta(days=days_ahead)
    elif any(w in text_lower for w in ["friday", "jumaat", "周五", "星期五"]):
        days_ahead = (4 - now.weekday()) % 7
        if days_ahead == 0: days_ahead = 7
        target_dt = now + datetime.timedelta(days=days_ahead)

    # 2. Time parsing (default 10:00 AM)
    hour = 10
    minute = 0
    time_match = re.search(r'(\d{1,2})(?::(\d{2}))?\s*(am|pm|pagi|petang|malam|ptg)?', text_lower)
    if time_match:
        parsed_h = int(time_match.group(1))
        parsed_m = int(time_match.group(2)) if time_match.group(2) else 0
        ampm = (time_match.group(3) or "").lower()
        if ampm in ["pm", "petang", "malam", "ptg"] and parsed_h < 12:
            parsed_h += 12
        elif ampm in ["am", "pagi"] and parsed_h == 12:
            parsed_h = 0
        if 8 <= parsed_h <= 19:
            hour = parsed_h
            minute = parsed_m
    elif any(w in text_lower for w in ["afternoon", "petang", "下午"]):
        hour = 14
    elif any(w in text_lower for w in ["morning", "pagi", "上午", "早上"]):
        hour = 10

    return target_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)


_PHOTO_REQUEST_NOTE = re.compile(
    r"call the number|call this number|call that number|"
    r"whatsapp (?:the |this |that )?number|"
    r"number on the (?:sign|photo|banner)|"
    r"hubungi nombor|telefon(?:kan)? nombor|"
    r"打电话|致电|这个号码",
    re.IGNORECASE,
)

from app.services.photo_quality import PHOTO_ACK_HANDOVER as _SIGN_FOLLOWUP

_PHOTO_ALREADY_WITH_TEAM = {
    "zh": "谢谢，我们已经收到您的照片，团队正在查看。",
    "ms": "Terima kasih, kami sudah menerima gambar anda dan pasukan kami sedang melihatnya.",
    "en": "Thanks, we've received your photo and the team is already looking into it.",
}

_LOW_SIGNAL_TOKENS = {
    "hi", "hello", "hey", "hai", "halo", "yo", "hii", "hiii", "there",
    "good", "morning", "afternoon", "evening", "day",
    "selamat", "pagi", "petang", "malam", "tengahari", "sejahtera",
    "ok", "okay", "k", "kk", "noted", "thanks", "thank", "you", "tq", "ty",
    "terima", "kasih", "baik", "okey", "alright",
}
_LOW_SIGNAL_CJK = {
    "你好", "您好", "嗨", "早上好", "早安", "午安", "晚安",
    "谢谢", "謝謝", "好的", "好", "嗯", "哦",
}
_NOT_LOW_SIGNAL = re.compile(
    r"land|house|rent|sale|shop|price|unit|photo|picture|property|available|budget|"
    r"tanah|rumah|sewa|jual|kedai|harga|gambar|papan|"
    r"土地|房子|租金|出售|出租|店|价格|照片|单位|多少|怎么",
    re.IGNORECASE,
)
_PHOTO_STATUS_ASK = re.compile(
    r"\b(?:photo|picture|pic|image|sign|banner|unit)\b|"
    r"gambar|papan|tanda|照片|图片|招牌|这间|这个单位|"
    r"any update|有消息|update",
    re.IGNORECASE,
)
_ONGOING_FALLBACK = {
    "zh": "您好！如果还需要什么，我在这里帮您。",
    "ms": "Hai! Saya di sini jika anda perlukan apa-apa lagi.",
    "en": "Hi! I'm here if you need anything else.",
}

_LEADING_GREETING = re.compile(
    r"^(?:hi|hello|hey|hai|halo|您好|你好)\b(?:\s+\w+){0,3}\s*[!！,，.。:：😊🙂]*\s*",
    re.IGNORECASE,
)
_THANKS_SENTENCE = re.compile(
    r"\bthanks\b|thank you|terima kasih|谢谢",
    re.IGNORECASE,
)
_SEPARATE_SEARCH = re.compile(
    r"\bland\b|\btanah\b|\bhouse\b|\brumah\b|for sale|dijual|出售|bentong|"
    r"\bany\b|\blooking\b|农业|地皮|农地",
    re.IGNORECASE,
)


_SIGN_PROMISE = re.compile(
    r"follow up|get back to you|check and get back|跟进",
    re.IGNORECASE,
)


def photo_followup_allowed(session: dict, conversation_id=None) -> bool:
    """Photo follow-up copy is only for the conversation that started the handover."""
    if not photo_handover_is_active(session):
        return False
    if conversation_id in (None, ""):
        # Callers that do not name a conversation keep the in-conversation follow-up.
        return True
    stored = session.get("photo_handover_conversation_id") if isinstance(session, dict) else None
    return stored not in (None, "") and str(stored) == str(conversation_id)


def photo_handover_is_active(session: dict) -> bool:
    """True while an unmatched-sign handover is still the live state of this chat."""
    if not isinstance(session, dict):
        return False
    if session.get("photo_no_match") or session.get("photo_handover_in_place"):
        return True
    if session.get("handover_requested") == "photo_no_match":
        return True
    if session.get("customer_told_unit_check") and (
        session.get("photo_agent_alerted_at") or session.get("admin_alert_sent_at")
    ):
        return True
    return False


def _turn_has_photo(text: str, images) -> bool:
    lowered = (text or "").lower()
    if images:
        return True
    return "[customer sent a photo.]" in lowered or "[photo shows:" in lowered


def separate_customer_question(own_words: str) -> bool:
    """A question in the same burst that is not only 'is this unit available / how much'."""
    text = re.sub(
        r"^(?:hi|hello|hey|hai|halo)[,!.\s]+",
        "",
        (own_words or "").strip(),
        flags=re.IGNORECASE,
    ).strip()
    if not text:
        return False
    if _sign_question_note("en", text) and not _SEPARATE_SEARCH.search(text):
        return False
    if "?" in text or "？" in text:
        return True
    return bool(_SEPARATE_SEARCH.search(text))


def constrain_listing_addon(text: str) -> str:
    """Keep the land/listing answer. Drop a greeting, a second thank-you, and a photo request."""
    raw = (text or "").strip()
    if not raw:
        return ""
    parts = _SENTENCE_SPLIT.split(raw)
    if len(parts) <= 1:
        parts = re.split(r"(?<=[.!?？！])\s*", raw)
    kept = []
    for part in parts:
        piece = part.strip()
        if not piece:
            continue
        if customer_media_request(piece):
            continue
        if _THANKS_SENTENCE.search(piece) and not _SEPARATE_SEARCH.search(piece):
            continue
        piece = _LEADING_GREETING.sub("", piece).strip()
        piece = re.sub(r"^[😊🙂👋,\s]+", "", piece).strip()
        if not piece:
            continue
        kept.append(piece)
    return " ".join(kept).strip()


def photo_handover_followup_reply(language: str, own_words: str = "") -> str:
    """Warm photo-status line when the customer asks about or resends the photo."""
    language = language or "en"
    ack = _PHOTO_ALREADY_WITH_TEAM.get(language, _PHOTO_ALREADY_WITH_TEAM["en"])
    note = _sign_question_note(language, own_words or "")
    if note:
        return f"{ack} {note}"
    return ack


def is_low_signal_turn(text: str, images=None) -> bool:
    """Greeting, thanks, or other short chatter with no property question."""
    if images:
        return False
    raw = text or ""
    lowered = raw.lower()
    if "[photo shows:" in lowered or "[customer sent a photo" in lowered:
        return False
    own = strip_vision_artifacts(raw).strip()
    if re.search(r"[?？]", own):
        return False
    if _NOT_LOW_SIGNAL.search(own):
        return False
    compact = re.sub(r"[\s!.~,，。！~]+", "", own)
    if compact in _LOW_SIGNAL_CJK:
        return True
    cleaned = re.sub(r"[^\w\s]", " ", own.lower(), flags=re.UNICODE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return bool(own)
    words = cleaned.split()
    return bool(words) and len(words) <= 6 and all(word in _LOW_SIGNAL_TOKENS for word in words)


def customer_asks_about_open_photo(own_words: str) -> bool:
    """True when the customer is asking about the photo or unit already handed over."""
    text = (own_words or "").strip()
    if not text:
        return False
    if _sign_question_note("en", text):
        return True
    return bool(_PHOTO_STATUS_ASK.search(text))


def _friendly_ongoing_reply(
    language: str,
    text: str,
    session: dict,
    conversation_history: str,
    collected_data: dict,
    customer_name: str,
) -> str:
    """Normal Irene reply for chatter that is not about the open photo."""
    try:
        analysis = generate_conversational_response(
            text=text,
            cached_property=(session or {}).get("interested_property"),
            available_properties=[],
            hybrid_properties=[],
            memory_context=(session or {}).get("requirements_profile") or {},
            conversation_history=conversation_history or "",
            collected_data=dict(collected_data or {}),
            customer_name=customer_name,
            customer_language=language or "en",
        )
        reply = ((analysis or {}).get("response") or "").strip()
        if reply:
            return reply
    except Exception:
        logger.warning("Ongoing reply failed during an open photo handover", exc_info=True)
    return _ONGOING_FALLBACK.get(language or "en", _ONGOING_FALLBACK["en"])


def customer_sign_reply(
    language: str,
    own_words: str = "",
    model_reply: str = "",
    listing_reply: str = "",
) -> str:
    """Canned public reply for an unmatched sign photo.

    The model reply is ignored. It must not add a greeting, a second thank-you,
    a price, or a phone number painted on the sign. Availability and rent use
    the canned note. A separate question, such as land for sale, keeps the
    normal listing answer on the same line as the photo acknowledgement.
    """
    del model_reply
    from app.services.canned_lines import line

    base = line("photo.ack_handover", language or "en", _SIGN_FOLLOWUP.get(language or "en", _SIGN_FOLLOWUP["en"]))
    extra = _sign_question_note(language or "en", own_words or "")
    photo = f"{base} {extra}".strip() if extra else base
    if listing_reply and separate_customer_question(own_words):
        addon = constrain_listing_addon(listing_reply)
        if addon:
            return f"{photo} {addon}".strip()
    return photo


_CROP_WORDS = (
    ("durian", ("durian", "榴莲")),
    ("palm", ("palm oil", "kelapa sawit", "sawit", "油棕")),
    ("rubber", ("rubber", "getah", "橡胶")),
    ("agricultural", ("agricultural", "pertanian", "农业")),
    ("residential", ("residential", "house", "rumah", "住宅")),
)
LISTING_SELECTOR_QUESTION = {
    "en": "Which listing interests you, or would you like to arrange a viewing?",
    "ms": "Hartanah yang mana satu menarik minat anda, atau anda mahu atur lawatan?",
    "zh": "您对哪一间房产有兴趣，还是想安排看房？",
}
_LISTING_REPLY = re.compile(
    r"here are matching listings|berikut ialah hartanah yang sepadan|以下是符合的房产|"
    r"i do not have a matching listing|saya belum ada hartanah|暂时没有",
    re.IGNORECASE,
)


def _listing_crop(collected: dict, session: dict) -> str:
    blob = " ".join(
        str(part or "")
        for part in (
            collected.get("property_type"),
            collected.get("buyer_property_type"),
            session.get("last_customer_text"),
        )
    ).lower()
    for crop, words in _CROP_WORDS:
        if any(word in blob for word in words):
            return crop
    return ""


def _rank_listings(listings: list, crop: str) -> list:
    if not crop:
        return list(listings or [])
    words = dict(_CROP_WORDS).get(crop) or (crop,)

    def score(item):
        if not isinstance(item, dict):
            return 0
        blob = " ".join(
            str(item.get(key) or "")
            for key in ("title", "property_type_sub", "property_category")
        ).lower()
        return 1 if any(word in blob for word in words) else 0

    ranked = sorted(list(listings or []), key=score, reverse=True)
    matched = [item for item in ranked if score(item)]
    if matched:
        return matched
    kept = []
    for item in ranked:
        if not isinstance(item, dict):
            continue
        blob = " ".join(
            str(item.get(key) or "")
            for key in ("title", "property_type_sub", "property_category")
        ).lower()
        conflict = any(
            other != crop
            and other not in {"agricultural", "residential"}
            and any(word in blob for word in other_words)
            for other, other_words in _CROP_WORDS
        )
        if not conflict:
            kept.append(item)
    return kept


def _prefer_requested_category(listings: list, requested: str) -> list:
    """Keep agricultural matches ahead of commercial land, and drop commercial when agri matches exist."""
    wanted = str(requested or "").strip().lower()
    if not any(word in wanted for word in ("agri", "durian", "orchard", "农业", "榴莲", "pertanian")):
        return list(listings or [])

    def blob(item):
        return " ".join(
            str(item.get(key) or "")
            for key in ("title", "property_type_sub", "property_category")
        ).lower()

    agri = []
    other = []
    for item in listings or []:
        if not isinstance(item, dict):
            continue
        text = blob(item)
        commercial = "commercial" in text or "商业" in text
        agricultural = any(word in text for word in ("agri", "durian", "orchard", "农业", "榴莲", "pertanian"))
        if agricultural and not commercial:
            agri.append(item)
        elif not commercial:
            other.append(item)
    if agri:
        return agri
    return other or list(listings or [])


_SUBTYPE_MS = (
    ("durian orchard", "Tanah Dusun Durian"),
    ("durian land", "Tanah Durian"),
    ("highland agricultural land", "Tanah Pertanian Tanah Tinggi"),
    ("highland", "Tanah Tinggi"),
    ("agricultural land", "Tanah Pertanian"),
    ("development land", "Tanah Pembangunan"),
    ("residential land", "Tanah Kediaman"),
    ("commercial land", "Tanah Komersial"),
    ("industrial land", "Tanah Perindustrian"),
    ("rubber land", "Tanah Getah"),
    ("terrace house", "Rumah Teres"),
    ("semi-d house", "Rumah Berkembar"),
    ("semi d", "Rumah Berkembar"),
    ("warehouse", "Gudang"),
    ("factory", "Kilang"),
    ("shop", "Kedai"),
    ("residential", "Kediaman"),
    ("commercial", "Komersial"),
    ("industrial", "Perindustrian"),
    ("agricultural", "Tanah Pertanian"),
)
_SUBTYPE_ZH = (
    ("durian orchard", "榴莲园地"),
    ("durian land", "榴莲地"),
    ("highland agricultural land", "高地农业地"),
    ("highland", "高地"),
    ("agricultural land", "农业地"),
    ("development land", "发展地"),
    ("residential land", "住宅地"),
    ("commercial land", "商业地"),
    ("industrial land", "工业地"),
    ("rubber land", "橡胶地"),
    ("terrace house", "排屋"),
    ("semi-d house", "半独立式洋房"),
    ("semi d", "半独立式洋房"),
    ("warehouse", "仓库"),
    ("factory", "工厂"),
    ("shop", "店屋"),
    ("residential", "住宅"),
    ("commercial", "商业"),
    ("industrial", "工业"),
    ("agricultural", "农业地"),
)
_ZH_TOWNS = {
    "bentong": "文冬",
    "karak": "加叻",
    "raub": "劳勿",
    "kuala lumpur": "吉隆坡",
    "temerloh": "淡马鲁",
    "mentakab": "文德甲",
    "kuantan": "关丹",
}


def _generic_subtype(item: dict, language: str) -> str:
    blob = " ".join(
        str(part or "")
        for part in (
            item.get("property_type_sub"),
            item.get("property_type"),
            item.get("property_category"),
            item.get("title"),
        )
    ).lower()
    if language == "ms":
        if any(word in blob for word in ("resort", "peranginan", "度假")):
            return "Tanah Pertanian Peranginan"
        if any(word in blob for word in ("durian", "orchard")):
            return "Tanah Dusun Durian"
        if any(word in blob for word in ("agricultur", "land", "tanah")):
            return "Tanah Pertanian"
        if any(word in blob for word in ("residential", "house", "rumah")):
            return "Kediaman"
        if any(word in blob for word in ("commercial", "shop")):
            return "Komersial"
        if any(word in blob for word in ("industrial", "factory", "warehouse")):
            return "Perindustrian"
        return "Hartanah"
    if any(word in blob for word in ("resort", "peranginan", "度假")):
        return "度假农业地"
    if any(word in blob for word in ("durian", "orchard", "榴莲")):
        return "榴莲园地"
    if any(word in blob for word in ("agricultur", "land", "农业", "地")):
        return "农业地"
    if any(word in blob for word in ("residential", "house", "住宅")):
        return "住宅"
    if any(word in blob for word in ("commercial", "shop", "商业")):
        return "商业"
    if any(word in blob for word in ("industrial", "factory", "工业")):
        return "工业"
    return "房产"


def _localized_subtype(item: dict, language: str) -> str:
    raw = str(item.get("property_type_sub") or "").strip()
    resort_blob = " ".join(str(item.get(key) or "") for key in ("title", "property_type_sub")).lower()
    if language in {"ms", "zh"} and any(word in resort_blob for word in ("resort", "peranginan", "度假")):
        return "Tanah Pertanian Peranginan" if language == "ms" else "度假农业地"
    table = _SUBTYPE_MS if language == "ms" else _SUBTYPE_ZH if language == "zh" else ()
    mapped = raw
    low = raw.lower()
    for needle, label in table:
        if needle in low:
            mapped = label
            break
    if language in {"ms", "zh"} and (not raw or mapped == raw):
        return _generic_subtype(item, language)
    if language == "zh" and re.search(r"[A-Za-z]", mapped or ""):
        return _generic_subtype(item, language)
    return mapped or raw


def _zh_town(town: str) -> str:
    return _ZH_TOWNS.get(str(town or "").strip().lower(), town)


_MARKETING_PHRASES = (
    "Major Price Drop!",
    "Below Market Value!",
    "Below Market!",
    "Price Drop!",
    "Hot Deal!!",
    "Hot Deal!",
    "Urgent Sale!",
    "Must Sell!",
    "New!",
)
_LEADING_TITLE_DECOR = re.compile(
    r"^(?:[\s\U0001F300-\U0001FAFF\u2600-\u27BF])+"
)


def display_listing_title(title: str) -> str:
    """Remove an allow-listed marketing phrase from the start of a displayed title.

    Matching is case-insensitive and only at the start, after optional leading
    emoji or whitespace. Trailing characters and the middle of the title stay.
    The stored listing title is left unchanged.
    """
    original = str(title or "")
    cleaned = original.strip()
    if not cleaned:
        return original
    previous = None
    while cleaned and cleaned != previous:
        previous = cleaned
        cleaned = _LEADING_TITLE_DECOR.sub("", cleaned)
        lowered = cleaned.lower()
        matched = next((phrase for phrase in _MARKETING_PHRASES if lowered.startswith(phrase.lower())), "")
        if not matched:
            break
        cleaned = cleaned[len(matched):].lstrip()
    cleaned = cleaned.strip()
    return cleaned or original.strip()


def _listing_line(item: dict, language: str, town: str) -> str:
    title = display_listing_title(item.get("title") or "")
    acres = item.get("land_area_acres")
    if acres is None:
        acres = item.get("acres")
    price = item.get("asking_price_myr")
    if price is None:
        price = item.get("price")
    kind_ms = _localized_subtype(item, "ms")
    kind_zh = _localized_subtype(item, "zh")
    acre_bit = ""
    area_unit = "acres"
    try:
        acres_value = float(acres) if acres not in (None, "") else 0
    except (TypeError, ValueError):
        acres_value = 0
    if acres_value > 0:
        acre_bit = f"{acres_value:g}"
    else:
        house = bool(re.search(
            r"house|rumah|terrace|semi-d|bungalow|condo|apartment|residence",
            " ".join(str(item.get(key) or "") for key in ("title", "property_type_sub")),
            re.IGNORECASE,
        ))
        sqft = item.get("built_up_area_sqft") or item.get("land_area_sqft")
        try:
            sqft_value = float(sqft) if sqft not in (None, "") else 0
        except (TypeError, ValueError):
            sqft_value = 0
        if house and sqft_value > 0:
            acre_bit = f"{sqft_value:g}"
            area_unit = "sqft"
    listing_town = str(item.get("city") or item.get("area") or "").strip()
    if not listing_town:
        title_towns = stated_towns(item.get("title") or "")
        listing_town = title_towns[0] if title_towns else ""
    if listing_town:
        town = listing_town
    price_bit = ""
    try:
        if price not in (None, "") and float(price) > 0:
            price_bit = f"RM{int(float(price)):,}"
    except (TypeError, ValueError):
        price_bit = ""
    if language == "ms":
        bits = [part for part in (
            f"{kind_ms or 'Hartanah'}",
            (f"{acre_bit} {'kps' if area_unit == 'sqft' else 'ekar'}" if acre_bit else ""),
            f"di {town}" if town else "",
            price_bit,
        ) if part]
        return ", ".join(bits)
    if language == "zh":
        bits = [part for part in (
            f"{_zh_town(town)}" if town else "",
            (f"{acre_bit}{'平方尺' if area_unit == 'sqft' else '英亩'}" if acre_bit else ""),
            kind_zh or "房产",
            price_bit,
        ) if part]
        return "，".join(bits)
    bits = [title or kind or "Listing"]
    if acre_bit:
        bits.append(f"{acre_bit} {area_unit}")
    if town:
        bits.append(town)
    if price_bit:
        bits.append(price_bit)
    return ", ".join(bits)


def _seed_legacy_grounded_towns(session: dict, collected: dict) -> None:
    """A session from before grounded_towns existed keeps the location it already stored."""
    if not isinstance(session, dict) or "grounded_towns" in session:
        return
    stored = str((collected or {}).get("location") or (collected or {}).get("buyer_location") or "").strip()
    if stored and stored.lower() not in {"any", "none", "null"}:
        session["grounded_towns"] = [stored]
    else:
        session["grounded_towns"] = []


def _town_was_stated(town: str, text: str) -> bool:
    raw = str(town or "").strip()
    if not raw:
        return False
    if raw.lower() in str(text or "").lower():
        return True
    return any(raw.lower() == item.lower() for item in stated_towns(text or ""))


def _seed_legacy_persona_lock(session: dict, collected: dict) -> None:
    """A category stored before this turn becomes the persona lock when the lock is missing."""
    if str(session.get("persona_locked") or "").strip():
        return
    lead_fields = session.get("lead_fields") if isinstance(session.get("lead_fields"), dict) else {}
    prior = str(
        (collected or {}).get("customer_category")
        or lead_fields.get("category")
        or lead_fields.get("customer_category")
        or ""
    ).strip().lower()
    if prior not in {"buyer", "seller", "landlord", "tenant", "renter", "agent"}:
        return
    session["persona_locked"] = prior
    if not str((collected or {}).get("customer_category") or "").strip():
        collected["customer_category"] = prior
    session["current_agent"] = "RENTER" if prior in {"tenant", "renter"} else prior.upper()


def _location_is_usable(session: dict, town: str, text: str) -> bool:
    """A stored or customer-stated town may be searched. A town invented this turn may not."""
    raw = str(town or "").strip()
    if not raw:
        return False
    grounded = [str(item) for item in (session.get("grounded_towns") or [])]
    if any(raw.lower() == item.lower() for item in grounded):
        return True
    return _town_was_stated(raw, text)


def _may_store_location(session: dict, collected: dict, new_loc: str, text: str) -> bool:
    """Save a town the customer stated, or keep rewriting the town already stored."""
    raw = str(new_loc or "").strip()
    if not raw:
        return False
    if _town_was_stated(raw, text):
        return True
    existing = str((collected or {}).get("location") or (collected or {}).get("buyer_location") or "").strip()
    return bool(existing) and existing.lower() == raw.lower()


def _deterministic_listing_reply(collected: dict, language: str, session: dict) -> str:
    """Named listings for a known town, then exactly one next intake question."""
    town = str(collected.get("location") or collected.get("buyer_location") or "").strip()
    said = str(session.get("last_customer_text") or "")
    if not _location_is_usable(session, town, said):
        return ""
    crop = _listing_crop(collected, session)
    criteria = {
        "location": town,
        "query_text": session.get("last_customer_text") or "",
        "raw_text": session.get("last_customer_text") or "",
        "transaction": "sale",
        "role": "buyer",
    }
    ptype = collected.get("property_type") or collected.get("buyer_property_type") or crop
    if crop in {"durian", "rubber"}:
        criteria["property_type"] = crop
    elif ptype:
        criteria["property_type"] = ptype
    try:
        listings = search_properties(criteria, limit=8) or []
    except Exception:
        listings = []
    if not listings and crop:
        try:
            listings = search_properties({"location": town, "query_text": crop, "raw_text": session.get("last_customer_text") or ""}, limit=8) or []
        except Exception:
            listings = []
    from app.services.db_services import filter_listings_for_enquiry, filter_listings_to_town

    listings = filter_listings_for_enquiry(listings, criteria)
    listings = filter_listings_to_town(listings, town)
    listings = _rank_listings(listings, crop)
    listings = filter_listings_to_town(listings, town)
    listings = _prefer_requested_category(listings, crop or str(collected.get("property_type") or ""))
    lines = []
    for item in listings[:3]:
        if not isinstance(item, dict):
            continue
        line = _listing_line(item, language, town)
        if line:
            lines.append(line)
    if lines:
        if language == "ms":
            lead = "Berikut ialah hartanah yang sepadan: " + "; ".join(lines) + "."
        elif language == "zh":
            lead = "以下是符合的房产：" + "；".join(lines) + "。"
        else:
            lead = "Here are matching listings: " + "; ".join(lines) + "."
    else:
        if language == "ms":
            lead = f"Saya belum ada hartanah yang sepadan di {town}."
        elif language == "zh":
            lead = f"我这边暂时没有{town}的匹配房产。"
        else:
            lead = f"I do not have a matching listing in {town} yet."
    from app.services.qualification_questions import next_qualification_question

    role = str(collected.get("customer_category") or "buyer")
    key, question = next_qualification_question(
        role,
        collected,
        language or "en",
        last_key=session.get("last_asked_field"),
        advance=False,
    )
    if not question and not (collected.get("budget") or collected.get("buyer_budget") or collected.get("buyer_budget_grounded")):
        question = {"ms": "Berapakah bajet anda?", "zh": "您的预算是多少？"}.get(language or "en", "What is your budget?")
        key = "budget"
    if not question:
        question = LISTING_SELECTOR_QUESTION.get(language or "en", LISTING_SELECTOR_QUESTION["en"])
        key = "listing_choice"
    session["last_asked_field"] = key
    session["qualification_last_key"] = key
    session["qualification_active"] = True
    return f"{lead} {question}".strip()


def listing_reply_for_customer_words(
    own_words: str,
    *,
    session: dict,
    conversation_history: str,
    customer_name: str,
    language: str,
    collected_data: dict,
) -> str:
    """Run the regular land/listing search and reply on the customer's own words."""
    memory = MultiIntentMemoryTracker.update_session_memory(
        session, own_words, conversation_history or ""
    )
    criteria = dict(memory.get("primary_criteria") or {})
    properties = []
    if any(value for value in criteria.values() if value and str(value).lower() not in {"none", "null", ""}):
        try:
            properties = search_properties(criteria, limit=5) or []
        except Exception:
            logger.warning("Listing search failed for a photo-batch question", exc_info=True)
            properties = []
    analysis = generate_conversational_response(
        text=own_words,
        cached_property=None,
        available_properties=properties,
        hybrid_properties=[],
        memory_context=memory,
        conversation_history=conversation_history or "",
        collected_data=dict(collected_data or {}),
        customer_name=customer_name,
        customer_language=language or "en",
        images=[],
    )
    return ((analysis or {}).get("response") or "").strip()


def _sign_question_note(language: str, own_words: str) -> str:
    low = (own_words or "").lower()
    availability = bool(re.search(
        r"available|availability|masih ada|ada lagi|还在|还有吗|空着",
        low,
    ))
    rent = bool(re.search(
        r"how much|per month|monthly|sewa sebulan|sebulan|berapa|租金|一个月|每月",
        low,
    ))
    if language == "zh":
        if availability and rent:
            return "您问这间还在不在，以及每个月租金多少。团队核对后，我会在这里告诉您这两点。我现在还不能报价格。"
        if availability:
            return "您问这间还在不在。团队核对后，我会在这里告诉您。我现在还不能确认。"
        if rent:
            return "您问每个月租金多少。团队核对后，我会在这里告诉您。我现在还不能报价格。"
        return ""
    if language == "ms":
        if availability and rent:
            return "Anda tanya sama ada unit ini masih ada dan berapa sewa sebulan. Saya akan sahkan kedua-duanya di sini selepas pasukan semak. Saya belum ada harga untuk dikongsi."
        if availability:
            return "Anda tanya sama ada unit ini masih ada. Saya akan sahkan di sini selepas pasukan semak."
        if rent:
            return "Anda tanya berapa sewa sebulan. Saya akan sahkan di sini selepas pasukan semak. Saya belum ada harga untuk dikongsi."
        return ""
    if availability and rent:
        return "You asked whether this unit is available and what the monthly rent is. I will confirm both in this chat after the team checks. I do not have a price to share yet."
    if availability:
        return "You asked whether this unit is available. I will confirm that in this chat after the team checks."
    if rent:
        return "You asked about the monthly rent. I will confirm that in this chat after the team checks. I do not have a price to share yet."
    return ""


def _public_sign_reply(text: str, language: str) -> str:
    """Drop a false follow-up promise. Keep any other sentence about the sign."""
    raw = (text or "").strip()
    for canned in _SIGN_FOLLOWUP.values():
        if raw == canned.strip():
            return raw
    parts = _SENTENCE_SPLIT.split(raw) if raw else []
    kept = []
    for part in parts:
        if not part.strip():
            continue
        if _SIGN_PROMISE.search(part) or _PHOTO_REQUEST_NOTE.search(part):
            continue
        kept.append(part.strip())
    cleaned = " ".join(kept).strip()
    if cleaned:
        return cleaned
    return _SIGN_FOLLOWUP.get(language or "en", _SIGN_FOLLOWUP["en"])


def _recognised_sign_photo(raw_text: str, sign_contact: dict) -> bool:
    """A caption-less turn that actually looks like a board, not any photo."""
    advert = analyze_advert_text(raw_text or "")
    if advert.get("rental") or advert.get("sale"):
        return True
    if (sign_contact or {}).get("staff_hit") or (sign_contact or {}).get("phones"):
        return True
    from app.services.db_services import extract_phone_like_runs, is_invalid_length_malaysian_01x

    runs = extract_phone_like_runs(raw_text or "")
    if runs or any(is_invalid_length_malaysian_01x(run) for run in runs):
        return True
    return False


def _is_captionless_photo(text: str, images=None) -> bool:
    raw = text or ""
    lowered = raw.lower()
    has_photo = bool(images) or "[customer sent a photo.]" in lowered or "[photo shows:" in lowered
    if not has_photo:
        return False
    return not strip_vision_artifacts(raw)


def _listing_images(cached_prop: dict, session: dict) -> list:
    prop_images = (cached_prop or {}).get("image_urls") or []
    if not prop_images and cached_prop.get("id"):
        db = SessionLocal()
        try:
            p_record = db.query(Property).filter(Property.id == cached_prop["id"]).first()
            if p_record and p_record.image_urls:
                prop_images = p_record.image_urls
                cached_prop["image_urls"] = prop_images
                session["interested_property"] = cached_prop
        finally:
            db.close()
    return [
        img for img in prop_images
        if isinstance(img, str) and img.startswith("http") and not any(
            ex in img.lower() for ex in ["logo", "icon", "favicon"]
        )
    ][:5]


_PHOTO_LISTING_SOURCES = {"title", "address"}
_BOTH_TRANSACTION = re.compile(
    r"sale\s*(?:and|&|/)\s*rental|"
    r"rental\s*(?:and|&|/)\s*sale|"
    r"for sale\s*(?:and|&|/)\s*(?:for\s*)?rent|"
    r"sale\s*(?:and|&|/)\s*rent|"
    r"rent\s*(?:and|&|/)\s*sale|"
    r"出租出售|出售出租|租售|售租",
    re.IGNORECASE,
)
_RENT_OFFER = re.compile(r"for rent|\brent\b|\brental\b|\bsewa\b|disewa|出租|招租", re.IGNORECASE)
_SALE_OFFER = re.compile(r"for sale|\bsale\b|\bdijual\b|出售", re.IGNORECASE)


def _joined_fields(prop: dict, fields) -> str:
    parts = []
    for field in fields:
        value = (prop or {}).get(field)
        if isinstance(value, (list, tuple)):
            parts.extend(str(item) for item in value if item)
        elif value:
            parts.append(str(value))
    return " ".join(parts)


def _listing_transaction_offers(prop: dict) -> set:
    """Which of sale/rent the listing itself offers.

    Read from the title, status, and transaction text. 'Sale and Rental' offers
    both. A title or status that only says sale does not offer rent.
    """
    blob = _joined_fields(prop, ("title", "status", "listing_status", "transaction"))
    if not blob:
        return set()
    if _BOTH_TRANSACTION.search(blob):
        return {"sale", "rent"}
    offers = set()
    if _RENT_OFFER.search(blob):
        offers.add("rent")
    if _SALE_OFFER.search(blob):
        offers.add("sale")
    return offers


def _category_families(blob: str) -> set:
    lowered = (blob or "").lower()
    if not lowered.strip():
        return set()
    families = set()
    land = bool(re.search(r"\bland\b|\btanah\b|agricultural|agriculture|durian|orchard", lowered))
    if re.search(r"shop|shoplot|kedai|commercial|retail|\boffice\b|店面|铺位", lowered):
        families.add("commercial")
    if re.search(r"factory|warehouse|industrial|kilang", lowered):
        families.add("industrial")
    if land:
        families.add("land")
    residential = bool(re.search(
        r"\bhouse\b|\brumah\b|semi-d|semi d|terrace|bungalow|condo|apartment|\bresidence\b",
        lowered,
    ))
    if "residential" in lowered and not land:
        residential = True
    if residential:
        families.add("residential")
    return families


def _enquiry_category_families(criteria: dict) -> set:
    if not isinstance(criteria, dict):
        return set()
    return _category_families(" ".join([
        str(criteria.get("category") or ""),
        str(criteria.get("property_type") or ""),
    ]))


def _listing_category_families(prop: dict) -> set:
    return _category_families(_joined_fields(
        prop,
        ("title", "property_category", "property_type_sub", "zoning", "category", "property_type"),
    ))


def _wanted_photo_transaction(criteria: dict):
    if not isinstance(criteria, dict):
        return None
    transaction = str(criteria.get("transaction") or "").strip().lower()
    if transaction in {"rent", "sale"}:
        return transaction
    enquiry = str(criteria.get("enquiry") or "").strip().lower()
    if enquiry in {"rental", "rent", "tenant"}:
        return "rent"
    if enquiry == "sale":
        return "sale"
    return None


def _listing_specific_source(prop: dict, text: str) -> str:
    blob = re.sub(r"\s+", " ", (text or "").lower())
    title = re.sub(r"\s+", " ", str((prop or {}).get("title") or "").strip().lower())
    if title and len(title) >= 8 and title in blob:
        return "title"
    for field in ("street_address", "address"):
        address = re.sub(r"\s+", " ", str((prop or {}).get(field) or "").strip().lower())
        if address and len(address) >= 8 and address in blob:
            return "address"
    from app.services.phase0_flags import listing_match_strict_enabled

    if listing_match_strict_enabled():
        return ""
    return "title"


def _captionless_photo_criteria(raw_text: str, supplied: dict = None) -> dict:
    """Sign markers win. A parsed rent/sale or shop category is kept when the sign is silent."""
    base = supplied if isinstance(supplied, dict) else {}
    return apply_deterministic_sign_criteria(base, raw_text)


def _photo_criteria_from_turn(raw_text: str, kwargs: dict) -> dict:
    supplied = {}
    if isinstance(kwargs, dict):
        explicit = kwargs.get("search_criteria")
        if isinstance(explicit, dict):
            supplied = explicit
        else:
            db_context = kwargs.get("db_context")
            data = db_context.get("data") if isinstance(db_context, dict) else None
            if isinstance(data, dict) and isinstance(data.get("search_criteria"), dict):
                supplied = data.get("search_criteria")
    return _captionless_photo_criteria(raw_text, supplied)


def evaluate_captionless_photo_listing(prop: dict, criteria: dict, text: str) -> dict:
    """
    Images on a caption-less photo require one specific listing (its title or
    address is in this turn) that agrees with a known transaction and category.
    Unknown transaction or category does not reject the listing.
    """
    if not prop:
        return {"accept": False, "source": None, "reason": None}
    source = _listing_specific_source(prop, text)
    from app.services.phase0_flags import listing_match_strict_enabled

    if listing_match_strict_enabled() and source not in {"title", "address"}:
        return {"accept": False, "source": None, "reason": "not_specific"}
    wanted = _wanted_photo_transaction(criteria)
    offers = _listing_transaction_offers(prop)
    if wanted and offers and wanted not in offers:
        return {"accept": False, "source": source, "reason": "transaction_mismatch"}
    enquiry_families = _enquiry_category_families(criteria)
    listing_families = _listing_category_families(prop)
    if enquiry_families and listing_families and not (enquiry_families & listing_families):
        return {"accept": False, "source": source, "reason": "category_mismatch"}
    return {"accept": True, "source": source, "reason": None}


def reply_contains_staff_phone(reply: str, extra_numbers=None) -> bool:
    """True when the reply contains Irene, Voon, or another staff/sign number."""
    from app.services.db_services import normalize_phone_variants
    from app.services.system_prompts import VOON_MAIN_PHONE

    tracked = set()
    for number in (IRENE_MAIN_PHONE, VOON_MAIN_PHONE, *(extra_numbers or [])):
        tracked.update(normalize_phone_variants(number or ""))
    digits = "".join(ch for ch in (reply or "") if ch.isdigit())
    for variant in tracked:
        vd = "".join(ch for ch in variant if ch.isdigit())
        if vd and vd in digits:
            return True
    for candidate in extract_phone_candidates(reply or ""):
        if set(normalize_phone_variants(candidate)) & tracked:
            return True
    return False


def guard_own_staff_phone_reply(
    reply: str,
    staff_hit: bool = False,
    listing_matched: bool = False,
    language: str = "en",
    extra_numbers=None,
    captionless: bool = False,
    photo_text: str = "",
) -> str:
    """
    A reply must not send the customer back to a number painted on our own sign.
    With no listing row, say a team member will check that unit in this chat.
    Fuzzy staff matches and invalid-length 01x strings are suppression only.
    """
    text = reply or ""
    if not text:
        return text
    from app.services.phase0_flags import staff_reply_swap_guard_enabled

    staff_numbers = default_suppression_numbers(extra_numbers)
    has_digits = reply_contains_staff_phone(text, extra_numbers)
    fuzzy = suppressed_phone_like(text, staff_numbers)
    printed = captionless and reply_quotes_printed_number(text, photo_text)
    callish = bool(_PHOTO_REQUEST_NOTE.search(text))
    replace = False
    # A real listing match keeps the listing answer. Strip a phone sentence
    # instead of swapping the whole reply for the photo acknowledgement.
    if staff_reply_swap_guard_enabled() and listing_matched:
        replace = False
    elif staff_hit and not listing_matched:
        replace = True
    elif staff_hit and (has_digits or callish) and not (
        staff_reply_swap_guard_enabled() and listing_matched
    ):
        replace = True
    elif has_digits and callish:
        replace = True
    elif captionless and not listing_matched and (fuzzy or (callish and printed)):
        replace = True
    elif captionless and listing_matched and (fuzzy or (callish and (printed or has_digits))):
        kept = []
        for part in _SENTENCE_SPLIT.split(text.strip()):
            if not part.strip():
                continue
            if suppressed_phone_like(part, staff_numbers):
                continue
            if _PHOTO_REQUEST_NOTE.search(part) and (
                reply_quotes_printed_number(part, photo_text) or reply_contains_staff_phone(part, extra_numbers)
            ):
                continue
            kept.append(part.strip())
        text = " ".join(kept).strip()
        if text:
            return text
        replace = True
    if not replace:
        return text
    return _SIGN_FOLLOWUP.get(language, _SIGN_FOLLOWUP["en"])


def signed_customer_line(language: str = "en") -> str:
    """Signed handover line. Malay and Chinese only when the canned-line flag is on."""
    english = "The assigned agent will contact you as soon as possible."
    from app.services.phase0_flags import multilang_canned_enabled

    if not multilang_canned_enabled():
        return english
    if language == "ms":
        return "Ejen yang ditugaskan akan menghubungi anda secepat mungkin."
    if language == "zh":
        return "负责的经纪会尽快联系您。"
    return english


def _simple_post_handover_answer(text: str, language: str, collected: dict, session: dict):
    """Brief factual answer after handover, or None when the agent must take it."""
    raw = (text or "").lower()
    complicated = (
        "negotiat", "runding", "discount", "harga boleh", "pricing advice", "should i offer",
        "legal", "lawyer", "loan", "pinjaman", "mortgage", "guaman",
        "viewing", "schedule", "appointment", "tengok rumah", "lawat",
        "commission", "komisen",
    )
    if any(word in raw for word in complicated):
        return None
    lang = language if language in {"en", "ms", "zh"} else "en"
    if any(word in raw for word in (
        "office hour", "opening hour", "what time", "buka", "waktu pejabat", "营业",
        "pukul", "pejabat", "几点", "幾點", "办公", "辦公", "open",
    )):
        return {
            "en": "The office is open Monday to Friday, 9am to 6pm.",
            "ms": "Pejabat dibuka Isnin hingga Jumaat, 9 pagi hingga 6 petang.",
            "zh": "办公室星期一至星期五，早上9点至傍晚6点开放。",
        }[lang]
    if any(word in raw for word in ("still available", "masih ada", "还在吗", "available")):
        title = ((session or {}).get("interested_property") or {}).get("title")
        if not title:
            return None
        return {
            "en": f"{title} is the listing already discussed.",
            "ms": f"{title} ialah hartanah yang telah dibincangkan.",
            "zh": f"{title}是已经讨论过的房产。",
        }[lang]
    if any(word in raw for word in ("where is", "which area", "location", "kawasan", "lokasi", "在哪里", "地区")):
        place = (collected or {}).get("location") or (collected or {}).get("buyer_location")
        if not place:
            return None
        return {
            "en": f"The area already discussed is {place}.",
            "ms": f"Kawasan yang telah dibincangkan ialah {place}.",
            "zh": f"已经讨论过的地区是{place}。",
        }[lang]
    if any(word in raw for word in ("document", "dokumen", "文件", "what do i need", "apa yang perlu")):
        return {
            "en": "Typically a copy of the IC and proof of income.",
            "ms": "Biasanya salinan IC dan bukti pendapatan.",
            "zh": "通常需要身份证副本和收入证明。",
        }[lang]
    return None


def reassert_locked_persona(session: dict, own_words: str = "") -> None:
    """CRM category, current agent, and later labels follow the locked persona."""
    if not isinstance(session, dict):
        return
    locked = str(session.get("persona_locked") or "").strip().lower()
    if locked == "renter":
        locked = "tenant"
    if locked not in {"buyer", "seller", "landlord", "tenant", "agent"}:
        return
    from app.services.role_contract import category_evidence

    evidence = category_evidence(own_words or "")
    if evidence and evidence != locked:
        return
    collected = session.setdefault("collected_data", {})
    collected["customer_category"] = locked
    session["current_agent"] = "RENTER" if locked == "tenant" else locked.upper()


def _apply_persona(session: dict, collected: dict, category: str) -> None:
    kept = "tenant" if category in {"tenant", "renter"} else category
    session["persona_locked"] = kept
    collected["customer_category"] = kept
    session["current_agent"] = "RENTER" if kept == "tenant" else kept.upper()


def _lock_explicit_persona(session: dict, collected: dict, text: str, explicit_category) -> None:
    """Keep the persona the customer stated. A later classifier label cannot replace it."""
    from app.services.role_contract import category_evidence

    stated = (explicit_category or "").strip().lower()
    if stated == "renter":
        stated = "tenant"
    evidence = category_evidence(text)
    locked = str(session.get("persona_locked") or "").strip().lower()
    if locked == "renter":
        locked = "tenant"
    if locked in {"buyer", "seller", "landlord", "tenant", "agent"}:
        if evidence and evidence != locked:
            from app.services.role_contract import is_explicit_buy

            inferred_buyer = (
                evidence == "buyer"
                and not is_explicit_buy(text)
                and not re.search(r"looking for|searching for|\bcari\b|\bnak\b|\bmahu\b|找|想要|\bbuy\b|\bbeli\b", text or "", re.IGNORECASE)
            )
            if inferred_buyer:
                _apply_persona(session, collected, locked)
                return
            _apply_persona(session, collected, evidence)
            return
        _apply_persona(session, collected, locked)
        return
    chosen = evidence or (stated if stated in {"buyer", "seller", "landlord", "tenant", "agent"} else "")
    if chosen:
        _apply_persona(session, collected, chosen)


def _restore_held_category(session: dict, collected: dict, text: str) -> None:
    """A classifier label must not replace a role the customer already stated."""
    from app.services.role_contract import category_evidence, own_landlord_rent

    prior = str(session.get("_category_before_turn") or "").strip().lower()
    locked = str(session.get("persona_locked") or "").strip().lower()
    if locked in {"buyer", "seller", "landlord", "tenant", "agent", "broker"}:
        prior = locked
    if prior not in {"buyer", "landlord", "tenant", "renter", "agent", "broker", "seller"}:
        return
    evidence = category_evidence(text)
    held = "tenant" if prior in {"tenant", "renter"} else prior
    if evidence and evidence != held:
        return
    kept = "tenant" if prior in {"tenant", "renter"} else prior
    collected["customer_category"] = kept
    session["current_agent"] = "RENTER" if kept == "tenant" else kept.upper()
    if kept == "landlord":
        rent = own_landlord_rent(text)
        if rent:
            collected["expected_rent"] = rent
            collected["expected_rent_grounded"] = True
            collected["expected_rental"] = rent


def _drop_invented_place_and_budget(collected: dict, text: str) -> None:
    """Drop a town or amount the customer did not say."""
    raw = (text or "").lower()
    if re.search(r"anywhere in malaysia|anywhere|seluruh malaysia", raw):
        for key in ("location", "buyer_location", "current_location"):
            value = str(collected.get(key) or "")
            if not value or value.lower() not in raw:
                collected[key] = "any"
        if not collected.get("location"):
            collected["location"] = "any"
    if re.search(r"\bnegotiable\b", raw) and not re.search(r"\brm\s*\d", raw):
        for key in ("budget", "buyer_budget", "rent_budget"):
            value = str(collected.get(key) or "")
            if value and not re.search(r"\d", raw):
                collected.pop(key, None)
        collected["budget"] = "negotiable"


def _record_sign_enquiry(session, collected_data, raw_text, images, sign_contact) -> None:
    """
    A readable FOR RENT sign with no first-person ownership is a tenant enquiry.
    A FOR SALE sign stays a buyer question. Neither becomes a seller.
    """
    advert = analyze_advert_text(raw_text)
    own = strip_vision_artifacts(raw_text or "")
    photo_turn = (
        "[photo shows:" in (raw_text or "").lower()
        or "[customer sent a photo.]" in (raw_text or "").lower()
        or bool(images)
    )
    explicit_owner = is_explicit_seller_statement(own)
    explicit_customer_role = explicit_owner or is_explicit_buy(own) or is_explicit_renter(own)
    earned = seller_is_earned(session, collected_data)
    if (advert["rental"] or advert["sale"]) and photo_turn:
        session["identified_advert"] = True
    if (sign_contact or {}).get("staff_hit") or (sign_contact or {}).get("listing"):
        session["identified_advert"] = True
    if not photo_turn or explicit_customer_role or earned:
        return
    # A photographed sign does not change a category the customer already stated
    # on an earlier turn. A classifier label on this photo turn is not that.
    prior = str(session.get("_category_before_turn") or "").strip().lower()
    if prior in {"buyer", "seller", "owner", "landlord", "agent", "broker", "tenant", "renter"}:
        collected_data["customer_category"] = prior
        session["current_agent"] = prior.upper() if prior != "renter" else "RENTER"
        return
    if advert["rental"]:
        collected_data["customer_category"] = "tenant"
        session["current_agent"] = "RENTER"
        session.setdefault("renter_track", {})["status"] = "active"
        if not earned:
            session.pop("seller_evidence", None)
            collected_data.pop("seller_evidence", None)
    elif advert["sale"]:
        if str(collected_data.get("customer_category") or "").lower() in {"seller", "owner", "landlord"}:
            collected_data["customer_category"] = "buyer"
            session["current_agent"] = "BUYER"


def process_persona_state_machine(phone_number: str, text: str = "", session: dict = None, conversation_history: str = "", contact_name: str = None, raw_text: str = None, images: list = None, **kwargs) -> dict:
    """
    Enterprise-standard Conversational AI Engine for Home IHC.
    Engages naturally, provides on-demand property specs, dispatches native WhatsApp photos,
    suggests similar properties, and prevents premature handovers.
    """
    if session is None:
        session = {}
    actual_text = (text or raw_text or "").strip()
    raw_text = actual_text
    session["last_customer_text"] = raw_text
    collected_data = session.setdefault("collected_data", {})
    _seed_legacy_grounded_towns(session, collected_data)
    said_towns_now = stated_towns(raw_text)
    if said_towns_now:
        grounded = list(session.get("grounded_towns") or [])
        for town_name in said_towns_now:
            if town_name not in grounded:
                grounded.append(town_name)
        session["grounded_towns"] = grounded
    session["_category_before_turn"] = str(
        collected_data.get("customer_category") or session.get("current_agent") or ""
    ).strip().lower()
    _seed_legacy_persona_lock(session, collected_data)

    # Language follows the customer's own words. A CJK vision note must not overwrite it.
    own_words = strip_vision_artifacts(actual_text)
    filler_now = " ".join((own_words or "").split()).lower() in {
        "sure", "ok", "okay", "yes", "ya", "yup",
    }
    history_l = (conversation_history or "").lower()
    photo_offer = bool(re.search(r"\b(?:send|share).{0,20}\b(?:photo|picture|gambar)\b|\bcan i send\b", (own_words or "").lower()))
    if photo_offer or (filler_now and ("photo" in history_l or "picture" in history_l or "gambar" in history_l)):
        session["collected_data"] = collected_data
        if session.get("photo_invite_sent"):
            invite = {
                "en": "Great, please go ahead and send it whenever you're ready.",
                "ms": "Baik, sila hantar apabila anda sudah bersedia.",
                "zh": "好的，您准备好了就可以发过来。",
            }.get(resolve_customer_language(session, actual_text, conversation_history), "Great, please go ahead and send it whenever you're ready.")
        else:
            invite = {
                "en": "Sure, please send the photo here. Once I receive it, I'll check whether it matches one of our listings.",
                "ms": "Baik, sila hantar gambar di sini. Sebaik sahaja saya terima, saya akan semak sama ada ia sepadan dengan salah satu hartanah kami.",
                "zh": "好的，请把照片发到这里。收到后我会核对是否与我们的房源相符。",
            }.get(resolve_customer_language(session, actual_text, conversation_history), "Sure, please send the photo here and I'll check it for you.")
            session["photo_invite_sent"] = True
        return {
            "response": invite,
            "handover": False,
            "images_to_send": [],
            "updated_session": session,
        }
    captionless_photo = _is_captionless_photo(actual_text, images)
    customer_lang = resolve_customer_language(session, actual_text, conversation_history)
    session["language"] = customer_lang

    # 1. Payload Name Hook & Self-Introduction Extraction — populate name if valid
    if collected_data.get("name") and not is_valid_name(str(collected_data.get("name"))):
        collected_data.pop("name", None)
    self_intro_name = extract_self_introduced_name(raw_text)
    if self_intro_name:
        collected_data["name"] = self_intro_name
    elif contact_name and is_valid_name(contact_name) and not collected_data.get("name"):
        collected_data["name"] = contact_name.strip()

    current_user_name = collected_data.get("name") or (contact_name if is_valid_name(contact_name) else None)
    raw_lower = raw_text.strip().lower()

    # 1.5 Post-Handover Concierge Mode:
    # Once handover has been initiated for this conversation, lock intent, state, and temperature.
    # Only reply if the customer is asking for more information or thank the customer for contacting.
    photo_turn_now = _turn_has_photo(actual_text, images)
    if (session.get("handover_completed") or photo_handover_is_active(session)) and not photo_turn_now:
        if photo_followup_allowed(session, kwargs.get("conversation_id")) and customer_asks_about_open_photo(own_words):
            follow_reply = photo_handover_followup_reply(customer_lang, own_words)
            session["customer_told_unit_check"] = True
            session["photo_followup"] = True
            session["post_handover_concierge"] = True
            return {
                "response": follow_reply,
                "handover": False,
                "promises_handover": False,
                "photo_followup": True,
                "post_handover_concierge": True,
                "images_to_send": [],
                "updated_session": session,
            }
        locked_intent = (
            session.get("locked_intent")
            or session.get("current_agent")
            or collected_data.get("customer_category")
            or "BUYER"
        )
        locked_role_lower = str(locked_intent).strip().lower()
        collected_data["customer_category"] = locked_role_lower
        session["current_agent"] = str(locked_intent).strip().upper()
        session["state"] = "HANDED_OVER"
        session["handover"] = False
        session["post_handover_concierge"] = True

        has_question_mark = ("?" in raw_lower or "？" in raw_lower)
        interrogative_pattern = re.compile(
            r"\b(?:what|how|where|when|which|who|why|can\s+you|could\s+you|would\s+you|"
            r"do\s+you|does\s+it|is\s+there|are\s+there|is\s+it|may\s+i|can\s+i|"
            r"tell\s+me|more\s+info|send\s+me|show\s+me|share\s+the|any\s+update|"
            r"berapa|macam\s+mana|bila|boleh\s+tanya|ada\s+tak|apa\s+itu)\b"
        )
        zh_interrogatives = ["什么", "多少", "怎么", "哪里", "请问", "吗", "呢", "几多", "有没有", "可不可以", "能不能"]
        is_asking_for_more_info = (
            has_question_mark
            or bool(interrogative_pattern.search(raw_lower))
            or any(q in raw_lower for q in zh_interrogatives)
        )

        if is_asking_for_more_info:
            # After handover the bot does not continue qualification. A question
            # gets the signed handover line until staff resume the chat.
            # A language switch is acknowledged in the language they asked for.
            if re.search(r"\b(?:continue in english|in english|english please)\b", raw_lower):
                session["language"] = "en"
                session["language_locked"] = "en"
                return {
                    "response": (
                        "We can continue in English. "
                        "The assigned agent will contact you as soon as possible."
                    ),
                    "handover": False,
                    "promises_handover": False,
                    "post_handover_concierge": True,
                    "images_to_send": [],
                    "updated_session": session,
                }
            # Nick, 1 Jan 2027: after handover, a simple factual question gets a
            # brief answer in the customer's language and nothing else.
            # Negotiation, pricing advice, legal or loan specifics, viewing
            # scheduling, and anything that needs the agent get only the signed line.
            # The assignee name and phone stay out of the customer reply.
            answer_lang = customer_lang
            detected = detect_customer_language(raw_text)
            if re.search(r"\b(?:pejabat|buka|runding|pukul|boleh|kurangkan|lawatan|harga)\b", raw_lower):
                detected = "ms"
            if detected in {"ms", "zh"} and not session.get("language_locked"):
                answer_lang = detected
            simple = _simple_post_handover_answer(raw_text, answer_lang, collected_data, session)
            return {
                "response": simple or signed_customer_line(answer_lang),
                "handover": False,
                "promises_handover": False,
                "post_handover_concierge": True,
                "images_to_send": [],
                "updated_session": session,
            }
        else:
            # A later note after handover is not a new greeting, and it never
            # names the assignee. The signed line is the whole customer reply.
            return {
                "response": signed_customer_line(customer_lang),
                "handover": False,
                "promises_handover": False,
                "post_handover_concierge": True,
                "images_to_send": [],
                "updated_session": session
            }

    # Reset legacy non-handover completed state if not locked by handover_completed
    if session.get("state") == "COMPLETED" or session.get("handover"):
        session["state"] = "IN_PROGRESS"
        session["handover"] = False

    # Step 4: Early Out-of-Scope Interception (Job vacancies, non-property queries, personal loans)
    ooc_keywords = [
        "kerja kosong", "jawatan kosong", "job vacancy", "job offer", "hiring", "apply job",
        "招聘", "找工作", "招人吗", "请人", "应聘", "cleaning service", "car wash", "personal loan",
        "pinjaman wang", "insurance agent", "internship", "part time job", "兼职"
    ]
    if any(kw in raw_lower for kw in ooc_keywords):
        session["state"] = "COMPLETED"
        session["handover"] = True
        session["is_out_of_context"] = True
        session["current_agent"] = "OUT_OF_SCOPE"
        ooc_resp = get_multilingual_out_of_scope_redirect(customer_lang, current_user_name)
        MultiIntentMemoryTracker.persist_customer_memory(phone_number, session)
        return {
            "response": ooc_resp,
            "handover": True,
            "intent": "OUT_OF_SCOPE",
            "assignee_phone": IRENE_MAIN_PHONE,
            "images_to_send": [],
            "updated_session": session
        }

    # An open photo handover does not swallow later chatter. Photo status is
    # only for a question about that photo or a resend. A greeting or a new
    # question gets a normal reply and must not open a second lead.
    photo_handover_was_active = photo_handover_is_active(session)
    if photo_handover_was_active and not _turn_has_photo(actual_text, images):
        if photo_followup_allowed(session, kwargs.get("conversation_id")) and customer_asks_about_open_photo(own_words):
            follow_reply = photo_handover_followup_reply(customer_lang, own_words)
            session["customer_told_unit_check"] = True
            session["photo_followup"] = True
            MultiIntentMemoryTracker.persist_customer_memory(phone_number, session)
            return {
                "response": follow_reply,
                "handover": False,
                "handover_reason": None,
                "promises_handover": False,
                "photo_followup": True,
                "images_to_send": [],
                "updated_session": session,
            }
        if is_low_signal_turn(own_words):
            session["photo_followup"] = True
            session["low_signal_turn"] = True
            reply = _friendly_ongoing_reply(
                customer_lang,
                own_words or actual_text,
                session,
                conversation_history,
                collected_data,
                current_user_name,
            )
            MultiIntentMemoryTracker.persist_customer_memory(phone_number, session)
            return {
                "response": reply,
                "handover": False,
                "handover_reason": None,
                "promises_handover": False,
                "photo_followup": True,
                "low_signal_turn": True,
                "images_to_send": [],
                "updated_session": session,
            }
        session["_hold_photo_handover"] = True

    # 2. Dynamic Semantic Turn Classification & Step 1 / 2 Category Selection Detection BEFORE Property Matching
    title_document = is_title_document(session.get("latest_document_extract"))
    # The queue processor already classified this turn. Reuse that result unless
    # role evidence on the customer's own words disagrees with it.
    supplied_intent = kwargs.get("turn_intent")
    reevaluate_intent = False
    if isinstance(supplied_intent, str) and supplied_intent:
        if is_explicit_seller_statement(own_words) and supplied_intent != "seller_intake":
            reevaluate_intent = True
        elif title_document and supplied_intent != "seller_intake":
            reevaluate_intent = True
    if isinstance(supplied_intent, str) and supplied_intent and not reevaluate_intent:
        turn_intent = supplied_intent
    else:
        # A storefront photo is not a title document and must not force seller_intake.
        turn_intent = classify_turn_intent(
            prompt=raw_text,
            conversation_history=conversation_history,
            has_document=title_document,
            document_extract=session.get("latest_document_extract") if title_document else None,
        )
    if "[photo shows:" in raw_text.lower() and turn_intent == "seller_intake":
        if not is_explicit_seller_statement(own_words):
            turn_intent = "buyer_search"
    session["turn_intent"] = turn_intent

    # Manage Persistent Dual-Track State Machine
    seller_track = session.setdefault("seller_track", {})
    buyer_track = session.setdefault("buyer_track", {})

    is_existing_seller = (
        seller_track.get("status") == "active"
        or collected_data.get("customer_category") == "seller"
        or session.get("current_agent") == "SELLER"
    )

    # Step 1 / 2 Category Selection Detection
    explicit_category = None
    if re.search(r'^(?:1|1\.|1\)|🙋?\s*(?:personal\s+buyer|buyer|pembeli|买家|个人买家))$', raw_lower) or any(
        phrase in raw_lower for phrase in ["personal buyer", "pembeli peribadi", "个人买家", "我是买家", "i am a buyer", "i'm a buyer", "i am buyer", "我想买", "我想在", "nak beli"]
    ):
        explicit_category = "buyer"
    elif re.search(r'^(?:2|2\.|2\)|🤝?\s*(?:property\s+agent|agent|broker|ejen|中介|房产经纪))$', raw_lower) or any(
        phrase in raw_lower for phrase in ["property agent", "agent / broker", "ejen hartanah", "我是中介", "我是agent", "co-broke", "cobroke", "are u agent", "i'm an agent", "i am an agent", "i'm a agent"]
    ):
        explicit_category = "agent"
    elif re.search(r'^(?:3|3\.|3\)|🏡?\s*(?:seller|property\s+owner|owner|penjual|pemilik|卖家|业主))$', raw_lower) or any(
        phrase in raw_lower for phrase in ["property owner", "pemilik hartanah", "我是业主", "我是卖家", "i am owner", "i am seller", "委托出售", "send u the piece of land"]
    ):
        explicit_category = "seller"

    is_seller_or_agent_turn = (
        explicit_category in ["seller", "agent"]
        or turn_intent in ["seller_intake", "agent_inquiry", "agent"]
        or is_existing_seller
        or collected_data.get("customer_category") in ["seller", "agent"]
        or session.get("current_agent") in ["SELLER", "AGENT"]
    )

    # 2.5 Match Specific Property in Database ONLY for Buyer / General turns (never inject inventory into Seller/Agent turns)
    matched_prop = None
    sign_contact = {}
    this_turn_photo_no_match = False
    from app.services.photo_quality import is_business_card_turn

    business_card_turn = is_business_card_turn(raw_text)
    if business_card_turn:
        # A contact card is not a property sign. Do not fuzzy-match a listing
        # from the card, and do not arm the unmatched-sign handover.
        sign_photo_with_text = False
    else:
        if captionless_photo or extract_phone_candidates(raw_text):
            sign_contact = resolve_sign_contact(raw_text)
        sign_photo_with_text = (
            not captionless_photo
            and not is_seller_or_agent_turn
            and (bool(images) or "[photo shows:" in (raw_text or "").lower())
            and _recognised_sign_photo(raw_text, sign_contact)
        )
    session["sign_contact"] = sign_contact
    if (
        not business_card_turn
        and (captionless_photo or sign_photo_with_text)
        and not is_seller_or_agent_turn
    ):
        # This turn only. A session is keyed by phone, so yesterday's Putrajaya
        # listing must not ride along on a caption-less sign photo. A staff
        # number on the sign is not a listing: agent_phone is shared.
        photo_text = sign_and_customer_text(raw_text) or raw_text
        criteria = _photo_criteria_from_turn(raw_text, kwargs)
        titled = find_matching_property(photo_text)
        decision = evaluate_captionless_photo_listing(titled, criteria, photo_text)
        phone_picked_row = bool(sign_contact.get("listing")) or sign_contact.get("source") == "agent_phone"
        if decision["accept"]:
            matched_prop = titled
            session["listing_match_source"] = decision["source"]
            logger.info(
                "caption-less photo listing match source=%s title=%s",
                session.get("listing_match_source"),
                matched_prop.get("title"),
            )
            session["interested_property"] = matched_prop
        else:
            matched_prop = None
            session["listing_match_source"] = None
            if decision["reason"]:
                reject_reason = decision["reason"]
                logger.info("photo match rejected reason=%s", reject_reason)
            elif phone_picked_row:
                reject_reason = "agent_phone_only"
                logger.info("photo match rejected reason=agent_phone_only")
            else:
                reject_reason = "no_candidate"
                logger.info("caption-less photo listing match source=none")
                logger.info("photo match rejected reason=no_candidate")
            photo_was_invited = bool(session.get("photo_invite_sent"))
            if _recognised_sign_photo(raw_text, sign_contact) or (images and photo_was_invited and not business_card_turn):
                this_turn_photo_no_match = True
                session["photo_no_match"] = True
                if kwargs.get("conversation_id") not in (None, ""):
                    session["photo_handover_conversation_id"] = kwargs.get("conversation_id")
                session["photo_reject_reason"] = reject_reason
                logger.info("photo_no_match armed reason=%s", reject_reason)
    elif business_card_turn:
        matched_prop = None
    elif not is_seller_or_agent_turn:
        tenant_turn = str(collected_data.get("customer_category") or "").lower() in {"renter", "tenant"}
        matched_prop = None if tenant_turn else find_matching_property(raw_text)
        if matched_prop:
            session["interested_property"] = matched_prop
            collected_data["property_of_interest"] = matched_prop["title"]
            if not collected_data.get("buyer_property_type"):
                categories = matched_prop.get("property_category") or []
                collected_data["buyer_property_type"] = categories[0] if categories else matched_prop["title"]
            # Listing town and price are not the customer's own location or budget.
            if not collected_data.get("customer_category"):
                collected_data["customer_category"] = "buyer"
            if not collected_data.get("customer_category"):
                collected_data["customer_category"] = "buyer"

    # Detect specific property/lot mentions that are NOT in our database
    _property_entity_detected = False
    _property_entity_text = ""
    if not matched_prop:
        # Check for lot numbers, taman names, addresses, or specific property identifiers
        entity_patterns = [
            r'lot\s+\d+',
            r'mukim\s+\w+',
            r'daerah\s+\w+',
            r'taman\s+\w+',
            r'kampung\s+\w+',
            r'jalan\s+\w+',
            r'no\.?\s*\d+',
        ]
        for pattern in entity_patterns:
            match = re.search(pattern, raw_text, re.IGNORECASE)
            if match:
                _property_entity_detected = True
                _property_entity_text = raw_text.strip()
                break

    # Has any specific property information been provided in this message or session?
    # (Exclude generic role words like 'property', 'properties', 'hartanah' so 'Property agent' triggers Step 2 questions)
    has_msg_property_info = bool(
        matched_prop or _property_entity_detected or session.get("latest_document_extract") or images
        or any(k in raw_lower for k in [
            "bentong", "raub", "karak", "temerloh", "kuantan", "mentakab", "pahang", "kota bharu",
            "tanah", "land", "durian", "rumah", "house", "semi-d", "bungalow", "kedai", "shop", "factory",
            "acre", "ekar", "sqft", "geran", "rm", "budget", "bajet", "price", "harga",
            "condo", "apartment", "residence",
            "房产", "产业", "地皮", "排屋", "店面", "租", "买", "卖", "buy", "sell", "rent"
        ])
    )

    seller_already_earned = (
        session.get("seller_evidence") == "explicit"
        or (
            (seller_track or {}).get("status") == "active"
            and str(collected_data.get("customer_category") or "").lower() in {"seller", "owner"}
        )
    )

    if explicit_category == "seller":
        seller_track["status"] = "active"
        seller_track["last_active"] = datetime.datetime.utcnow().isoformat()
        session["current_agent"] = "SELLER"
        collected_data["customer_category"] = "seller"
        for stale_k in ("buyer_budget", "buyer_property_type", "property_of_interest"):
            collected_data.pop(stale_k, None)
    elif explicit_category == "agent":
        agent_track = session.setdefault("agent_track", {})
        agent_track["status"] = "active"
        agent_track["last_active"] = datetime.datetime.utcnow().isoformat()
        session["current_agent"] = "AGENT"
        collected_data["customer_category"] = "agent"
        for stale_k in ("buyer_budget", "buyer_property_type", "property_of_interest"):
            collected_data.pop(stale_k, None)
    elif explicit_category == "buyer":
        buyer_track["status"] = "active"
        buyer_track["last_active"] = datetime.datetime.utcnow().isoformat()
        session["current_agent"] = "BUYER"
        collected_data["customer_category"] = "buyer"
    elif (
        (turn_intent == "seller_intake" and is_explicit_seller_statement(own_words or raw_text or ""))
        or (is_existing_seller and turn_intent not in ["buyer_search", "agent_inquiry", "agent"])
    ) and str(session.get("persona_locked") or session.get("_category_before_turn") or "") not in {"buyer", "landlord", "tenant", "renter", "agent", "broker"}:
        seller_track["status"] = "active"
        seller_track["last_active"] = datetime.datetime.utcnow().isoformat()
        if session.get("latest_document_extract"):
            intake_list = seller_track.setdefault("intake_properties", [])
            intake_list.append(session.get("latest_document_extract"))
            session["intake_properties"] = intake_list
        session["current_agent"] = "SELLER"
        collected_data["customer_category"] = "seller"
        for stale_k in ("buyer_budget", "buyer_property_type", "property_of_interest"):
            collected_data.pop(stale_k, None)
    elif turn_intent == "buyer_search":
        existing_category = str(collected_data.get("customer_category") or "").lower()
        existing_agent = str(session.get("current_agent") or "").upper()
        keep_renter = existing_category in {"renter", "tenant"} or existing_agent == "RENTER"
        keep_landlord = existing_category == "landlord" or existing_agent == "LANDLORD"
        keep_agent = existing_category in {"agent", "broker"} or existing_agent in {"AGENT", "BROKER"}
        if keep_landlord and not is_explicit_buy(own_words):
            collected_data["customer_category"] = "landlord"
            session["current_agent"] = "LANDLORD"
            session.setdefault("landlord_track", {})["status"] = "active"
        elif keep_agent and not is_explicit_buy(own_words):
            collected_data["customer_category"] = "agent"
            session["current_agent"] = "AGENT"
        elif keep_renter and not is_explicit_buy(own_words):
            collected_data["customer_category"] = "tenant"
            session["current_agent"] = "RENTER"
            session.setdefault("renter_track", {})["status"] = "active"
        else:
            from app.services.role_contract import category_evidence

            buyer_track["status"] = "active"
            buyer_track["last_active"] = datetime.datetime.utcnow().isoformat()
            if category_evidence(own_words or raw_text or "") == "buyer" or explicit_category == "buyer":
                session["current_agent"] = "BUYER"
                collected_data["customer_category"] = "buyer"
            elif str(session.get("current_agent") or "").upper() == "BUYER" and not session.get("persona_locked"):
                session["current_agent"] = "GENERAL"
    elif turn_intent in ["agent_inquiry", "agent"] and re.search(
        r"\b(?:i(?:'m| am) an agent|agency|ren\s*\d+|ejen|broker)\b|中介|经纪",
        str(own_words or raw_text or ""),
        re.IGNORECASE,
    ):
        agent_track = session.setdefault("agent_track", {})
        agent_track["status"] = "active"
        agent_track["last_active"] = datetime.datetime.utcnow().isoformat()
        session["current_agent"] = "AGENT"
        collected_data["customer_category"] = "agent"
        for stale_k in ("buyer_budget", "buyer_property_type", "property_of_interest"):
            collected_data.pop(stale_k, None)

    if seller_already_earned:
        session["seller_evidence"] = "explicit"
        collected_data["seller_evidence"] = "explicit"

    # Customer evidence overrides a classifier label, a photo, and unearned seller state.
    # An explicit menu choice of seller is first-person evidence.
    if explicit_category == "seller":
        raw_text = raw_text if is_explicit_seller_statement(raw_text) else f"I am a seller. {raw_text}"
    apply_role_evidence(session, collected_data, raw_text, session.get("latest_document_extract"))
    _lock_explicit_persona(session, collected_data, own_words, explicit_category)
    locked_now = str(session.get("persona_locked") or "").strip().lower()
    if locked_now in {"buyer", "seller", "landlord", "tenant", "agent"}:
        collected_data["customer_category"] = "tenant" if locked_now == "tenant" else locked_now
        session["current_agent"] = "RENTER" if locked_now == "tenant" else locked_now.upper()
    prior_category = str(session.get("_category_before_turn") or "").strip().lower()
    if prior_category == "renter":
        prior_category = "tenant"
    if (
        prior_category in {"buyer", "seller", "landlord", "tenant", "agent"}
        and str(collected_data.get("customer_category") or "").strip().lower() != prior_category
        and not session.get("persona_locked")
    ):
        # A category stored on an earlier turn stays, even when this turn repeats no role words.
        collected_data["customer_category"] = prior_category
        session["current_agent"] = "RENTER" if prior_category == "tenant" else prior_category.upper()
    if re.search(
        r"\b(?:listing|link|screenshot|saw your|this property|this land)\b|链接|截图",
        own_words or raw_text or "",
        re.IGNORECASE,
    ):
        collected_data["unidentified_listing_ref"] = True
    _restore_held_category(session, collected_data, own_words)
    _drop_invented_place_and_budget(collected_data, own_words or raw_text)
    # Persist every extracted field before the intake selector reads the session.
    session["collected_data"] = collected_data
    try:
        from app.services.session_manager import SessionManager

        SessionManager.save_session(phone_number, session)
    except Exception:
        pass

    # One intake question per turn. Starts when a category is chosen and
    # continues until each item has been answered or skipped.
    photo_turn_for_intake = bool(images) or "[photo shows:" in (raw_text or "").lower()
    status_question = bool(re.search(
        r"\b(?:any update|any news|status update|what'?s the status)\b",
        (own_words or raw_text or "").lower(),
    ))
    if status_question:
        brief = "I have noted your enquiry. I will update you here when there is news."
        if session.get("handover_completed"):
            brief = signed_customer_line(customer_lang)
        session["collected_data"] = collected_data
        return {
            "response": brief,
            "handover": False,
            "images_to_send": [],
            "updated_session": session,
        }
    if not photo_turn_for_intake and not is_explicit_handover_request(own_words or raw_text):
        from app.services.qualification_questions import qualification_turn

        intake_reply = qualification_turn(
            session,
            collected_data,
            explicit_category,
            customer_lang,
            turn_text=raw_text,
        )
        describes_property = bool(
            stated_towns(own_words or raw_text)
            or stated_type(own_words or raw_text)
            or "?" in (own_words or raw_text or "")
            or "？" in (own_words or raw_text or "")
            or re.search(r"\b(?:looking for|durian|listing|acre)\b", (own_words or raw_text or "").lower())
        )
        customer_words = own_words or raw_text or ""
        short_answer = (
            len(" ".join(customer_words.split()).split()) <= 4
            and "?" not in customer_words
            and "？" not in customer_words
            and not re.search(r"[\u4e00-\u9fff]", customer_words)
        )
        asks_for_listings = bool(
            "?" in customer_words
            or "？" in customer_words
            or re.search(
                r"\b(?:price|how much|listing|available|durian|info|information)\b|介绍|资料|info|maklumat",
                customer_words.lower(),
            )
        )
        listing_question = (not short_answer) and asks_for_listings and bool(
            collected_data.get("location") or collected_data.get("buyer_location")
        )
        known_role = str(collected_data.get("customer_category") or session.get("persona_locked") or "").lower()
        buyer_role = known_role == "buyer"
        if (listing_question or asks_for_listings) and not known_role and not short_answer:
            session["collected_data"] = collected_data
            return {
                "response": {
                    "ms": "Adakah anda mahu membeli atau menyewa?",
                    "zh": "您是想买还是想租？",
                }.get(customer_lang or "en", "Are you looking to buy or to rent?"),
                "handover": False,
                "promises_handover": False,
                "images_to_send": [],
                "updated_session": session,
            }
        budget_already_given = bool(re.search(r"\b(?:rm|budget|bajet)\b|预算|令吉", customer_words.lower()))
        if listing_question and buyer_role and not budget_already_given:
            deterministic = _deterministic_listing_reply(
                collected_data,
                customer_lang,
                session,
            )
            if deterministic:
                session["pending_qualification_question"] = None
                collected_data["introduced"] = True
                session["introduced"] = True
                session["collected_data"] = collected_data
                return {
                    "response": deterministic,
                    "handover": False,
                    "images_to_send": [],
                    "updated_session": session,
                }
        if intake_reply and not listing_question:
            collected_data["introduced"] = True
            session["introduced"] = True
            session["collected_data"] = collected_data
            if explicit_category:
                session["current_agent"] = explicit_category.upper()
            MultiIntentMemoryTracker.persist_customer_memory(phone_number, session)
            return {
                "response": intake_reply,
                "handover": False,
                "images_to_send": [],
                "updated_session": session,
            }
        if intake_reply:
            session["pending_qualification_question"] = intake_reply

    # Step 1: Customer Ingress without prior introduction, category, or property info -> Greet & present Step 2 categories
    has_assistant_in_history = bool(
        conversation_history and (
            "Assistant:" in conversation_history or
            "AI:" in conversation_history or
            "Agent:" in conversation_history or
            "Irene Leong" in conversation_history or
            "mecard.my" in conversation_history
        )
    )
    # A new conversation has no assistant line yet. A leftover introduced flag
    # from an earlier chat on the same phone must not skip the opening card.
    is_fresh_ingress = not has_assistant_in_history
    greeting_keywords = [
        "hi", "hello", "hey", "halo", "salam", "selamat sejahtera", "selamat pagi",
        "selamat petang", "selamat tengahari", "selamat malam", "hai", "good morning",
        "good afternoon", "good evening", "good day", "您好", "你好", "早安", "午安", "晚安",
        "pm", "pm me", "info", "test", "start", "menu"
    ]
    raw_cleaned = re.sub(r'[\s,!.?~]+', ' ', raw_lower).strip()
    words = raw_cleaned.split()
    action_keywords = ["check", "find", "look", "cari", "beli", "jual", "sewa", "buy", "sell", "rent", "want", "need", "nak", "ada", "mau", "想", "要", "问"]
    is_pure_greeting = raw_cleaned in greeting_keywords or (
        len(words) <= 3 and any(words[0] == kw or raw_cleaned.startswith(kw) for kw in greeting_keywords)
        and not any(act in raw_lower for act in action_keywords)
    )
    is_greeting_or_vague = is_pure_greeting or (
        turn_intent == "general" and len(words) <= 2 and not any(act in raw_lower for act in action_keywords)
    )
    if is_fresh_ingress and is_greeting_or_vague and not has_msg_property_info and not explicit_category:
        collected_data["introduced"] = True
        session["introduced"] = True
        session["collected_data"] = collected_data
        greeting_msg = get_multilingual_greeting(customer_lang, current_user_name)
        MultiIntentMemoryTracker.persist_customer_memory(phone_number, session)
        return {
            "response": greeting_msg,
            "handover": False,
            "images_to_send": [],
            "updated_session": session
        }

    # Unidentified listing: ask which ad this is. A second ask is not a handover
    # and does not name a specialist. A turn count never qualifies a hot lead.
    # A photo is already the identification that template would request.
    if turn_intent == "unidentified_listing" and not matched_prop and not images:
        session["unidentified_listing_turns"] = session.get("unidentified_listing_turns", 0) + 1
        disambig_msg = get_multilingual_disambiguation_request(customer_lang, current_user_name)
        MultiIntentMemoryTracker.persist_customer_memory(phone_number, session)
        return {
            "response": disambig_msg,
            "handover": False,
            "handover_reason": None,
            "images_to_send": [],
            "updated_session": session
        }

    is_seller = (
        seller_is_earned(session, collected_data)
        and str(collected_data.get("customer_category") or "").lower() in {"seller", "owner"}
    )

    if is_seller:
        # A seller is listing their own property; purge any mistakenly cached inventory property
        session.pop("interested_property", None)
        cached_prop = None
    elif captionless_photo:
        # Do not reuse session['interested_property'] or a history title match.
        cached_prop = matched_prop
    else:
        cached_prop = session.get("interested_property")
        # If no cached property and not a seller, try to resolve from conversation history
        if not cached_prop and conversation_history:
            history_prop = find_matching_property(conversation_history)
            if history_prop:
                session["interested_property"] = history_prop
                cached_prop = history_prop

    # 3. Dynamic RAG Property Search & Multi-Intent Priority Memory
    available_properties = []
    hybrid_properties = []
    
    # Update multi-intent preferences and progression timeline
    memory_context = MultiIntentMemoryTracker.update_session_memory(session, raw_text, conversation_history)
    active_inq = memory_context["active_inquiry"]
    is_intent_switch = memory_context.get("is_intent_switch", False)
    
    # Sync collected_data with active_inquiry without polluting seller/agent tracks or injecting placeholders
    _placeholders = {"property inquiry", "to be advised", "pahang (to be advised)", "not specified", "general inquiry", "none", "null"}
    _active_label = active_inq.get("property_type_label")
    _active_loc = active_inq.get("location")
    _active_budget = active_inq.get("budget")
    _active_role = active_inq.get("role")
    _curr_cat = (collected_data.get("customer_category") or session.get("current_agent") or "").lower()

    if _curr_cat in ["seller", "owner", "agent", "broker"] or is_seller:
        if _active_label and str(_active_label).strip().lower() not in _placeholders and not collected_data.get("property_type"):
            collected_data["property_type"] = _active_label
        if (
            _active_loc
            and str(_active_loc).strip().lower() not in _placeholders
            and not collected_data.get("location")
            and _may_store_location(session, collected_data, str(_active_loc), own_words or raw_text)
        ):
            collected_data["location"] = _active_loc
        if (
            _active_budget
            and _curr_cat in ["seller", "owner"]
            and seller_is_earned(session, collected_data)
            and own_asking_price(raw_text)
            and not collected_data.get("asking_price_grounded")
        ):
            collected_data["asking_price"] = own_asking_price(raw_text)
            collected_data["asking_price_grounded"] = True
    else:
        if _active_label and str(_active_label).strip().lower() not in _placeholders:
            collected_data["buyer_property_type"] = _active_label
        if (
            _active_loc
            and str(_active_loc).strip().lower() not in _placeholders
            and _may_store_location(session, collected_data, str(_active_loc), own_words or raw_text)
        ):
            collected_data["buyer_location"] = _active_loc
        if _active_budget:
            collected_data["buyer_budget"] = active_inq.get("budget_formatted")
        if (
            _active_role
            and _active_role not in {"seller", "landlord", "owner"}
            and _curr_cat not in ["seller", "agent"]
            and not is_listing_question(raw_text)
            and not (_curr_cat in {"renter", "tenant"} and not is_explicit_buy(own_words))
        ):
            collected_data["customer_category"] = _active_role

    _record_sign_enquiry(session, collected_data, raw_text, images, sign_contact)
    reassert_locked_persona(session, own_words)

    # Check if user explicitly wants to switch criteria
    is_switching_context = is_intent_switch or any(phrase in raw_text.lower() for phrase in [
        "other", "another", "different", "instead", "switch to", "what else",
        "durian land", "commercial", "industrial", "house in", "shop in", "land in",
        "店面", "铺位", "店", "shop", "commercial", "rumah kedai"
    ]) and not any(p in raw_text.lower() for p in ["picture", "photo", "gambar", "foto", "more picture", "more photo", "detail"])

    if is_switching_context:
        session["interested_property"] = None
        cached_prop = None

    if turn_intent == "seller_intake":
        # Suppress buyer inventory search during seller intake
        available_properties = []
        hybrid_properties = []
        cached_prop = None
        session["interested_property"] = None
    elif not cached_prop:
        # Search DB for primary active criteria (1st Priority)
        primary_crit = dict(memory_context["primary_criteria"] or {})
        known_town = str(primary_crit.get("location") or collected_data.get("location") or collected_data.get("buyer_location") or "").strip()
        said_towns = stated_towns(own_words or raw_text)
        if known_town and not _location_is_usable(session, known_town, own_words or raw_text):
            known_town = ""
        if not known_town and not said_towns:
            available_properties = []
            hybrid_properties = []
        else:
            primary_crit["location"] = known_town or (said_towns[0] if said_towns else primary_crit.get("location"))
            primary_crit["role"] = collected_data.get("customer_category") or session.get("persona_locked") or ""
            primary_crit["raw_text"] = own_words or raw_text or ""
            primary_crit["transaction"] = "rent" if str(primary_crit["role"]).lower() in {"tenant", "renter"} else "sale"
            has_any_criteria = any(v for v in primary_crit.values() if v and str(v).lower() not in ["none", "null", ""])
            if has_any_criteria:
                available_properties = search_properties(primary_crit, limit=5)
                from app.services.db_services import filter_listings_to_town

                available_properties = filter_listings_to_town(available_properties, primary_crit.get("location"))
                available_properties = _prefer_requested_category(
                    available_properties,
                    _listing_crop(collected_data, session) or str(collected_data.get("property_type") or ""),
                )
            
            # Search DB for hybrid dual-purpose options (e.g. shop-house / rumah kedai) if applicable
            if memory_context.get("hybrid_opportunity") and primary_crit.get("location"):
                hybrid_crit = dict(memory_context.get("hybrid_criteria") or {})
                hybrid_crit["location"] = primary_crit.get("location")
                hybrid_crit["is_hybrid"] = True
                hybrid_crit["transaction"] = primary_crit.get("transaction")
                hybrid_crit["role"] = primary_crit.get("role")
                hybrid_properties = search_properties(hybrid_crit, limit=3)
                from app.services.db_services import filter_listings_to_town

                hybrid_properties = filter_listings_to_town(hybrid_properties, hybrid_crit.get("location"))

    # Record presented properties into session for memory & dashboard display
    all_presented = available_properties + hybrid_properties
    if all_presented:
        session_pres = session.setdefault("presented_properties", [])
        existing_ids = {str(p.get("id")) for p in session_pres if isinstance(p, dict)}
        for p in all_presented:
            if str(p.get("id")) not in existing_ids:
                session_pres.append(p)

    # 4. LLM Intent & Conversational Generation
    llm_kwargs = dict(kwargs)
    llm_kwargs["customer_language"] = customer_lang
    if images:
        llm_kwargs["images"] = images
    llm_analysis = generate_conversational_response(
        text=raw_text,
        cached_property=cached_prop,
        available_properties=available_properties if not cached_prop else [],
        hybrid_properties=hybrid_properties,
        memory_context=memory_context,
        conversation_history=conversation_history,
        collected_data=collected_data,
        customer_name=current_user_name,
        unlisted_property_text=_property_entity_text if _property_entity_detected else None,
        is_seller=is_seller,
        **llm_kwargs
    )

    # Merge extracted data. Prices and ownership the customer did not state are dropped
    # again by apply_role_evidence below.
    for k, v in llm_analysis.get("extracted_data", {}).items():
        if k in {"asking_price", "seller_asking_price", "buyer_budget", "rent_budget", "is_owner", "customer_category"}:
            continue
        if v and str(v).lower() not in ["null", "none", ""]:
            if k in {"location", "buyer_location"} and not _may_store_location(
                session, collected_data, str(v), own_words or raw_text
            ):
                continue
            if k == "location" and is_listing_question(raw_text):
                mentioned = {town.lower() for town in stated_towns(raw_text)}
                if not mentioned or not any(town in str(v).lower() for town in mentioned):
                    continue
            collected_data[k] = v
    apply_role_evidence(session, collected_data, raw_text, session.get("latest_document_extract"))
    _restore_held_category(session, collected_data, own_words)
    reassert_locked_persona(session, own_words)
    _drop_invented_place_and_budget(collected_data, own_words or raw_text)

    is_out_of_context = llm_analysis.get("is_out_of_context", False)

    # Heuristic guard: Detect explicit out-of-scope queries (e.g. job vacancies, non-property queries)
    has_known_property_info = bool(
        matched_prop or _property_entity_detected or session.get("latest_document_extract")
        or collected_data.get("buyer_property_type") or collected_data.get("property_type")
        or collected_data.get("buyer_location") or collected_data.get("location")
    )
    ooc_keywords = [
        "kerja kosong", "jawatan kosong", "job vacancy", "job offer", "hiring", "apply job",
        "招聘", "找工作", "招人吗", "请人", "应聘", "cleaning service", "car wash", "personal loan",
        "pinjaman wang", "insurance agent", "internship", "part time job", "兼职"
    ]
    if not has_known_property_info and any(kw in raw_text.lower() for kw in ooc_keywords):
        is_out_of_context = True

    if is_out_of_context:
        session["state"] = "COMPLETED"
        session["handover"] = True
        session["is_out_of_context"] = True
        session["current_agent"] = "OUT_OF_SCOPE"
        ooc_resp = get_multilingual_out_of_scope_redirect(customer_lang, current_user_name)
        MultiIntentMemoryTracker.persist_customer_memory(phone_number, session)
        return {
            "response": ooc_resp,
            "handover": True,
            "intent": "OUT_OF_SCOPE",
            "assignee_phone": IRENE_MAIN_PHONE,
            "images_to_send": [],
            "updated_session": session
        }

    asked_photos = llm_analysis.get("asked_photos", False)
    asked_meeting = llm_analysis.get("asked_meeting", False)
    asked_alternatives = llm_analysis.get("asked_alternatives", False)
    new_constraints = llm_analysis.get("new_constraints", {})

    # Detect photo request via LLM or direct conversational keywords.
    # The synthetic "[Customer sent a photo.]" placeholder contains the substring
    # "photo" and must not count. Gate on the customer's own words.
    has_prior_conversation = bool(conversation_history and len(conversation_history.strip()) > 10)
    photo_words = (
        "picture", "pictures", "photo", "photos", "gambar", "foto", "image", "images",
        "see photo", "show photo", "相片", "照片",
    )
    own_lower = own_words.lower()
    legacy_keyword_hit = any(word in own_lower for word in photo_words)
    from app.services.photo_quality import photo_request_keyword

    keyword_hit = photo_request_keyword(own_words, legacy_hit=legacy_keyword_hit)
    model_hit = bool(asked_photos) and bool(own_lower)
    is_photo_request = (keyword_hit or model_hit) and has_prior_conversation

    images_to_send = []

    # 5. Handle Native WhatsApp Photos
    if is_seller:
        # Sellers provide photos to Home IHC; do not dispatch inventory listing photos to a seller
        images_to_send = []
    elif captionless_photo:
        # Images only after a title or address match was accepted above.
        # source=agent_phone is not a listing and sends nothing.
        source = session.get("listing_match_source")
        if cached_prop and source in _PHOTO_LISTING_SOURCES:
            images_to_send = _listing_images(cached_prop, session)
            logger.info(
                "caption-less photo images source=%s title=%s count=%s",
                source,
                cached_prop.get("title"),
                len(images_to_send),
            )
        else:
            images_to_send = []
    elif is_photo_request and cached_prop:
        prop_images = cached_prop.get("image_urls") or []
        
        # If cached dict has no image_urls, query DB directly
        if not prop_images and cached_prop.get("id"):
            db = SessionLocal()
            try:
                p_record = db.query(Property).filter(Property.id == cached_prop["id"]).first()
                if p_record and p_record.image_urls:
                    prop_images = p_record.image_urls
                    cached_prop["image_urls"] = prop_images
                    session["interested_property"] = cached_prop
            finally:
                db.close()
                
        if prop_images:
            # Filter valid HTTP URLs and exclude logo/icon placeholders
            images_to_send = [
                img for img in prop_images 
                if isinstance(img, str) and img.startswith("http") and not any(ex in img.lower() for ex in ["logo", "icon", "favicon"])
            ][:5]
            logger.info(f"Resolved {len(images_to_send)} photos to send for property: {cached_prop.get('title')}")

    # 6. Handle Similar Properties Suggestion (Alternatives / Sold listing)
    if asked_alternatives or (cached_prop and cached_prop.get("status") not in ["Available", "For Sale", "For Rent"]):
        city = new_constraints.get("city") or (cached_prop.get("city") if cached_prop else None)
        category = new_constraints.get("category") or (cached_prop.get("property_category") if cached_prop else None)
        max_p = new_constraints.get("max_price")
        
        similars = find_similar_properties(
            property_id=cached_prop.get("id") if cached_prop else None,
            city=city,
            category=category,
            max_price=max_p,
            limit=3
        )
        if similars:
            llm_analysis["similar_options"] = similars

    # 7. Check Handover Triggers
    handover = False
    response_text = llm_analysis.get("response", "How may Home IHC assist you with properties in Pahang today? 😊")

    response_text = "" if response_text is None else str(response_text)
    if images_to_send and not any(k in response_text.lower() for k in ["photo", "picture", "gambar", "foto", "照片", "相片"]):
        if customer_lang == "zh":
            response_text = f"这是为您准备的房产照片！😊\n\n{response_text}"
        elif customer_lang == "ms":
            response_text = f"Berikut adalah gambar hartanah untuk rujukan anda! 😊\n\n{response_text}"
        else:
            response_text = f"Here are the photos of the property for your reference! 😊\n\n{response_text}"

    user_wants_immediate_human = is_explicit_handover_request(raw_text)
    
    # 7. Autonomous Viewing Scheduling & Viewing Acknowledgement Engine Trigger
    schedule_viewing = False
    scheduled_viewing_dt = None
    
    viewing_phrases = [
        "安排看房", "预约看房", "睇楼", "tengok rumah", "tengok tanah", "arrange viewing", 
        "schedule viewing", "book viewing", "view the property", "see the land", "visit the land",
        "visit the property", "can view", "view tomorrow", "view saturday", "viewing on"
    ]
    has_viewing_confirmation = (
        any(phrase in raw_text.lower() for phrase in viewing_phrases)
        or (
            bool(cached_prop)
            and any(d in raw_text.lower() for d in ["tomorrow", "saturday", "sunday", "esok", "sabtu", "ahad", "周六", "周日", "明天", "后天", "next week", "minggu depan"])
            and any(w in raw_text.lower() for w in ["view", "tengok", "see", "visit", "look", "看"])
        )
    )
    user_books_cached_viewing = bool(cached_prop) and has_viewing_confirmation

    if bool(cached_prop) and has_viewing_confirmation:
        # A viewing request is a handover. The bot does not book a slot,
        # name a date, or send a viewing acknowledgement form.
        schedule_viewing = False
        scheduled_viewing_dt = None
        response_text = "The assigned agent will contact you as soon as possible."

    # Step 3: Qualified Handover Detection (sufficient information gathered)
    current_role = str(session.get("persona_locked") or "").lower()
    is_qualified_lead = False
    if current_role == "buyer":
        has_loc = bool(collected_data.get("buyer_location") or collected_data.get("location"))
        has_type = bool(collected_data.get("buyer_property_type") or collected_data.get("property_type"))
        has_budget = bool(collected_data.get("buyer_budget") or collected_data.get("budget"))
        if has_loc and has_type and has_budget:
            is_qualified_lead = True
    elif current_role in ["seller", "owner"]:
        has_loc = bool(collected_data.get("seller_location") or collected_data.get("location"))
        has_type = bool(collected_data.get("seller_property_type") or collected_data.get("property_type"))
        has_price = bool(collected_data.get("asking_price"))
        if has_loc and has_type and has_price:
            is_qualified_lead = True
    elif current_role in ["agent", "broker"]:
        has_agent_info = bool(collected_data.get("company_name") or collected_data.get("ren_number"))
        has_reqs = bool(collected_data.get("coverage_area") or collected_data.get("location") or collected_data.get("property_type"))
        if has_agent_info and has_reqs:
            is_qualified_lead = True

    if is_qualified_lead:
        session["is_qualified_lead"] = True

    handover_promised = is_handover_promised(response_text)
    promises_handover = bool(llm_analysis.get("promises_handover"))
    # Model flags and promise prose do not qualify a handover. A finished
    # seller Turn-1 that only names land and a town still must not.
    qualified_now = hot_lead_qualified(current_role, collected_data, raw_text)
    if current_role in {"agent", "broker"} and (
        collected_data.get("company_name") or collected_data.get("ren_number")
    ) and (
        collected_data.get("location") or collected_data.get("property_type") or collected_data.get("budget")
    ):
        qualified_now = True
    handover_reason = None
    if this_turn_photo_no_match:
        handover_reason = "photo_no_match"
    elif user_wants_immediate_human:
        handover_reason = "explicit_human"
    elif has_viewing_confirmation:
        handover_reason = "viewing"
    elif qualified_now and not premature_seller_hot_lead(
        collected_data,
        conversation_history,
        raw_text,
        role=current_role,
    ):
        handover_reason = "qualified"
    if handover_reason is None:
        asked_meeting = False
        handover_promised = False
        promises_handover = False
        response_text = sanitize_unverified_reply(response_text)
    elif handover_reason == "explicit_human":
        response_text = "" if response_text is None else str(response_text)
        if "senior" not in response_text.lower() and "specialist" not in response_text.lower() and "representative" not in response_text.lower() and "专员" not in response_text and "pegawai" not in response_text.lower():
            response_text = get_multilingual_handover_wrapup(customer_lang, current_user_name, cached_prop.get('title') if cached_prop else None)
        session["state"] = "COMPLETED"
        handover = True
    elif handover_reason == "viewing":
        handover = True
        session["state"] = "COMPLETED"
    elif handover_reason == "qualified":
        handover = True
        session["state"] = "COMPLETED"
        if current_role in {"renter", "tenant"}:
            collected_data["tenant_intake_handed_over"] = True
    elif handover_reason == "photo_no_match":
        handover = True

    if handover:
        session["handover"] = True
        if handover_reason != "photo_no_match":
            session["state"] = "COMPLETED"

    # Track viewing acknowledgement status if user expressed inspection intent
    if user_books_cached_viewing or bool(asked_meeting) or any(k in raw_text.lower() for k in ["viewing", "看房", "睇楼", "tengok rumah", "tengok tanah", "arrange viewing", "schedule viewing"]):
        prop_title = cached_prop.get('title') if cached_prop else (session.get("requirements_profile", {}).get("active_inquiry", {}).get("property_type_label") or "Property")
        session["viewing_acknowledgement"] = {
            "status": "Scheduled",
            "form_no": "Form 0190",
            "date": (scheduled_viewing_dt or datetime.datetime.utcnow()).strftime("%d.%m.%Y"),
            "agent_name": "Irene Leong (ERA Realtor / Home IHC)",
            "notes": f"Inspection appointment requested for {prop_title}"
        }

    # Save session state & mark introduction as completed
    collected_data["introduced"] = True
    session["introduced"] = True
    resolved_agent = collected_data.get("customer_category") or session.get("current_agent") or "BUYER"
    session["current_agent"] = str(resolved_agent).upper()
    session["collected_data"] = collected_data
    reply_before_guard = response_text
    response_text = guard_own_staff_phone_reply(
        response_text,
        staff_hit=bool((sign_contact or {}).get("staff_hit")),
        listing_matched=bool(matched_prop),
        language=customer_lang,
        extra_numbers=(sign_contact or {}).get("phones") or [],
        captionless=captionless_photo,
        photo_text=raw_text,
    )
    if this_turn_photo_no_match:
        # The canned reply is the promise. Do not use the pre-rewrite LLM flag.
        # A separate question in the same burst still gets the normal listing answer.
        # A photo sent while that handover is already open uses the repeat line.
        session["customer_told_unit_check"] = True
        if photo_handover_was_active and photo_followup_allowed(session, kwargs.get("conversation_id")):
            response_text = photo_handover_followup_reply(customer_lang, own_words)
        else:
            listing_reply = ""
            if separate_customer_question(own_words):
                listing_reply = listing_reply_for_customer_words(
                    own_words,
                    session=session,
                    conversation_history=conversation_history,
                    customer_name=current_user_name,
                    language=customer_lang,
                    collected_data=collected_data,
                )
            response_text = customer_sign_reply(
                customer_lang, own_words, response_text, listing_reply=listing_reply
            )
        promises_handover = True
        handover_promised = True

    from app.services.phase0_flags import staff_reply_swap_guard_enabled
    from app.services.photo_quality import (
        apply_style_contract,
        guard_unbacked_photo_promise,
        reply_was_swapped_to_photo_ack,
    )

    if business_card_turn:
        lowered_reply = (response_text or "").lower()
        if (
            not response_text
            or "advertisement" in lowered_reply
            or "rental ad" in lowered_reply
            or "this listing" in lowered_reply
        ):
            response_text = (
                "Thanks, I can see the business card. "
                "I have noted the contact details."
            )
        this_turn_photo_no_match = False
        handover = False
        handover_reason = None
    if re.search(r"begin marketing|start marketing|market this unit", response_text or "", re.IGNORECASE):
        response_text = re.sub(
            r"[^.!?]*\b(?:begin marketing|start marketing|market this unit)[^.!?]*[.!?]?",
            "",
            response_text,
            flags=re.IGNORECASE,
        ).strip() or "Thank you. I have noted those details."
    if re.search(r"schedule a viewing|arrange a viewing|book a viewing|like to schedule", response_text or "", re.IGNORECASE):
        response_text = "The assigned agent will contact you as soon as possible."
        if not handover:
            handover = True
            handover_reason = handover_reason or "viewing"

    turn_has_image = _turn_has_photo(actual_text, images)
    handover_backed = bool(this_turn_photo_no_match or handover)
    response_text = guard_unbacked_photo_promise(
        response_text,
        turn_has_image=turn_has_image,
        handover_backed=handover_backed,
        language=customer_lang,
    )
    if staff_reply_swap_guard_enabled() and reply_was_swapped_to_photo_ack(reply_before_guard, response_text):
        if not handover_backed:
            images_to_send = []
            session.pop("interested_property", None)
            matched_prop = None
    photo_reply_preserved = handover_backed and turn_has_image
    response_text = apply_style_contract(
        response_text,
        first_contact=not has_assistant_in_history,
        preserve=photo_reply_preserved,
    )

    # Persist updated multi-intent memory and profile to Customer table
    MultiIntentMemoryTracker.persist_customer_memory(phone_number, session)

    held_photo = bool(session.pop("_hold_photo_handover", None))
    if held_photo:
        handover = False
        handover_reason = None
        promises_handover = False
        handover_promised = False

    customer_towns = stated_towns(own_words or raw_text)
    known_location = str(collected_data.get("location") or collected_data.get("buyer_location") or "").strip()
    if known_location and not _location_is_usable(session, known_location, own_words or raw_text):
        known_location = ""
    if not customer_towns and not known_location and response_text and _LISTING_REPLY.search(response_text):
        from app.services.qualification_questions import next_qualification_question

        _key, area_question = next_qualification_question(
            str(collected_data.get("customer_category") or "buyer"),
            collected_data,
            customer_lang or "en",
            last_key=None,
            advance=False,
        )
        response_text = area_question or {
            "en": "Which area are you looking in?",
            "ms": "Kawasan mana yang anda minati?",
            "zh": "您想看哪个地区？",
        }.get(customer_lang or "en", "Which area are you looking in?")
    reply_towns = list(customer_towns)
    stored_town = str(collected_data.get("location") or collected_data.get("buyer_location") or "").strip()
    if stored_town and _location_is_usable(session, stored_town, own_words or raw_text):
        if stored_town not in reply_towns:
            reply_towns.append(stored_town.title() if stored_town.islower() else stored_town)
    if reply_towns and response_text:
        allowed = {town.lower() for town in reply_towns}
        if "bentong" in allowed:
            allowed.add("karak")
        kept_sentences = []
        for sentence in re.split(r"(?<=[.!?])\s+", response_text):
            mentioned = stated_towns(sentence)
            if mentioned and not any(town.lower() in allowed for town in mentioned):
                continue
            kept_sentences.append(sentence)
        dropped_reply = " ".join(kept_sentences).strip()
        if dropped_reply != response_text:
            session["reply_sentences_dropped"] = True
        response_text = dropped_reply

    filled_questions = []
    if collected_data.get("budget") or collected_data.get("buyer_budget") or collected_data.get("buyer_budget_grounded"):
        filled_questions.append("budget")
    if collected_data.get("expected_rent") or collected_data.get("expected_rent_grounded"):
        filled_questions.append("rent")
    if collected_data.get("selling_timeline") or collected_data.get("available_from"):
        filled_questions.append("available")
    if filled_questions and response_text and ("?" in response_text or "？" in response_text):
        kept = []
        for sentence in re.split(r"(?<=[?？.])\s+", response_text):
            low = sentence.lower()
            if any(word in low for word in filled_questions) and ("?" in sentence or "？" in sentence):
                continue
            kept.append(sentence)
        if kept:
            response_text = " ".join(kept).strip()

    pending_question = session.pop("pending_qualification_question", None)
    pending_is_ack = " ".join(str(pending_question or "").split()).lower() in {
        "thanks, i have noted that.",
        "thanks, noted.",
        "thanks, i have noted those details.",
    }
    if pending_question and not handover and not pending_is_ack and pending_question not in (response_text or ""):
        if "?" in pending_question or "？" in pending_question:
            if "?" not in (response_text or "") and "？" not in (response_text or ""):
                response_text = f"{response_text} {pending_question}".strip()
        elif "?" not in (response_text or "") and "？" not in (response_text or ""):
            response_text = f"{pending_question} {response_text}".strip()

    return {
        "response": response_text,
        "handover": handover,
        "handover_reason": handover_reason,
        "promises_handover": bool(handover and (promises_handover or handover_promised)),
        "photo_followup": held_photo,
        "images_to_send": images_to_send,
        "schedule_viewing": schedule_viewing,
        "viewing_property": cached_prop if schedule_viewing else None,
        "viewing_date": scheduled_viewing_dt,
        "updated_session": session
    }


def estimate_text_tokens(text: str) -> int:
    """Conservative token estimate. Intentionally high so a fitted reply still fits vLLM."""
    return int(len(text or "") / _CHARS_PER_TOKEN)


def completion_token_room(system_prompt: str, history: str, user_text: str, image_count: int) -> int:
    """Tokens left for the completion after the conservative input estimate."""
    estimated_input = (
        estimate_text_tokens(system_prompt)
        + estimate_text_tokens(history)
        + estimate_text_tokens(user_text)
        + (IMAGE_TOKEN_RESERVE if image_count else 0)
    )
    return CONTEXT_TOKEN_BUDGET - estimated_input


def _customer_photo_fits_retry(active_plan: dict, images: list) -> bool:
    """
    Keep a shop photo on the short retry when the vision note is already in
    the text and the image reserve still leaves a full reply. Land-title
    retries without that note stay text-only.
    """
    if not images or not active_plan:
        return False
    user_text = active_plan.get("user_text") or ""
    if "[Photo shows:" not in user_text:
        return False
    room = completion_token_room(
        active_plan.get("system_prompt") or "",
        active_plan.get("history") or "",
        user_text,
        1,
    )
    return room >= MIN_COMPLETION_TOKENS


def fit_conversational_token_budget(
    base_prompt: str,
    compact_prompt: str,
    minimal_prompt: str,
    history: str,
    user_text: str,
    image_count: int,
) -> dict:
    """
    Pick the richest prompt that still leaves MIN_COMPLETION_TOKENS for a finished reply.

    The previous allocator did `max_tokens = min(350, max(50, 2030 - est_input))`.
    For the standard prompt that expression is 50, and the unfinished JSON string
    was delivered on WhatsApp.
    """
    history = history or ""
    user_text = user_text or ""
    history_lines = [line for line in history.split("\n") if line.strip()]
    pruned_history = "\n".join(history_lines[-3:]) if history_lines else ""
    trimmed_user = user_text[-600:] if len(user_text) > 600 else user_text

    candidates = [
        ("full", base_prompt, history, user_text),
        ("full", base_prompt, pruned_history, user_text),
        ("compact", compact_prompt, pruned_history, user_text),
        ("compact", compact_prompt, "", user_text),
        ("minimal", minimal_prompt, "", user_text),
        ("minimal", minimal_prompt, "", trimmed_user),
    ]
    seen = set()
    for tier, prompt, hist, user in candidates:
        key = (tier, prompt, hist, user)
        if key in seen:
            continue
        seen.add(key)
        room = completion_token_room(prompt, hist, user, image_count)
        if room >= MIN_COMPLETION_TOKENS:
            return {
                "system_prompt": prompt,
                "history": hist,
                "user_text": user,
                "max_tokens": min(MAX_COMPLETION_TOKENS, room),
                "tier": tier,
            }

    # Last resort: never request a completion the estimate says cannot fit.
    room = max(1, completion_token_room(minimal_prompt, "", trimmed_user, image_count))
    return {
        "system_prompt": minimal_prompt,
        "history": "",
        "user_text": trimmed_user,
        "max_tokens": min(MAX_COMPLETION_TOKENS, room),
        "tier": "minimal",
    }


def _sentence_is_complete(text: str) -> bool:
    tail = (text or "").rstrip()
    return len(tail) >= 8 and tail.endswith(_SENTENCE_ENDINGS)


def _strip_json_fence(content: str) -> str:
    text = (content or "").strip()
    if not text.startswith("```"):
        return text
    text = re.sub(r"^```(?:json)?", "", text).strip()
    if text.endswith("```"):
        text = text[:-3].strip()
    return text.strip()


def _hit_length_limit(finish_reason: str = None) -> bool:
    return finish_reason in {"length", "max_tokens"}


def _raw_completion_truncated(content: str, finish_reason: str = None) -> bool:
    """True when the model stopped inside the response string."""
    text = _strip_json_fence(content)
    if not text:
        return _hit_length_limit(finish_reason)
    if '"response"' in text and not text.endswith("}"):
        return True
    if _hit_length_limit(finish_reason) and not text.endswith("}"):
        return True
    return False


def _normalize_parsed_reply(parsed: dict) -> dict:
    if isinstance(parsed.get("response"), str) and "\\n" in parsed["response"] and "\n" not in parsed["response"]:
        parsed["response"] = parsed["response"].replace("\\n", "\n").replace('\\"', '"')
    parsed.setdefault("intent", "general")
    parsed.setdefault("asked_photos", False)
    parsed.setdefault("asked_specs", False)
    parsed.setdefault("asked_meeting", False)
    parsed.setdefault("promises_handover", False)
    parsed.setdefault("asked_alternatives", False)
    parsed.setdefault("is_out_of_context", False)
    parsed.setdefault("new_constraints", {})
    parsed.setdefault("extracted_data", parsed.get("extracted", {}))
    return parsed


def _interpret_llm_content(content: str, finish_reason: str = None) -> dict:
    """
    Parse a conversational completion. Returns None when the text is an
    unfinished sentence so the caller can retry or send a complete fallback.
    """
    if _raw_completion_truncated(content, finish_reason):
        logger.warning("Discarding truncated LLM completion (finish_reason=%s)", finish_reason)
        return None

    parsed = _parse_json_from_llm(content)
    if not parsed and content:
        match = re.search(r'"response"\s*:\s*"((?:[^"\\]|\\.)*)', content, re.DOTALL)
        if match and match.end() < len(content) and content[match.end()] == '"':
            raw_str = match.group(1)
            try:
                decoded_resp = json.loads(f'"{raw_str}"')
            except Exception:
                decoded_resp = raw_str.replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\")
            parsed = {"response": decoded_resp.strip()}

    if not parsed or not isinstance(parsed, dict) or not parsed.get("response"):
        return None

    parsed = _normalize_parsed_reply(parsed)
    if _hit_length_limit(finish_reason) and not _sentence_is_complete(parsed.get("response") or ""):
        logger.warning("Discarding length-capped reply that does not finish a sentence")
        return None
    return parsed


_MEDIA_REQUEST = re.compile(
    r"(?:"
    r"\b(?:please\s+)?(?:share|provide|forward|upload)\b\s+"
    r"(?:me\s+)?(?:a\s+|the\s+|your\s+|another\s+)?"
    r"(?:screenshot|screen\s*shot|photo|picture|image|link)\b"
    r"|\bsend\s+me\s+(?:a\s+|the\s+|your\s+|another\s+)?"
    r"(?:screenshot|screen\s*shot|photo|picture|image|link)\b"
    r"|screenshot,\s*photo,\s*or\s*link"
    r"|广告截图|截图、照片|照片或链接"
    r"|(?:截图|照片|链接).{0,12}发给我|发给我.{0,12}(?:截图|照片|链接)"
    r"|tangkapan\s*skrin|pautan\s+iklan"
    r")",
    re.IGNORECASE,
)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?？！])\s+")


def customer_media_request(text: str) -> bool:
    return bool(_MEDIA_REQUEST.search(text or ""))


def strip_customer_media_request(text: str) -> str:
    """Drop sentences that ask the customer for a screenshot, photo, or link."""
    if not text:
        return text or ""
    parts = _SENTENCE_SPLIT.split(text.strip())
    kept = [part.strip() for part in parts if part.strip() and not customer_media_request(part)]
    return re.sub(r"\s{2,}", " ", " ".join(kept)).strip()


def visible_photo_text(source_text: str) -> str:
    match = re.search(r"\[Photo shows:\s*(.*?)\]", source_text or "", re.DOTALL)
    if not match:
        return ""
    body = re.sub(r"\s+", " ", match.group(1)).strip()
    for framing in (
        "The customer is asking about this advertisement",
        "This is a business card, not a property advertisement",
    ):
        if framing in body:
            body = body.split(framing)[0].strip(" .;")
    return body.strip()


def image_turn_acknowledgement(source_text: str, language: str = None) -> str:
    """Reply used when the model only asked for another photo or the sanitizer emptied the text."""
    visible = visible_photo_text(source_text)
    own = strip_vision_artifacts(source_text or "")
    if language in {"zh", "ms", "en"}:
        language = language
    elif own:
        language = detect_customer_language(own)
    else:
        # Vision CJK stays inside the quotation. It does not choose the reply language.
        language = "en"
    if language == "zh":
        if visible:
            return f"我看到您发来的照片了。照片上的文字是：{visible}。我正在为您核对这间店面。"
        return "我看到您发来的照片了。我正在为您核对这间店面。"
    if language == "ms":
        if visible:
            return f"Saya nampak gambar yang anda hantar. Tulisan pada gambar: {visible}. Saya sedang semak iklan ini."
        return "Saya nampak gambar yang anda hantar. Saya sedang semak iklan ini."
    if visible:
        return (
            f"Thanks, I can see the photo. It reads: {visible}. "
            "I am checking this listing against our records."
        )
    return (
        "Thanks, I can see the photo you sent. "
        "I am checking this listing against our records."
    )


def restore_image_turn_reply(response_text: str, source_text: str, language: str = None) -> str:
    """
    Keep a photo turn from asking for a photo, including after the promise
    sanitizer deletes the only remaining sentence.
    """
    cleaned = strip_customer_media_request(response_text or "").strip()
    if (
        not cleaned
        or cleaned == UNVERIFIED_REPLY_FALLBACK
        or customer_media_request(cleaned)
    ):
        return image_turn_acknowledgement(source_text, language=language)
    return cleaned


def _guard_image_turn_model_reply(parsed: dict, source_text: str, language: str = None) -> dict:
    if not isinstance(parsed, dict):
        return parsed
    cleaned = strip_customer_media_request(parsed.get("response") or "")
    if not cleaned or customer_media_request(cleaned):
        cleaned = image_turn_acknowledgement(source_text, language=language)
    parsed["response"] = cleaned
    parsed["asked_photos"] = False
    return parsed


def _minimal_reply_prompt(
    customer_language: str,
    customer_name: str = None,
    is_seller: bool = False,
    customer_sent_image: bool = False,
) -> str:
    who = f" The customer's name is {customer_name}." if customer_name else ""
    if is_seller:
        track = (
            "They are a confirmed seller who already offered their own property. "
            "Ask only for missing location, size, or their own asking price. "
            "Do not pitch buyer listings and do not promise a callback."
        )
        intent_example = "seller"
    else:
        track = (
            "Do not call them a seller, owner, or landlord. "
            "A FOR RENT sign is a tenant question, not a buyer question. "
            "'Is it still available' or 'how much is this' is a buyer question "
            "or an unresolved buy-versus-rent question. "
            "Do not ask for land size, a title, or an asking price. "
            "Answer their latest property question using only facts you were given."
        )
        intent_example = "tenant" if customer_sent_image else "buyer"
    lang = (customer_language or "en").upper()
    photo_rule = f" {IMAGE_TURN_NO_MEDIA_REQUEST}" if customer_sent_image else ""
    from app.services.photo_quality import human_history_rule, style_length_rule
    from app.services.phase0_flags import style_contract_enabled

    length_line = (
        style_length_rule()
        if style_contract_enabled()
        else "Write at most 4 complete sentences and end with punctuation."
    )
    return (
        f"You are Irene Leong of ERA Realtor / Home IHC.{who} Reply only in {lang}. {track} "
        f"{photo_rule} {OWN_LISTING_PHONE_RULE} {human_history_rule()} "
        f"{length_line} "
        f'Output JSON only: {{"response": "...", "intent": "{intent_example}"}}'
    )


def _public_fallback_reply(
    language: str,
    conversation_history: str,
    is_seller: bool,
    role: str,
    customer_name: str = None,
) -> str:
    """Complete customer-facing sentence used when the model cannot finish a reply."""
    role_clean = (role or ("seller" if is_seller else "buyer")).lower()
    seller_track = is_seller or role_clean in {"seller", "owner", "landlord"}
    has_assistant = bool(
        conversation_history and (
            "Assistant:" in conversation_history
            or "AI:" in conversation_history
            or "Agent:" in conversation_history
            or "Irene Leong" in conversation_history
            or "mecard.my" in conversation_history
        )
    )
    if seller_track and not has_assistant:
        return get_multilingual_premature_questions("seller", language, customer_name)

    assistant_spoke = bool(seller_track or (conversation_history and has_assistant))
    effective_history = (conversation_history or "Active inquiry") if assistant_spoke else None
    return get_multilingual_fallback(language, effective_history, is_seller=seller_track, role=role)


def generate_conversational_response(
    text: str = "",
    cached_property: dict = None,
    available_properties: list = None,
    conversation_history: str = "",
    collected_data: dict = None,
    customer_name: str = None,
    unlisted_property_text: str = None,
    contact_info: dict = None,
    **kwargs
) -> dict:
    """
    Calls LLM to generate a natural, empathetic, human-like response as Irene Leong from ERA Realtor representing Home IHC.
    Performs simultaneous silent background data extraction and multilingual Malaysian dialect comprehension.
    """
    if collected_data is None:
        collected_data = {}
    if available_properties is None:
        available_properties = []

    role = (kwargs.get("role") or "customer").lower()
    db_context = kwargs.get("db_context") or {}
    memory_context = kwargs.get("memory_context") or {}
    hybrid_properties = kwargs.get("hybrid_properties") or []
    customer_lang = kwargs.get("customer_language")
    if not customer_lang:
        evidence = strip_vision_artifacts(text or "")
        customer_lang = detect_customer_language(evidence) if evidence else "en"

    prompt_kwargs = dict(
        cached_property=cached_property,
        available_properties=available_properties if not cached_property else [],
        unlisted_property_text=unlisted_property_text,
        collected_data=collected_data,
        customer_name=customer_name,
        conversation_history=conversation_history,
        customer_language=customer_lang,
        role=role,
        db_context=db_context,
        memory_context=memory_context,
        hybrid_properties=hybrid_properties,
    )
    images = kwargs.get("images") or []
    prompt_kwargs["customer_sent_image"] = bool(images)
    is_seller_flag = bool(kwargs.get("is_seller")) or str(collected_data.get("customer_category") or "").lower() in {
        "seller", "owner", "landlord"
    }
    base_prompt = build_system_prompt(**prompt_kwargs)
    compact_prompt = build_system_prompt(**prompt_kwargs, compact=True)
    minimal_prompt = _minimal_reply_prompt(
        customer_lang,
        customer_name,
        is_seller=is_seller_flag,
        customer_sent_image=bool(images),
    )
    plan = fit_conversational_token_budget(
        base_prompt=base_prompt,
        compact_prompt=compact_prompt,
        minimal_prompt=minimal_prompt,
        history=conversation_history or "",
        user_text=text or "",
        image_count=1 if images else 0,
    )
    minimal_plan = fit_conversational_token_budget(
        base_prompt=minimal_prompt,
        compact_prompt=minimal_prompt,
        minimal_prompt=minimal_prompt,
        history="",
        user_text=text or "",
        image_count=1 if images else 0,
    )
    logger.info(
        "Conversational reply budget: tier=%s max_tokens=%s prompt_chars=%s",
        plan["tier"],
        plan["max_tokens"],
        len(plan["system_prompt"]),
    )

    def _messages_for(active_plan: dict, include_images: bool) -> list:
        messages = [{"role": "system", "content": active_plan["system_prompt"]}]
        if active_plan["history"]:
            messages.append({
                "role": "system",
                "content": f"Recent Conversation History:\n{active_plan['history']}",
            })
        user_text = active_plan["user_text"]
        if include_images and images:
            user_content = []
            user_prompt_text = (user_text or "").strip() or (
                "Please analyze the attached property document / land title / image and advise."
            )
            user_content.append({"type": "text", "text": user_prompt_text})
            # One image per call. Vision tokens are reserved in the completion budget above.
            for img in images[:1]:
                part = customer_image_part(img)
                if part:
                    user_content.append(part)
            messages.append({"role": "user", "content": user_content})
        else:
            messages.append({"role": "user", "content": user_text or ""})
        return messages

    def _attempt(active_plan: dict, include_images: bool = True):
        response = llm_client.chat.completions.create(
            model=LLM_MODEL_NAME,
            messages=_messages_for(active_plan, include_images),
            response_format={"type": "json_object"},
            temperature=0.0,
            max_tokens=active_plan["max_tokens"],
            timeout=30.0,
        )
        choice = response.choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        if not isinstance(finish_reason, str):
            finish_reason = None
        return _interpret_llm_content(choice.message.content, finish_reason)

    def _fallback_payload() -> dict:
        fallback_msg = _public_fallback_reply(
            customer_lang,
            conversation_history,
            is_seller=is_seller_flag,
            role=role,
            customer_name=customer_name,
        )
        return {
            "intent": "general",
            "asked_photos": False,
            "asked_specs": False,
            "asked_meeting": False,
            "promises_handover": False,
            "viewing_confirmed": False,
            "viewing_date_text": None,
            "asked_alternatives": False,
            "new_constraints": {},
            "is_out_of_context": False,
            "extracted_data": {},
            "response": fallback_msg,
        }

    def _overflow_error(exc: Exception) -> bool:
        message = str(exc).lower()
        return "400" in str(exc) or "maximum context length" in message or "context length" in message

    def _retry_minimal():
        # Shop-photo turns keep the image when the vision note is in the text
        # and the reserve still leaves a full reply. A land-title retry has no
        # [Photo shows:] note, so it stays text-only. If the image still
        # overflows, the note remains in the user text.
        keep_image = _customer_photo_fits_retry(minimal_plan, images)
        try:
            parsed_retry = _attempt(minimal_plan, include_images=keep_image)
        except Exception as exc:
            if not (keep_image and _overflow_error(exc)):
                raise
            logger.warning(
                "Minimal photo retry exceeded the context window; keeping the vision text only"
            )
            parsed_retry = _attempt(minimal_plan, include_images=False)
        if not parsed_retry and keep_image:
            parsed_retry = _attempt(minimal_plan, include_images=False)
        return parsed_retry

    def _publish(parsed_reply: dict) -> dict:
        if images and parsed_reply:
            return _guard_image_turn_model_reply(parsed_reply, text or "", language=customer_lang)
        return parsed_reply

    try:
        parsed = _attempt(plan, include_images=True)
        if not parsed and plan["tier"] != "minimal":
            logger.warning(
                "Conversational reply incomplete on %s prompt; retrying with minimal prompt",
                plan["tier"],
            )
            parsed = _retry_minimal()
        if parsed and parsed.get("response"):
            return _publish(parsed)
        logger.error("LLM conversational reply stayed truncated after retry; sending a complete fallback")
        return _publish(_fallback_payload())
    except Exception as e:
        logger.error(f"Error calling LLM for conversational response: {e}")
        if _overflow_error(e) and plan["tier"] != "minimal":
            logger.warning("Attempting emergency retry with minimal context...")
            try:
                parsed = _retry_minimal()
                if parsed and parsed.get("response"):
                    return _publish(parsed)
            except Exception as retry_err:
                logger.error(f"Emergency retry also failed: {retry_err}")
        return _publish(_fallback_payload())
