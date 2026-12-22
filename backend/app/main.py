import os
import uuid
import datetime
import logging
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from app.api.webhooks import router as webhooks_router
from app.api.properties import router as properties_router
from app.api.customers import router as customers_router
from app.api.wordpress import router as wordpress_router
from app.api.settings import router as settings_router
from app.api.admin import router as admin_router
from app.api.auth import router as auth_router
from app.api.users import router as users_router
from app.api.transcripts import router as transcripts_router
from app.api.acknowledgements import router as acknowledgements_router
from app.api.documents import router as documents_router
from app.api.recategorize import router as recategorize_router
from app.api.simulator import router as simulator_router
from app.db.models import Base, engine, SessionLocal, User, WorkflowTemplate, Customer, Property, run_schema_migrations
from app.core.security import get_password_hash, require_jwt_secret

logger = logging.getLogger(__name__)

# Fail before touching the database. A missing or blank JWT_SECRET_KEY must
# stop the process even when Postgres is unreachable. There is no fallback key.
require_jwt_secret()

# Initialize database schema and run pgvector migrations
try:
    Base.metadata.create_all(bind=engine)
    run_schema_migrations(engine)
except Exception as e:
    logger.warning(f"Database schema initialization warning: {e}")

app = FastAPI(
    title="Real Estate WhatsApp AI CRM Orchestrator",
    description="Backend orchestration handling Real Estate AI, CRM, Workflows, and RBAC Database Access.",
    version="1.1.0",
)

# Browser origins allowed to call the API. The dashboard is served same-origin
# (nginx proxies /api/), so this only matters for cross-origin browser calls.
# Override/extend with CORS_ALLOW_ORIGINS (comma-separated).
_cors_env = os.getenv("CORS_ALLOW_ORIGINS", "")
CORS_ALLOW_ORIGINS = [o.strip().rstrip("/") for o in _cors_env.split(",") if o.strip()] or [
    "https://database.bentongland.com.my",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOW_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def on_startup():
    """
    Ensure essential tables, default admin user, and initial workflow templates exist.
    """
    try:
        Base.metadata.create_all(bind=engine)
    except Exception as e:
        print(f"Startup table creation notice: {e}")

    db = SessionLocal()
    try:
        # 1. Ensure at least one Admin account exists
        admin_count = db.query(User).filter(User.role == "admin").count()
        if admin_count == 0:
            default_admin_username = os.getenv("ADMIN_DEFAULT_USER", "admin")
            default_admin_email = os.getenv("ADMIN_DEFAULT_EMAIL", "admin@bentongland.com.my")
            default_admin_pass = os.getenv("ADMIN_DEFAULT_PASSWORD")
            if not default_admin_pass:
                logger.error("ADMIN_DEFAULT_PASSWORD environment variable is required!")
                raise ValueError("ADMIN_DEFAULT_PASSWORD must be configured in environment variables")
            
            existing = db.query(User).filter((User.username == default_admin_username) | (User.email == default_admin_email)).first()
            if not existing:
                new_admin = User(
                    id=uuid.uuid4(),
                    username=default_admin_username,
                    email=default_admin_email,
                    hashed_password=get_password_hash(default_admin_pass),
                    full_name="System Administrator",
                    role="admin",
                    is_active=True
                )
                db.add(new_admin)
                db.commit()
                print(f"✅ Created default Admin account: {default_admin_username} ({default_admin_email})")
                
        # 2. Ensure Workflow templates exist and are kept up to date
        from scripts.seed_workflows import seed_workflows
        seed_workflows()

        # 3. Purge dummy/mock properties so only authentic WordPress listings remain
        from scripts.seed_properties import purge_dummy_properties
        purge_dummy_properties()

        # 4. Ensure Customer leads are synced from Chatwoot
        cust_count = db.query(Customer).count()
        if cust_count == 0:
            print("👥 Auto-syncing initial leads from Chatwoot...")
            from app.services.chatwoot import get_all_contacts
            try:
                for p in range(1, 4):
                    contacts = get_all_contacts(page=p)
                    if not contacts: break
                    from app.services.contact_identity import customer_id_from_chatwoot_contact, whatsapp_username
                    for contact in contacts:
                        phone = customer_id_from_chatwoot_contact(contact)
                        if not phone:
                            continue
                        if not db.query(Customer).filter(Customer.id == phone).first():
                            sync_meta = {
                                "chatwoot_contact_id": contact.get("id"),
                                "source": "chatwoot_startup_sync",
                            }
                            if str(phone).startswith("cw:"):
                                sync_meta["phone_missing"] = True
                            username = whatsapp_username(contact)
                            if username:
                                sync_meta["whatsapp_username"] = username
                            db.add(Customer(
                                id=phone,
                                contact_name=contact.get("name") or "WhatsApp Lead",
                                email=contact.get("email"),
                                country="Malaysia" if not str(phone).startswith("cw:") else "Unknown",
                                last_interaction=datetime.datetime.now(datetime.timezone.utc),
                                metadata_json=sync_meta,
                            ))
                db.commit()
            except Exception as sync_err:
                print(f"Chatwoot auto-sync notice: {sync_err}")
    except Exception as e:
        print(f"Startup initialization error: {e}")
        db.rollback()
    finally:
        db.close()

# Register API Routers
app.include_router(auth_router, prefix="/api/v1/auth", tags=["Authentication"])
app.include_router(users_router, prefix="/api/v1/users", tags=["User Management"])
app.include_router(webhooks_router, prefix="/api/v1/webhooks", tags=["Webhooks"])
app.include_router(webhooks_router, prefix="/webhook", tags=["Legacy Webhook"]) # Fallback for legacy webhook URL
app.include_router(wordpress_router, prefix="/api/v1/wordpress", tags=["WordPress"])
app.include_router(wordpress_router, prefix="/api/v1/webhooks/wordpress", tags=["WordPress Webhook"])
app.include_router(properties_router, prefix="/api/v1/properties", tags=["Properties"])
app.include_router(customers_router, prefix="/api/v1/customers", tags=["Customers & Leads"])
app.include_router(settings_router, prefix="/api/v1/settings", tags=["Settings"])
app.include_router(admin_router, prefix="/api/v1/admin", tags=["Workflows & Admin"])
app.include_router(simulator_router, prefix="/api/v1/admin", tags=["Staging simulator"])
app.include_router(transcripts_router)
app.include_router(acknowledgements_router, prefix="/api/v1/acknowledgements", tags=["Viewing Acknowledgements"])
app.include_router(documents_router)
app.include_router(recategorize_router, prefix="/api/v1/recategorize", tags=["Recategorize"])

@app.get("/health")
def health_check():
    return {"status": "ok"}

