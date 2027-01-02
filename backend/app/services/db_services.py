import os
import json
import logging
import re
import socket
from sqlalchemy.orm import Session
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.attributes import flag_modified
from app.db.models import SessionLocal, Customer, Admin, Employee, InteractionLog, Property, User
from app.services.contact_identity import is_synthetic_customer_id

logger = logging.getLogger(__name__)

def get_or_create_customer(phone_number: str, contact_name: str, email: str = None, conversation_id: int = None, metadata: dict = None) -> Customer:
    """
    Checks if a customer exists by phone_number (with normalization). If not, creates one.
    Returns the Customer object.
    """
    db: Session = SessionLocal()
    try:
        if is_synthetic_customer_id(phone_number):
            return _get_or_create_exact_customer(
                db,
                customer_id=str(phone_number).strip(),
                contact_name=contact_name,
                email=email,
                conversation_id=conversation_id,
                metadata=metadata,
            )
        if not phone_number:
            logger.warning("No phone number provided to get_or_create_customer")
            return None
            
        clean_phone = phone_number.replace("+", "").replace(" ", "").replace("-", "").strip()
        customer = db.query(Customer).filter(
            (Customer.id == phone_number) | 
            (Customer.id == clean_phone) | 
            (Customer.id == f"+{clean_phone}") |
            (Customer.id.like(f"%{clean_phone}%"))
        ).first()

        is_staging_env = (
            os.getenv("DB_HOST") == "whatsapp_ai_db_staging"
            or "staging" in os.getenv("REDIS_HOST", "")
            or os.getenv("APP_ENV") == "staging"
            or os.getenv("ENVIRONMENT", "").lower() == "staging"
        )
        staging_inbox = int(os.getenv("STAGING_INBOX_ID", "4"))

        merged_meta = dict(metadata or {})
        if is_staging_env and "inbox_id" not in merged_meta:
            merged_meta["inbox_id"] = staging_inbox
            merged_meta["environment"] = "staging"

        if not customer:
            logger.info(f"Creating new customer: {contact_name} ({phone_number})")
            # Parse country if possible (simple heuristic for Malaysia)
            country = "Malaysia" if phone_number.startswith("+60") or phone_number.startswith("60") else "Unknown"
            customer = Customer(
                id=phone_number,
                country=country,
                contact_name=contact_name,
                email=email,
                conversation_ids=[conversation_id] if conversation_id else [],
                metadata_json=merged_meta
            )
            db.add(customer)
            try:
                db.commit()
                db.refresh(customer)
            except IntegrityError:
                db.rollback()
                logger.warning(f"Customer {phone_number} was created concurrently. Fetching existing.")
                customer = db.query(Customer).filter(
                    (Customer.id == phone_number) | (Customer.id == clean_phone)
                ).first()
                if not customer:
                    return None
        if customer:
            # Update the contact_name if the incoming name is not 'Unknown' or 'John Doe'
            updated = False
            if contact_name and contact_name.lower() not in ["unknown", "john doe"] and customer.contact_name != contact_name:
                logger.info(f"Updating customer name from {customer.contact_name} to {contact_name}")
                customer.contact_name = contact_name
                updated = True
                
            if conversation_id:
                conv_ids = list(customer.conversation_ids or [])
                if conversation_id not in conv_ids:
                    conv_ids.append(conversation_id)
                    customer.conversation_ids = conv_ids
                    flag_modified(customer, "conversation_ids")
                    updated = True
                    
            if merged_meta:
                current_meta = dict(customer.metadata_json or {})
                current_meta.update(merged_meta)
                customer.metadata_json = current_meta
                flag_modified(customer, "metadata_json")
                updated = True

            if updated:
                db.commit()
                db.refresh(customer)
        return customer
    except Exception as e:
        logger.error(f"Error in get_or_create_customer: {e}")
        db.rollback()
        return None
    finally:
        db.close()

def _get_or_create_exact_customer(db, customer_id, contact_name, email, conversation_id, metadata):
    """Phoneless rows are keyed by ``cw:{contact_id}`` and never by a digit LIKE."""
    customer = db.query(Customer).filter(Customer.id == customer_id).first()
    merged_meta = dict(metadata or {})
    merged_meta.setdefault("phone_missing", True)
    if not customer:
        logger.info("Creating phoneless customer kind=chatwoot")
        customer = Customer(
            id=customer_id,
            country="Unknown",
            contact_name=contact_name,
            email=email,
            conversation_ids=[conversation_id] if conversation_id else [],
            metadata_json=merged_meta,
        )
        db.add(customer)
        try:
            db.commit()
            db.refresh(customer)
        except IntegrityError:
            db.rollback()
            customer = db.query(Customer).filter(Customer.id == customer_id).first()
            if not customer:
                return None
    if customer:
        updated = False
        if contact_name and contact_name.lower() not in ["unknown", "john doe"] and customer.contact_name != contact_name:
            customer.contact_name = contact_name
            updated = True
        if conversation_id:
            conv_ids = list(customer.conversation_ids or [])
            if conversation_id not in conv_ids:
                conv_ids.append(conversation_id)
                customer.conversation_ids = conv_ids
                flag_modified(customer, "conversation_ids")
                updated = True
        if merged_meta:
            current_meta = dict(customer.metadata_json or {})
            current_meta.update(merged_meta)
            customer.metadata_json = current_meta
            flag_modified(customer, "metadata_json")
            updated = True
        if updated:
            db.commit()
            db.refresh(customer)
    return customer


def update_customer_by_exact_id(customer_id: str, contact_name: str, email: str = None, conversation_id: int = None, metadata: dict = None) -> Customer:
    """Update one customer by primary key. No digit ``LIKE``."""
    if not customer_id:
        return None
    db: Session = SessionLocal()
    try:
        customer = db.query(Customer).filter(Customer.id == str(customer_id)).first()
        if customer is None:
            return None
        if contact_name and contact_name.lower() not in ["unknown", "john doe"] and customer.contact_name != contact_name:
            customer.contact_name = contact_name
        if email and not customer.email:
            customer.email = email
        if conversation_id:
            conv_ids = list(customer.conversation_ids or [])
            if conversation_id not in conv_ids:
                conv_ids.append(conversation_id)
                customer.conversation_ids = conv_ids
                flag_modified(customer, "conversation_ids")
        if metadata:
            current_meta = dict(customer.metadata_json or {})
            current_meta.update(metadata)
            customer.metadata_json = current_meta
            flag_modified(customer, "metadata_json")
        db.commit()
        db.refresh(customer)
        return customer
    except Exception as exc:
        logger.error("Error in update_customer_by_exact_id: %s", exc)
        db.rollback()
        return None
    finally:
        db.close()


def log_interaction(customer_id: str, message_in: str, message_out: str):
    """
    Logs an interaction between the bot and the customer.
    """
    db: Session = SessionLocal()
    try:
        if not customer_id:
            return
            
        interaction = InteractionLog(
            customer_id=customer_id,
            message_in=message_in,
            message_out=message_out
        )
        db.add(interaction)
        
        # Update last interaction time
        customer = db.query(Customer).filter(Customer.id == customer_id).first()
        if customer:
            customer.last_interaction = interaction.timestamp
            
        db.commit()
    except Exception as e:
        logger.error(f"Error in log_interaction: {e}")
        db.rollback()
    finally:
        db.close()

def normalize_phone_variants(phone_number: str) -> list:
    """
    Normalizes a phone number into all equivalent standard formats:
    - Strips spaces, dashes, dots, parentheses, and WhatsApp suffixes (@s.whatsapp.net, @c.us).
    - Produces variants with and without '+' prefix, and Malaysian local prefix variants.
    """
    if not phone_number:
        return []
    
    clean = str(phone_number).strip().split("@")[0]
    digits_only = "".join(c for c in clean if c.isdigit())
    
    if not digits_only:
        return []
        
    variants = set()
    variants.add(digits_only)
    variants.add(f"+{digits_only}")
    
    # Malaysian regional format expansions:
    # If starts with 601... (Malaysia country code)
    if digits_only.startswith("60") and len(digits_only) >= 11:
        local_my = "0" + digits_only[2:]
        variants.add(local_my)
    # If starts with 01... (Malaysia local number)
    elif digits_only.startswith("01") and len(digits_only) >= 10:
        intl_my = "60" + digits_only[1:]
        variants.add(intl_my)
        variants.add(f"+{intl_my}")

    return list(variants)


def extract_phone_candidates(text: str) -> list:
    """
    Pull Malaysian mobile numbers out of sign text such as '011-651 44931'.
    Groups separated only by spaces or punctuation are joined. A match is a
    local 01x number (10 or 11 digits) or the same number with country code 60.
    """
    if not text:
        return []
    groups = list(re.finditer(r"\d+", text))
    spans = []
    for i in range(len(groups)):
        digits = ""
        for j in range(i, min(i + 5, len(groups))):
            if j > i:
                between = text[groups[j - 1].end():groups[j].start()]
                if between and not re.fullmatch(r"[\s\-.()+]+", between):
                    break
            digits += groups[j].group()
            if _is_malaysian_mobile(digits):
                spans.append((groups[i].start(), groups[j].end(), digits))
    spans.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    chosen = []
    cursor = -1
    seen_starts = set()
    for start, end, digits in spans:
        if start < cursor or start in seen_starts:
            continue
        chosen.append(digits)
        seen_starts.add(start)
        cursor = end
    return chosen


def _is_malaysian_mobile(digits: str) -> bool:
    if digits.startswith("60") and 11 <= len(digits) <= 13:
        return _is_local_malaysian_mobile("0" + digits[2:])
    return _is_local_malaysian_mobile(digits)


def _is_local_malaysian_mobile(digits: str) -> bool:
    return digits.startswith("01") and len(digits) in (10, 11) and digits[2].isdigit()


def levenshtein(left: str, right: str, limit: int = 2) -> int:
    """Edit distance, capped. Callers only care whether the distance is within ``limit``."""
    if left == right:
        return 0
    if abs(len(left) - len(right)) > limit:
        return limit + 1
    previous = list(range(len(right) + 1))
    for i, ca in enumerate(left, 1):
        current = [i]
        row_min = current[0]
        for j, cb in enumerate(right, 1):
            cost = 0 if ca == cb else 1
            current.append(min(
                previous[j] + 1,
                current[j - 1] + 1,
                previous[j - 1] + cost,
            ))
            if current[-1] < row_min:
                row_min = current[-1]
        if row_min > limit:
            return limit + 1
        previous = current
    return previous[-1]


def extract_phone_like_runs(text: str) -> list:
    """Digit runs that look like a phone, including an invalid-length 01x misread.

    Valid mobiles stay in ``extract_phone_candidates``. This wider set is only
    for suppression, never for choosing a listing or a customer id.
    """
    if not text:
        return []
    groups = list(re.finditer(r"\d+", text))
    spans = []
    for i in range(len(groups)):
        digits = ""
        for j in range(i, min(i + 5, len(groups))):
            if j > i:
                between = text[groups[j - 1].end():groups[j].start()]
                if between and not re.fullmatch(r"[\s\-.()+]+", between):
                    break
            digits += groups[j].group()
            if 8 <= len(digits) <= 16 and (digits.startswith("01") or digits.startswith("60")):
                spans.append((groups[i].start(), groups[j].end(), digits))
    spans.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    chosen = []
    cursor = -1
    seen_starts = set()
    for start, end, digits in spans:
        if start < cursor or start in seen_starts:
            continue
        chosen.append(digits)
        seen_starts.add(start)
        cursor = end
    return chosen


_NOTE_PHONE_BREAK = re.compile(r"(?<=\d)(?=[\s\-.()+]*01\d)")


def note_phone_runs(text: str) -> list:
    """Phone-like runs for the handover note, including a 12-digit OCR misread.

    Display only. Listing match and customer identity stay on
    ``extract_phone_candidates``. A later 01x on the same sign is not joined
    onto the previous number, and 10- and 11-digit mobiles are kept too.
    """
    if not text:
        return []
    shielded = _NOTE_PHONE_BREAK.sub(" | ", text)
    found = []
    seen = set()
    for run in extract_phone_like_runs(shielded):
        if run in seen:
            continue
        seen.add(run)
        found.append(run)
    return found


def is_invalid_length_malaysian_01x(digits: str) -> bool:
    """A 01x string that is not a 10- or 11-digit Malaysian mobile."""
    local = "".join(ch for ch in str(digits or "") if ch.isdigit())
    if local.startswith("60") and len(local) > 2:
        local = "0" + local[2:]
    if not (local.startswith("01") and len(local) >= 3 and local[2].isdigit()):
        return False
    return len(local) not in (10, 11)


def _digit_forms(number: str) -> set:
    forms = set()
    for variant in normalize_phone_variants(number or ""):
        digits = "".join(ch for ch in variant if ch.isdigit())
        if not digits:
            continue
        forms.add(digits)
        if digits.startswith("60") and len(digits) > 2:
            forms.add("0" + digits[2:])
        elif digits.startswith("0") and len(digits) > 1:
            forms.add("60" + digits[1:])
    return forms


def within_staff_edit_distance(digits: str, staff_numbers, limit: int = 2) -> bool:
    """True when ``digits`` is within ``limit`` edits of a staff or agent number."""
    left_forms = _digit_forms(digits)
    if not left_forms:
        raw = "".join(ch for ch in str(digits or "") if ch.isdigit())
        left_forms = {raw} if raw else set()
    right_forms = set()
    for number in staff_numbers or []:
        right_forms |= _digit_forms(number)
    for left in left_forms:
        for right in right_forms:
            if levenshtein(left, right, limit) <= limit:
                return True
    return False


def default_suppression_numbers(extra_numbers=None) -> list:
    from app.services.system_prompts import IRENE_MAIN_PHONE, VOON_MAIN_PHONE

    numbers = [IRENE_MAIN_PHONE, VOON_MAIN_PHONE]
    numbers.extend(extra_numbers or [])
    return numbers


def suppressed_phone_like(text: str, staff_numbers) -> bool:
    """Fuzzy staff hit or an invalid-length 01x string. Suppression only."""
    for run in extract_phone_like_runs(text or ""):
        if is_invalid_length_malaysian_01x(run):
            return True
        if within_staff_edit_distance(run, staff_numbers):
            return True
    return False


def reply_quotes_printed_number(reply: str, photo_text: str) -> bool:
    photo_runs = set(extract_phone_like_runs(photo_text or ""))
    photo_runs.update(extract_phone_candidates(photo_text or ""))
    if not photo_runs:
        return False
    reply_runs = set(extract_phone_like_runs(reply or ""))
    reply_runs.update(extract_phone_candidates(reply or ""))
    return bool(photo_runs & reply_runs)


def _postgres_reachable() -> bool:
    host = os.getenv("DB_HOST", os.getenv("POSTGRES_HOST", "postgres"))
    try:
        port = int(os.getenv("DB_PORT", os.getenv("POSTGRES_PORT", "5432")))
    except (TypeError, ValueError):
        port = 5432
    try:
        with socket.create_connection((host, port), timeout=0.25):
            return True
    except OSError:
        return False


def _staff_phone_variants(db: Session) -> set:
    found = set()
    for model in (User, Admin, Employee):
        try:
            rows = db.query(model.phone_number).all()
        except Exception as exc:
            logger.warning("Staff phone lookup failed on %s: %s", getattr(model, "__tablename__", model), exc)
            continue
        for row in rows:
            phone = row[0] if isinstance(row, tuple) else getattr(row, "phone_number", None)
            found.update(normalize_phone_variants(phone or ""))
    return found


def _agent_phone_is_known(db: Session, phone_variants: set) -> bool:
    """True when a painted number is stored on some Property.agent_phone.

    The number identifies our staff. It does not identify one listing: the same
    agent phone is saved on many rows, so returning any of them is arbitrary.
    """
    if not phone_variants:
        return False
    try:
        rows = db.query(Property).filter(Property.agent_phone.isnot(None)).all()
    except Exception as exc:
        logger.warning("Listing phone lookup failed: %s", exc)
        return False
    for prop in rows:
        variants = set(normalize_phone_variants(prop.agent_phone or ""))
        if variants & phone_variants and _is_authentic_listing(prop):
            return True
    return False


def resolve_sign_contact(text: str) -> dict:
    """
    Match phone numbers painted on a sign to staff lines (crm_users, Admin,
    Employee, Irene, and Voon) and to Property.agent_phone. A hit means the
    number is ours. It never selects a listing. No schema change.
    """
    from app.services.system_prompts import IRENE_MAIN_PHONE, VOON_MAIN_PHONE

    phones = extract_phone_candidates(text or "")
    phone_variants = set()
    for phone in phones:
        phone_variants.update(normalize_phone_variants(phone))
    staff_variants = set()
    for seed in (IRENE_MAIN_PHONE, VOON_MAIN_PHONE):
        staff_variants.update(normalize_phone_variants(seed))
    agent_phone_hit = False
    if phone_variants and _postgres_reachable():
        db = SessionLocal()
        try:
            staff_variants |= _staff_phone_variants(db)
            agent_phone_hit = _agent_phone_is_known(db, phone_variants)
        except Exception as exc:
            logger.warning("Sign phone directory lookup failed: %s", exc)
        finally:
            db.close()
    staff_hit = bool(phone_variants & staff_variants) or agent_phone_hit
    if agent_phone_hit:
        source = "agent_phone"
    elif staff_hit:
        source = "staff"
    else:
        source = None
    return {
        "phones": phones,
        "staff_hit": staff_hit,
        "listing": None,
        "source": source,
    }


def get_sender_role(phone_number: str, db: Session = None) -> str:
    """
    Checks the phone number against crm_users (User), with legacy Admin and Employee tables as fallback.
    Returns 'admin', 'agent', 'employee', 'viewer', or 'customer'.
    Only active accounts (is_active=True) in crm_users are granted non-customer roles.
    """
    if not phone_number or is_synthetic_customer_id(phone_number):
        return "customer"

    close_db = False
    if db is None:
        db = SessionLocal()
        close_db = True
    try:
        variants = normalize_phone_variants(phone_number)
        if not variants:
            return "customer"
            
        # 1. Primary Lookup: crm_users table (active users)
        crm_user = db.query(User).filter(
            User.phone_number.in_(variants),
            User.is_active == True
        ).first()
        
        if crm_user and crm_user.role:
            role = crm_user.role.strip().lower()
            if role in ["admin", "agent", "employee", "viewer"]:
                return role
                
        # 2. Legacy fallback: admins table
        is_admin = db.query(Admin).filter(Admin.phone_number.in_(variants)).first()
        if is_admin:
            return "admin"
            
        # 3. Legacy fallback: employees table
        is_employee = db.query(Employee).filter(Employee.phone_number.in_(variants)).first()
        if is_employee:
            return "employee"
            
        return "customer"
    except Exception as e:
        logger.error(f"Error checking sender role for {phone_number}: {e}")
        return "customer"
    finally:
        if close_db:
            db.close()


def get_active_crm_user_by_phone(phone_number: str):
    """
    Retrieves the active User object from crm_users matching phone variants.
    """
    db: Session = SessionLocal()
    try:
        variants = normalize_phone_variants(phone_number)
        if not variants:
            return None
        return db.query(User).filter(
            User.phone_number.in_(variants),
            User.is_active == True
        ).first()
    except Exception as e:
        logger.error(f"Error fetching crm_user by phone {phone_number}: {e}")
        return None
    finally:
        db.close()


def get_active_agents_and_employees() -> list:
    """
    Queries all active agents and employees from crm_users.
    """
    db: Session = SessionLocal()
    try:
        return db.query(User).filter(
            User.is_active == True,
            User.role.in_(["agent", "employee"])
        ).all()
    except Exception as e:
        logger.error(f"Error querying active agents and employees: {e}")
        return []
    finally:
        db.close()


_RENT_TITLE = re.compile(r"for rent|untuk disewa|\bdisewa\b|出租|招租", re.IGNORECASE)
_SALE_TITLE = re.compile(r"for sale|untuk dijual|\bdijual\b|出售", re.IGNORECASE)


def _positive_amount(value) -> bool:
    try:
        return value is not None and value != "" and float(value) > 0
    except (TypeError, ValueError):
        return False


def listing_offer(item: dict) -> str:
    """sale, rent, both, or empty when the listing does not say."""
    if not isinstance(item, dict):
        return ""
    status = str(item.get("status") or item.get("listing_status") or item.get("transaction") or "")
    title = str(item.get("title") or "")
    blob = f"{status} {title}"
    rent = bool(_RENT_TITLE.search(blob) or re.search(r"for rent", status, re.IGNORECASE))
    sale = bool(_SALE_TITLE.search(blob) or re.search(r"for sale", status, re.IGNORECASE))
    if rent and sale:
        return "both"
    if rent:
        return "rent"
    if sale:
        return "sale"
    return ""


def wanted_listing_transaction(criteria: dict) -> str:
    criteria = criteria if isinstance(criteria, dict) else {}
    explicit = str(criteria.get("transaction") or "").strip().lower()
    if explicit in {"sale", "rent"}:
        return explicit
    role = str(criteria.get("role") or criteria.get("customer_category") or "").strip().lower()
    if role in {"tenant", "renter"}:
        return "rent"
    if role in {"buyer", "sale"}:
        return "sale"
    blob = " ".join(str(criteria.get(key) or "") for key in ("query_text", "raw_text", "enquiry")).lower()
    if re.search(r"\b(?:rent|sewa|disewa|menyewa|tenant)\b|untuk disewa|租(?!金)", blob) and not re.search(
        r"\b(?:buy|beli|membeli|sale|jual|sewakan)\b|买", blob
    ):
        return "rent"
    if re.search(r"\b(?:buy|beli|buyer|sale)\b|买", blob):
        return "sale"
    return ""


def filter_listings_to_town(listings: list, town) -> list:
    """Keep a listing only when its own town, area, title, or corpus names the searched town."""
    wanted = str(town or "").strip()
    if not wanted or wanted.lower() in {"none", "null", "all", "any"}:
        return list(listings or [])
    kept = []
    needle = wanted.lower()
    for item in listings or []:
        if not isinstance(item, dict):
            continue
        blob = " ".join(
            str(item.get(key) or "")
            for key in ("city", "area", "state", "street_address", "title", "search_corpus_markdown")
        ).lower()
        if needle in blob:
            kept.append(item)
    kept.sort(key=lambda item: 0 if _listing_town_is_exact(item, needle) else 1)
    return kept


def _listing_town_is_exact(item: dict, needle: str) -> bool:
    """True when the listing's own city or area is the searched town."""
    city = str(item.get("city") or "").strip().lower()
    area = str(item.get("area") or "").strip().lower()
    return city == needle or area == needle or needle in city.split() or needle in area.split()


def filter_listings_for_enquiry(listings: list, criteria: dict) -> list:
    """Keep listings that match sale/rent intent and have a usable price.

    Buyer searches skip a listing whose sale price is missing or not above zero.
    """
    wanted = wanted_listing_transaction(criteria or {})
    kept = []
    for item in listings or []:
        if not isinstance(item, dict):
            continue
        offer = listing_offer(item)
        if wanted == "sale" and offer == "rent":
            continue
        if wanted == "rent" and offer == "sale":
            continue
        if wanted == "rent":
            if not (
                _positive_amount(item.get("monthly_rental_income_myr"))
                or _positive_amount(item.get("price"))
                or _positive_amount(item.get("asking_price_myr"))
            ):
                continue
        elif not (
            _positive_amount(item.get("asking_price_myr"))
            or _positive_amount(item.get("price"))
        ):
            continue
        kept.append(item)
    return kept


def search_properties(criteria: dict, limit: int = 10) -> list:
    """
    Search the Property table based on extracted criteria (location, property_type, max_price).
    Only returns properties that are currently Available, For Sale, or For Rent.
    """
    db: Session = SessionLocal()
    try:
        query = db.query(Property).filter(
            Property.listing_status.in_(["Available", "For Sale", "For Rent"]),
            ~Property.title.ilike("test%"),
            ~Property.title.ilike("dummy%"),
            or_(
                Property.asking_price_myr > 0,
                Property.monthly_rental_income_myr > 0
            )
        )
        
        location = criteria.get("location")
        if location and str(location).lower() not in ["none", "null", "all"]:
            search_loc = f"%{location}%"
            query = query.filter(or_(
                Property.city.ilike(search_loc),
                Property.state.ilike(search_loc),
                Property.street_address.ilike(search_loc),
                Property.title.ilike(search_loc),
                Property.search_corpus_markdown.ilike(search_loc)
            ))
            
        property_type = criteria.get("property_type")
        category = criteria.get("category") or criteria.get("property_category")
        if not category and property_type:
            pt_lower = str(property_type).lower()
            if any(k in pt_lower for k in ["semi d", "semi-d", "house", "terrace", "bungalow", "condo", "apartment", "residential", "home"]):
                category = "residential"
            elif any(k in pt_lower for k in ["shop", "commercial", "office", "retail"]):
                category = "commercial"
            elif any(k in pt_lower for k in ["factory", "warehouse", "industrial", "kilang"]):
                category = "industrial"
            elif any(k in pt_lower for k in ["land", "durian", "orchard", "agricultural"]):
                category = "agricultural"

        is_hybrid = criteria.get("is_hybrid", False)

        if is_hybrid:
            # Query for dual-purpose properties (shop-house, rumah kedai, mixed commercial/residential, live-work)
            query = query.filter(or_(
                Property.title.ilike("%kedai%"),
                Property.title.ilike("%shop%"),
                Property.title.ilike("%mixed%"),
                Property.title.ilike("%live-work%"),
                Property.property_type_sub.ilike("%kedai%"),
                Property.property_type_sub.ilike("%shop%"),
                Property.property_type_sub.ilike("%mixed%"),
                Property.search_corpus_markdown.ilike("%rumah kedai%"),
                Property.search_corpus_markdown.ilike("%shop-house%"),
                Property.search_corpus_markdown.ilike("%shophouse%")
            ))
        elif property_type and str(property_type).lower() not in ["none", "null", "all"]:
            search_type = f"%{property_type}%"
            query = query.filter(or_(
                Property.title.ilike(search_type),
                Property.search_corpus_markdown.ilike(search_type),
                Property.property_type_sub.ilike(search_type)
            ))

        # Strict category isolation: Never match commercial/industrial properties for residential searches
        if category and str(category).lower() not in ["none", "null", "all"]:
            cat_lower = str(category).lower()
            if cat_lower == "residential":
                query = query.filter(
                    ~Property.property_type_sub.ilike("%commercial%"),
                    ~Property.property_type_sub.ilike("%shop%"),
                    ~Property.property_type_sub.ilike("%factory%"),
                    ~Property.property_type_sub.ilike("%warehouse%"),
                    ~Property.property_type_sub.ilike("%industrial%"),
                    ~Property.title.ilike("%commercial%"),
                    ~Property.title.ilike("%shop%"),
                    ~Property.title.ilike("%factory%"),
                    ~Property.title.ilike("%warehouse%")
                )
            elif cat_lower == "commercial":
                query = query.filter(
                    ~Property.property_type_sub.ilike("%residential%"),
                    ~Property.property_type_sub.ilike("%house%"),
                    ~Property.title.ilike("%house%")
                )
            elif cat_lower == "industrial":
                query = query.filter(or_(
                    Property.property_type_sub.ilike("%industrial%"),
                    Property.property_type_sub.ilike("%factory%"),
                    Property.property_type_sub.ilike("%warehouse%"),
                    Property.title.ilike("%industrial%"),
                    Property.title.ilike("%factory%"),
                    Property.title.ilike("%warehouse%")
                ))
            elif cat_lower == "agricultural":
                query = query.filter(or_(
                    Property.property_type_sub.ilike("%land%"),
                    Property.property_type_sub.ilike("%orchard%"),
                    Property.property_type_sub.ilike("%agricultural%"),
                    Property.title.ilike("%land%"),
                    Property.title.ilike("%durian%"),
                    Property.title.ilike("%orchard%")
                ))

        min_power_amp = criteria.get("min_power_amp")
        if min_power_amp:
            try:
                min_amp_val = int(min_power_amp)
                if min_amp_val > 0:
                    query = query.filter(Property.power_supply_amp >= min_amp_val)
            except (ValueError, TypeError):
                pass
            
        max_price = criteria.get("max_price")
        if max_price:
            try:
                max_price_float = float(max_price)
                if max_price_float > 0:
                    query = query.filter(Property.asking_price_myr <= max_price_float)
            except (ValueError, TypeError):
                pass
                
        # In-DB pgvector cosine distance ranking if query_text is present
        query_text = criteria.get("query_text") or criteria.get("raw_text")
        vector_ordered = False
        if query_text:
            try:
                from app.services.embeddings import generate_embedding
                q_vec = generate_embedding(str(query_text))
                if q_vec is not None:
                    try:
                        # Utilize PostgreSQL pgvector <=> cosine distance operator
                        query = query.filter(Property.embedding_overview.isnot(None))
                        query = query.order_by(Property.embedding_overview.op('<=>')(q_vec))
                        vector_ordered = True
                    except Exception as vec_err:
                        logger.warning(f"In-DB vector search sort fallback: {vec_err}")
            except Exception as emb_err:
                logger.warning(f"Vector embedding generation fallback: {emb_err}")

        if not vector_ordered:
            query = query.order_by(Property.last_updated_at.desc())

        results = query.limit(max(limit * 3, limit)).all()
        found = [
            {
                "id": str(p.id),
                "title": p.title,
                "price": p.asking_price_myr,
                "asking_price_myr": p.asking_price_myr,
                "monthly_rental_income_myr": p.monthly_rental_income_myr,
                "city": p.city,
                "area": p.area,
                "state": p.state,
                "acres": p.land_area_acres,
                "land_area_acres": p.land_area_acres,
                "land_area_sqft": p.land_area_sqft,
                "built_up_area_sqft": p.built_up_area_sqft,
                "search_corpus_markdown": p.search_corpus_markdown,
                "property_type_sub": p.property_type_sub,
                "property_category": p.property_category or [],
                "power_supply_amp": p.power_supply_amp,
                "status": p.listing_status,
                "listing_status": p.listing_status,
                "url": p.source_url or f"https://bentongland.com.my/land/{p.id}",
                "image_urls": p.image_urls or []
            }
            for p in results
        ]
        found = filter_listings_for_enquiry(found, criteria or {})
        found = filter_listings_to_town(found, (criteria or {}).get("location"))
        return found[:limit]
    except Exception as e:
        logger.error(f"Error searching properties: {e}")
        return []
    finally:
        db.close()


import re

def _clean_search_tokens(text: str) -> list:
    """Helper to extract meaningful keywords for property matching."""
    # Strip common filler phrases
    fillers = [
        "can i get some information about", "can i get info about", "information about",
        "do you have some pictures for it", "do you have pictures for", "do you have photos for",
        "i would like some pictures for it", "send me photos of", "send me pictures of",
        "is this still available", "is it available", "how much is", "what is the price of",
        "good day", "good morning", "good afternoon", "good evening", "gd afternoon", "gd morning",
        "hello", "hi", "for sale", "for rent", "please", "thank you", "thanks"
    ]
    cleaned = text.lower()
    for filler in fillers:
        cleaned = cleaned.replace(filler, " ")
    # Keep alphanumeric tokens with length >= 2
    tokens = re.findall(r'[a-zA-Z0-9\-]+', cleaned)
    stop_words = {
        "the", "a", "an", "at", "in", "on", "of", "and", "or", "to", "for", "is", "it", "with",
        "this", "that", "some", "any", "test", "testing", "dummy", "sample", "are", "you", "your",
        "from", "have", "has", "had", "not", "but", "what", "which", "who", "whom", "whose", "where",
        "when", "why", "how", "all", "each", "every", "both", "few", "more", "most", "other", "such",
        "only", "own", "same", "than", "too", "very", "can", "will", "just", "should", "now", "also",
        "agent", "agents", "broker", "brokers", "property", "properties", "hartanah", "ejen",
        "land", "tanah", "house", "rumah", "shop", "kedai", "unit", "units", "lot", "lots",
        "info", "information", "details", "detail", "talked", "send", "sent", "piece", "about",
        "morning", "afternoon", "evening", "night", "day", "today", "tomorrow", "yesterday",
        "irene", "leong", "miss", "mrs", "mr", "ms", "mdm", "encik", "puan", "tuan", "dato", "datuk",
        "owner", "seller", "buyer", "tenant", "landlord", "client", "customer", "person", "personal",
        "buy", "buying", "sell", "selling", "rent", "renting", "lease", "leasing", "looking", "want",
        "need", "help", "ask", "asking", "price", "harga", "budget", "bajet", "rm", "myr",
        "bentong", "pahang", "raub", "karak", "kuantan", "temerloh", "mentakab", "cheroh", "tras",
        "lanchang", "maran", "triang", "janda", "baik", "bukit", "tinggi", "kota", "bharu", "kelantan",
        "geran", "grant", "title", "document", "photo", "photos", "picture", "pictures", "image", "images",
        "ada", "tak", "saya", "nak", "cari", "mau", "dia", "awak", "kami", "mereka", "ini", "itu",
        "ke", "di", "dari", "dan", "atau", "apa", "siapa", "bila", "mana", "bagaimana", "kerja", "kosong", "part", "time"
    }
    return [t for t in tokens if t not in stop_words and len(t) > 2]


def _is_authentic_listing(p: Property) -> bool:
    """Validates that a property is an authentic active listing, not a dummy or zero-price test record."""
    if not p or not p.title:
        return False
    title_lower = p.title.strip().lower()
    if title_lower in ["test", "testing", "dummy", "sample"] or title_lower.startswith("test ") or title_lower.startswith("dummy "):
        return False
    has_price = (p.asking_price_myr is not None and p.asking_price_myr > 0)
    has_rent = (p.monthly_rental_income_myr is not None and p.monthly_rental_income_myr > 0)
    if not has_price and not has_rent:
        return False
    return True


def find_matching_property(text: str) -> dict:
    """
    Scans incoming customer message for property mentions, URLs, or location/type keywords.
    Matches against authentic properties in the PostgreSQL database.
    Returns structured property dict or None.
    """
    if not text or len(text.strip()) < 3:
        return None
        
    raw_clean = text.strip().lower()
    if raw_clean in ["test", "testing", "sample", "dummy"]:
        return None

    db: Session = SessionLocal()
    try:
        raw_text = text.strip()
        
        # 1. Direct URL match if user pasted a link
        url_match = re.search(r'https?://[^\s]+', raw_text)
        if url_match:
            url_str = url_match.group(0).rstrip('/')
            p = db.query(Property).filter(Property.source_url.ilike(f"%{url_str}%")).first()
            if p and _is_authentic_listing(p):
                return _format_property_dict(p)
            # Try matching by slug
            slug = url_str.split('/')[-1]
            if slug:
                p = db.query(Property).filter(Property.source_url.ilike(f"%{slug}%")).first()
                if p and _is_authentic_listing(p):
                    return _format_property_dict(p)

        # 2. Exact Title Match (Case-insensitive)
        exact_match = db.query(Property).filter(Property.title.ilike(f"{raw_text}")).first()
        if exact_match and _is_authentic_listing(exact_match):
            return _format_property_dict(exact_match)

        # Extract meaningful specific tokens (excluding generic conversational/location/role words)
        tokens = _clean_search_tokens(raw_text)
        unique_tokens = list(dict.fromkeys(tokens))

        # 3. Substring Title Match (only if message is a specific listing phrase with >= 2 meaningful tokens)
        if len(raw_text) >= 15 and len(unique_tokens) >= 2 and "\n" not in raw_text:
            substr_match = db.query(Property).filter(
                or_(
                    Property.title.ilike(f"%{raw_text}%"),
                    Property.source_url.ilike(f"%{raw_text.lower().replace(' ', '-')}%")
                )
            ).first()
            if substr_match and _is_authentic_listing(substr_match):
                return _format_property_dict(substr_match)

        # 4. Word-Boundary Token Overlap Scoring
        if not unique_tokens or len(unique_tokens) < 2:
            return None

        # Build query for properties containing any of the major tokens
        token_filters = [Property.title.ilike(f"%{token}%") for token in unique_tokens]
        candidates = db.query(Property).filter(or_(*token_filters)).all()
        candidates = [p for p in candidates if _is_authentic_listing(p)]

        best_prop = None
        highest_score = 0
        best_title_hits = 0

        for prop in candidates:
            title_lower = (prop.title or "").lower()
            prop_url = (prop.source_url or "").lower()
            city_lower = (prop.city or "").lower()
            street_lower = (prop.street_address or "").lower()
            corpus_lower = (prop.search_corpus_markdown or "").lower()

            score = 0
            title_hits = 0
            for token in unique_tokens:
                word_pat = rf'\b{re.escape(token)}\b'
                if re.search(word_pat, title_lower):
                    score += 4
                    title_hits += 1
                elif token in prop_url:
                    score += 3
                    title_hits += 1
                elif re.search(word_pat, street_lower) or re.search(word_pat, city_lower):
                    score += 2
                elif re.search(word_pat, corpus_lower):
                    score += 1

            if (score > highest_score) or (score == highest_score and title_hits > best_title_hits):
                highest_score = score
                best_title_hits = title_hits
                best_prop = prop

        # Require at least 2 distinct specific title/URL token matches and score >= 8
        min_required_score = max(8, min(len(unique_tokens) * 3, 10))
        if highest_score >= min_required_score and best_title_hits >= 2 and best_prop:
            return _format_property_dict(best_prop)

        return None
    except Exception as e:
        logger.error(f"Error in find_matching_property: {e}")
        return None
    finally:
        db.close()


import math

def _cosine_similarity(vec_a, vec_b) -> float:
    """Computes cosine similarity between two float vectors."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def hybrid_categorized_search(query_text: str, criteria: dict = None, limit: int = 5) -> list:
    """
    Executes hybrid multi-aspect search combining SQL hard filters with
    5-aspect vector embeddings (Location, Specs, Features, Suitability, Overview).
    """
    from app.services.embeddings import generate_embedding
    criteria = criteria or {}
    db: Session = SessionLocal()
    try:
        query = db.query(Property).filter(
            Property.listing_status.in_(["Available", "For Sale", "For Rent"])
        )
        
        # Hard SQL filtering
        max_price = criteria.get("max_price")
        if max_price:
            try:
                mp = float(max_price)
                if mp > 0:
                    query = query.filter(Property.asking_price_myr <= mp * 1.15)
            except:
                pass
                
        city = criteria.get("city") or criteria.get("location")
        if city and str(city).lower() not in ["none", "null", "all"]:
            query = query.filter(or_(
                Property.city.ilike(f"%{city}%"),
                Property.state.ilike(f"%{city}%"),
                Property.area.ilike(f"%{city}%"),
                Property.title.ilike(f"%{city}%")
            ))
            
        candidates = query.all()
        if not candidates:
            return []
            
        # Generate query vector
        q_vec = generate_embedding(query_text)
        if not q_vec:
            # Fallback to token matching
            return search_properties(criteria, limit=limit)
            
        scored = []
        for p in candidates:
            # Multi-aspect cosine similarity
            sim_loc = _cosine_similarity(q_vec, p.embedding_location) if p.embedding_location else 0.0
            sim_specs = _cosine_similarity(q_vec, p.embedding_specs) if p.embedding_specs else 0.0
            sim_feat = _cosine_similarity(q_vec, p.embedding_features) if p.embedding_features else 0.0
            sim_suit = _cosine_similarity(q_vec, p.embedding_suitability) if p.embedding_suitability else 0.0
            sim_over = _cosine_similarity(q_vec, p.embedding_overview) if p.embedding_overview else 0.0
            
            # Weighted aggregate score
            total_score = (0.25 * sim_loc) + (0.25 * sim_specs) + (0.25 * sim_feat) + (0.15 * sim_suit) + (0.10 * sim_over)
            scored.append((total_score, p))
            
        scored.sort(key=lambda x: x[0], reverse=True)
        return [_format_property_dict(p) for score, p in scored[:limit]]
    except Exception as e:
        logger.error(f"Error in hybrid_categorized_search: {e}")
        return search_properties(criteria, limit=limit)
    finally:
        db.close()


def find_similar_properties(property_id: str = None, city: str = None, category: list = None,
                            target_price: float = None, max_price: float = None, min_acres: float = None,
                            exclude_id: str = None, limit: int = 3) -> list:
    """
    Finds similar active properties based on reference property, location, category, and budget.
    Utilizes vector cosine similarity when embeddings exist.
    """
    db: Session = SessionLocal()
    try:
        ref_prop = None
        if property_id:
            ref_prop = db.query(Property).filter(Property.id == property_id).first()
            if ref_prop:
                city = city or ref_prop.city
                category = category or ref_prop.property_category
                target_price = target_price or ref_prop.asking_price_myr

        query = db.query(Property).filter(
            Property.listing_status.in_(["Available", "For Sale", "For Rent"])
        )

        exclude = exclude_id or (str(ref_prop.id) if ref_prop else None)
        if exclude:
            query = query.filter(Property.id != exclude)

        if max_price and max_price > 0:
            query = query.filter(Property.asking_price_myr <= max_price)

        candidates = query.all()
        if not candidates:
            return []

        scored_candidates = []
        for p in candidates:
            score = 0
            
            # If reference property has embeddings, calculate dense cosine similarity
            if ref_prop and ref_prop.embedding_features and p.embedding_features:
                feat_sim = _cosine_similarity(ref_prop.embedding_features, p.embedding_features)
                spec_sim = _cosine_similarity(ref_prop.embedding_specs, p.embedding_specs) if ref_prop.embedding_specs and p.embedding_specs else 0.0
                score += (feat_sim * 40) + (spec_sim * 30)
            else:
                # Category Match
                if category:
                    cat_list = category if isinstance(category, list) else [str(category)]
                    p_cat_list = p.property_category if isinstance(p.property_category, list) else [str(p.property_category or "")]
                    if any(any(c.lower() in pc.lower() for pc in p_cat_list) for c in cat_list):
                        score += 30

            # City Match
            if city and p.city and city.lower() in p.city.lower():
                score += 25
            elif city and p.state and city.lower() in p.state.lower():
                score += 10

            # Price Proximity (within +/- 35% of target price)
            if target_price and target_price > 0 and p.asking_price_myr and p.asking_price_myr > 0:
                price_diff_ratio = abs(p.asking_price_myr - target_price) / target_price
                if price_diff_ratio <= 0.20:
                    score += 20
                elif price_diff_ratio <= 0.35:
                    score += 10
                elif price_diff_ratio <= 0.50:
                    score += 5

            scored_candidates.append((score, p))

        # Sort by score descending
        scored_candidates.sort(key=lambda x: (x[0], x[1].last_updated_at or x[1].scraped_at), reverse=True)

        results = []
        for score, p in scored_candidates[:limit]:
            results.append(_format_property_dict(p))
            
        return results
    except Exception as e:
        logger.error(f"Error in find_similar_properties: {e}")
        return []
    finally:
        db.close()


def _format_property_dict(p: Property) -> dict:
    """Standardizes property model to a rich dictionary representation."""
    return {
        "id": str(p.id),
        "title": p.title,
        "price": p.asking_price_myr,
        "monthly_rental": p.monthly_rental_income_myr,
        "price_per_acre": p.price_per_acre_myr,
        "price_per_sqft": p.price_per_sqft_myr,
        "yield_pct": p.implied_yield_pct,
        "city": p.city,
        "state": p.state,
        "area": p.area,
        "street_address": p.street_address,
        "property_category": p.property_category or [],
        "property_type_sub": p.property_type_sub,
        "acres": p.land_area_acres,
        "sqft": p.built_up_area_sqft or p.land_area_sqft,
        "tenure": p.tenure_type,
        "zoning": p.zoning_type,
        "title_status": p.title_status,
        "crop_types": p.crop_types or [],
        "tree_count": p.tree_count_estimate,
        "tree_age": p.tree_age_years,
        "harvest_readiness": p.harvest_readiness,
        "topography": p.topography,
        "water_sources": p.water_source_types or [],
        "has_natural_stream": p.has_natural_stream,
        "has_pond": p.has_pond,
        "is_flood_free": p.is_flood_free,
        "power_supply_amp": p.power_supply_amp,
        "road_access": p.road_access_quality,
        "is_fenced": p.is_fenced,
        "status": p.listing_status or "Available",
        "url": p.source_url or f"https://bentongland.com.my/land/{p.id}",
        "image_urls": p.image_urls or [],
        "key_highlights": p.key_highlights or [],
        "description": p.search_corpus_markdown or ""
    }

