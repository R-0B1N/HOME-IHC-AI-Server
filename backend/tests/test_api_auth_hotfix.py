"""API authentication hotfix.

Runs under the deploy gate (`python -m unittest tests/test_*.py`). Database
cases skip when Postgres is unreachable so a runner without a database still
loads. Webhook, WordPress, SSRF, CORS and JWT startup cases do not need a
database.

Unsigned WordPress and Chatwoot/WhatsApp webhooks are accepted when their
allow-unsigned env var is absent. Tests cover that default and the explicit
off mode.
"""
import hashlib
import hmac
import importlib
import json
import os
import subprocess
import sys
import unittest
import urllib.parse
import uuid
from unittest.mock import MagicMock, patch

# Before app import, in case this module is loaded without tests/__init__.py.
os.environ.setdefault("JWT_SECRET_KEY", "local-test-only")

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.main import app
from app.db.models import SessionLocal, User, WorkflowTemplate
from app.core.security import (
    create_access_token,
    get_password_hash,
    generate_link_token,
    unsigned_webhook_allowed,
    verify_link_token,
)
from app.api.documents import check_proxy_target

C = "0000000001"
GOOD = "https://inbox.bentongland.com.my/rails/active_storage/blobs/proxy/abc/Plan.pdf"
_CLIENT = None


def client():
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = TestClient(app)
    return _CLIENT


def _db_up():
    try:
        db = SessionLocal()
        try:
            db.execute(text("SELECT 1"))
            return True
        finally:
            db.close()
    except Exception:
        return False


def open_routes(step_id):
    return [
        ("get", "/api/v1/customers", {}),
        ("get", "/api/v1/customers?environment=staging", {}),
        ("get", f"/api/v1/customers/{C}", {}),
        ("post", "/api/v1/customers", {"json": {"phone_number": "0000000002", "contact_name": "x"}}),
        ("put", f"/api/v1/customers/{C}", {"json": {"contact_name": "x"}}),
        ("post", f"/api/v1/customers/{C}/migrate", {"json": {"new_phone_number": "0000000003"}}),
        ("delete", f"/api/v1/customers/{C}", {}),
        ("post", "/api/v1/customers/sync-chatwoot", {}),
        ("get", "/api/v1/conversations/1/transcript.pdf", {}),
        ("post", "/api/v1/conversations/1/send-transcript-whatsapp", {}),
        ("get", "/api/v1/documents/view/1", {}),
        ("get", "/api/v1/documents/proxy", {"params": {"url": "https://inbox.bentongland.com.my/rails/active_storage/x"}}),
        ("get", "/api/v1/documents/proxy/a.pdf", {"params": {"url": "https://inbox.bentongland.com.my/rails/active_storage/x"}}),
        ("get", "/api/v1/acknowledgements", {}),
        ("get", "/api/v1/acknowledgements/1", {}),
        ("post", "/api/v1/acknowledgements/generate", {"json": {"customer_id": C}}),
        ("patch", "/api/v1/acknowledgements/1/status", {"json": {"status": "SIGNED"}}),
        ("patch", "/api/v1/acknowledgements/1/reschedule", {"json": {"new_viewing_date": "2026-12-20T10:00:00"}}),
        ("get", "/api/v1/acknowledgements/1/download", {}),
        ("get", "/api/v1/properties", {}),
        ("post", "/api/v1/properties", {"json": {"title": "x"}}),
        ("get", "/api/v1/properties/sync-status", {}),
        ("get", "/api/v1/properties/embeddings/summary", {}),
        ("post", "/api/v1/properties/embeddings/query-search", {"json": {"query": "land"}}),
        ("put", "/api/v1/properties/1", {"json": {"title": "x"}}),
        ("delete", "/api/v1/properties/1", {}),
        ("post", "/api/v1/properties/cleanup-dummy", {}),
        ("post", "/api/v1/properties/seed-defaults", {}),
        ("post", "/api/v1/properties/sync-wordpress", {}),
        ("get", "/api/v1/admin/workflows", {}),
        ("get", "/api/v1/admin/workflows/BUYER", {}),
        ("put", f"/api/v1/admin/workflows/{step_id}", {"json": {"step_name": "nope"}}),
        ("post", "/api/v1/admin/workflows/seed", {}),
        ("get", "/api/v1/settings/ai-status", {}),
        ("post", "/api/v1/settings/ai-status", {"json": {"enabled": True}}),
        ("get", "/api/v1/settings/followup-status", {}),
        ("post", "/api/v1/settings/followup-status", {"json": {"enabled": True}}),
    ]


class TestUnsignedFlag(unittest.TestCase):
    def test_absent_blank_and_on_allow_unsigned(self):
        name = "WEBHOOK_ALLOW_UNSIGNED"
        saved = os.environ.get(name)
        try:
            os.environ.pop(name, None)
            self.assertTrue(unsigned_webhook_allowed(name))
            os.environ[name] = "   "
            self.assertTrue(unsigned_webhook_allowed(name))
            for value in ("1", "true", "yes", "on", "TRUE"):
                os.environ[name] = value
                self.assertTrue(unsigned_webhook_allowed(name), value)
        finally:
            if saved is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = saved

    def test_explicit_off_and_typo_reject_unsigned(self):
        name = "WORDPRESS_WEBHOOK_ALLOW_UNSIGNED"
        saved = os.environ.get(name)
        try:
            for value in ("0", "false", "no", "off", "maybe"):
                os.environ[name] = value
                self.assertFalse(unsigned_webhook_allowed(name), value)
        finally:
            if saved is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = saved


class TestJwtStartup(unittest.TestCase):
    def _import_main(self, env_secret):
        env = dict(os.environ, DB_HOST=os.getenv("DB_HOST", "127.0.0.1"), PYTHONPATH=".")
        if env_secret is None:
            env.pop("JWT_SECRET_KEY", None)
        else:
            env["JWT_SECRET_KEY"] = env_secret
        return subprocess.run(
            [sys.executable, "-c", "import app.main"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        )

    def test_startup_fails_without_jwt_secret(self):
        res = self._import_main(None)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("JWT_SECRET_KEY", res.stderr)
        self.assertIn("missing or blank", res.stderr)
        self.assertIn("no built-in or hardcoded fallback", res.stderr)

    def test_startup_fails_with_blank_jwt_secret(self):
        res = self._import_main("   ")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("JWT_SECRET_KEY", res.stderr)
        self.assertIn("missing or blank", res.stderr)

    def test_startup_ok_with_jwt_secret(self):
        res = self._import_main("local-test-only")
        self.assertEqual(res.returncode, 0, res.stderr[-800:])

    def test_no_hardcoded_fallback_in_source(self):
        import app.core.security as sec
        with open(sec.__file__, encoding="utf-8") as handle:
            src = handle.read()
        self.assertNotIn("real-estate-crm-ai-secret-key", src)


class TestWebhookModes(unittest.TestCase):
    """Chatwoot and WhatsApp: default allows unsigned; explicit off rejects; a set secret is always checked."""

    def setUp(self):
        self._saved = {
            k: os.environ.get(k)
            for k in ("CHATWOOT_WEBHOOK_SECRET", "WHATSAPP_APP_SECRET", "WEBHOOK_ALLOW_UNSIGNED")
        }

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        import app.api.webhooks as wh
        importlib.reload(wh)

    def _load(self, **env):
        for key in ("CHATWOOT_WEBHOOK_SECRET", "WHATSAPP_APP_SECRET", "WEBHOOK_ALLOW_UNSIGNED"):
            os.environ.pop(key, None)
        for key, value in env.items():
            os.environ[key] = value
        import app.api.webhooks as wh
        return importlib.reload(wh)

    def test_whatsapp_unsigned_accepted_when_flag_absent(self):
        self._load()
        with self.assertLogs("app.api.webhooks", level="WARNING") as logs:
            response = client().post("/api/v1/webhooks/whatsapp", json={"entry": []})
        self.assertNotEqual(response.status_code, 403)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(any("unsigned WhatsApp" in line for line in logs.output))
        self.assertFalse(any("WHATSAPP_APP_SECRET is" in line and "secret-value" in line for line in logs.output))

    def test_whatsapp_unsigned_accepted_when_flag_explicitly_on(self):
        self._load(WEBHOOK_ALLOW_UNSIGNED="1")
        response = client().post("/api/v1/webhooks/whatsapp", json={"entry": []})
        self.assertEqual(response.status_code, 200)

    def test_whatsapp_fails_closed_when_flag_off(self):
        self._load(WEBHOOK_ALLOW_UNSIGNED="0")
        response = client().post("/api/v1/webhooks/whatsapp", json={"entry": []})
        self.assertEqual(response.status_code, 403)

    def test_chatwoot_unsigned_accepted_when_flag_absent(self):
        self._load()
        with self.assertLogs("app.api.webhooks", level="WARNING") as logs:
            response = client().post("/api/v1/webhooks/chatwoot", json={"event": "webwidget_triggered"})
        body = response.json()
        self.assertNotIn("not configured", body.get("reason", ""))
        self.assertIn("metadata event", body.get("reason", ""))
        self.assertTrue(any("unsigned Chatwoot" in line for line in logs.output))

    def test_chatwoot_unsigned_accepted_when_flag_explicitly_on(self):
        self._load(WEBHOOK_ALLOW_UNSIGNED="true")
        response = client().post("/api/v1/webhooks/chatwoot", json={"event": "webwidget_triggered"})
        self.assertIn("metadata event", response.json().get("reason", ""))

    def test_chatwoot_fails_closed_when_flag_off(self):
        self._load(WEBHOOK_ALLOW_UNSIGNED="0")
        response = client().post("/api/v1/webhooks/chatwoot", json={"event": "webwidget_triggered"})
        self.assertEqual(response.json().get("status"), "ignored")
        self.assertIn("not configured", response.json().get("reason", ""))

    def test_whatsapp_bad_signature_rejected_even_if_unsigned_allowed(self):
        self._load(WHATSAPP_APP_SECRET="wa-test", WEBHOOK_ALLOW_UNSIGNED="1")
        response = client().post(
            "/api/v1/webhooks/whatsapp",
            json={"entry": []},
            headers={"X-Hub-Signature-256": "sha256=deadbeef"},
        )
        self.assertEqual(response.status_code, 403)

    def test_whatsapp_valid_signature_accepted(self):
        secret = "wa-test"
        self._load(WHATSAPP_APP_SECRET=secret, WEBHOOK_ALLOW_UNSIGNED="0")
        body = b'{"entry":[]}'
        signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        response = client().post(
            "/api/v1/webhooks/whatsapp",
            content=body,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": signature},
        )
        self.assertEqual(response.status_code, 200, response.text[:300])

    def test_chatwoot_missing_signature_rejected_when_secret_set(self):
        self._load(CHATWOOT_WEBHOOK_SECRET="cw-test", WEBHOOK_ALLOW_UNSIGNED="1")
        response = client().post("/api/v1/webhooks/chatwoot", json={"event": "webwidget_triggered"})
        self.assertEqual(response.json().get("reason"), "Missing signature")

    def test_chatwoot_valid_signature_accepted(self):
        secret = "cw-test"
        self._load(CHATWOOT_WEBHOOK_SECRET=secret)
        body = json.dumps({"event": "webwidget_triggered"}).encode()
        signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        response = client().post(
            "/api/v1/webhooks/chatwoot",
            content=body,
            headers={"Content-Type": "application/json", "X-Chatwoot-Signature": signature},
        )
        self.assertIn("metadata event", response.json().get("reason", ""), response.text[:300])


class TestWordPressSecret(unittest.TestCase):
    def setUp(self):
        self._saved = {
            k: os.environ.get(k)
            for k in ("WORDPRESS_WEBHOOK_SECRET", "WORDPRESS_WEBHOOK_ALLOW_UNSIGNED")
        }

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        app.dependency_overrides.clear()

    def _post(self, path="/api/v1/wordpress/property", **kwargs):
        return client().post(path, **kwargs)

    def test_unsigned_accepted_when_flag_absent(self):
        os.environ.pop("WORDPRESS_WEBHOOK_SECRET", None)
        os.environ.pop("WORDPRESS_WEBHOOK_ALLOW_UNSIGNED", None)
        db = MagicMock()
        from app.api.wordpress import get_db
        app.dependency_overrides[get_db] = lambda: db
        db.query.return_value.filter.return_value.first.return_value = None
        with self.assertLogs("app.api.wordpress", level="WARNING") as logs:
            with patch("app.worker.tasks.process_wordpress_property"):
                response = self._post(json={"title": "Listing Alpha"})
        self.assertNotEqual(response.status_code, 403, response.text[:300])
        self.assertEqual(response.status_code, 200, response.text[:300])
        joined = "\n".join(logs.output)
        self.assertIn("unsigned WordPress", joined)
        self.assertNotIn("Listing Alpha", joined)

    def test_unsigned_accepted_on_legacy_path_too(self):
        os.environ.pop("WORDPRESS_WEBHOOK_SECRET", None)
        os.environ.pop("WORDPRESS_WEBHOOK_ALLOW_UNSIGNED", None)
        db = MagicMock()
        from app.api.wordpress import get_db
        app.dependency_overrides[get_db] = lambda: db
        db.query.return_value.filter.return_value.first.return_value = None
        with patch("app.worker.tasks.process_wordpress_property"):
            response = self._post("/api/v1/webhooks/wordpress/property", json={"title": "Listing Beta"})
        self.assertEqual(response.status_code, 200, response.text[:300])

    def test_unsigned_rejected_when_flag_off(self):
        os.environ.pop("WORDPRESS_WEBHOOK_SECRET", None)
        os.environ["WORDPRESS_WEBHOOK_ALLOW_UNSIGNED"] = "0"
        for path in ("/api/v1/wordpress/property", "/api/v1/webhooks/wordpress/property"):
            response = self._post(path, json={"title": "Listing Alpha"})
            self.assertEqual(response.status_code, 403, path)

    def test_secret_required_even_when_unsigned_defaults_on(self):
        os.environ["WORDPRESS_WEBHOOK_SECRET"] = "wp-test-secret"
        os.environ.pop("WORDPRESS_WEBHOOK_ALLOW_UNSIGNED", None)
        self.assertEqual(self._post(json={"title": "Listing Alpha"}).status_code, 403)
        wrong = self._post(json={"title": "Listing Alpha"}, headers={"X-CRM-Webhook-Secret": "wrong"})
        self.assertEqual(wrong.status_code, 403)
        db = MagicMock()
        from app.api.wordpress import get_db
        app.dependency_overrides[get_db] = lambda: db
        db.query.return_value.filter.return_value.first.return_value = None
        with patch("app.worker.tasks.process_wordpress_property"):
            ok = self._post(
                json={"title": "Listing Alpha"},
                headers={"X-CRM-Webhook-Secret": "wp-test-secret"},
            )
        self.assertEqual(ok.status_code, 200, ok.text[:300])
        self.assertNotIn("wp-test-secret", ok.text)


class TestProxyAndCors(unittest.TestCase):
    def test_proxy_link_token_is_bound_to_the_data_url(self):
        data_url = GOOD
        encoded = urllib.parse.quote(data_url, safe="")
        signed = __import__("app.core.security", fromlist=["append_link_token"]).append_link_token(
            f"https://api.example/api/v1/documents/proxy/Plan.pdf?url={encoded}",
            "doc_proxy",
            data_url,
        )
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(signed).query)
        self.assertTrue(verify_link_token("doc_proxy", query["url"][0], query["token"][0]))
        self.assertFalse(verify_link_token("doc_view", query["url"][0], query["token"][0]))

    def test_proxy_ssrf_rejected_with_signed_token(self):
        bad = "http://169.254.169.254/latest/meta-data/"
        token = generate_link_token("doc_proxy", bad)
        with patch("app.api.documents.fetch_chatwoot_attachment", return_value=MagicMock()) as fetch:
            response = client().get("/api/v1/documents/proxy", params={"url": bad, "token": token})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(fetch.called)

    def test_allowlist_accepts_host_from_url_and_rejects_traversal(self):
        saved = os.environ.get("DOCUMENT_PROXY_ALLOWED_HOSTS")
        os.environ["DOCUMENT_PROXY_ALLOWED_HOSTS"] = "https://files.example.com"
        try:
            check_proxy_target("https://files.example.com/rails/active_storage/blobs/x")
            with self.assertRaises(Exception):
                check_proxy_target("https://files.example.com/rails/active_storage/%252e%252e/secret")
        finally:
            if saved is None:
                os.environ.pop("DOCUMENT_PROXY_ALLOWED_HOSTS", None)
            else:
                os.environ["DOCUMENT_PROXY_ALLOWED_HOSTS"] = saved

    def test_cors_allows_dashboard_origin_only(self):
        allowed = client().options("/api/v1/customers", headers={
            "Origin": "https://database.bentongland.com.my",
            "Access-Control-Request-Method": "GET",
        })
        self.assertEqual(allowed.headers.get("access-control-allow-origin"), "https://database.bentongland.com.my")
        rejected = client().options("/api/v1/customers", headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        })
        self.assertNotEqual(rejected.headers.get("access-control-allow-origin"), "*")
        self.assertNotIn("access-control-allow-origin", rejected.headers)

    def test_health_stays_public(self):
        self.assertEqual(client().get("/health").status_code, 200)


class TestAnonymousRoutes(unittest.TestCase):
    def test_every_open_route_rejects_anonymous(self):
        failures = []
        for method, path, kwargs in open_routes(1):
            code = getattr(client(), method)(path, **kwargs).status_code
            if code not in (401, 403):
                failures.append((method.upper(), path, code))
        self.assertFalse(failures, failures)

    def test_every_open_route_rejects_bad_token(self):
        bad = {"Authorization": "Bearer not-a-jwt"}
        failures = []
        for method, path, kwargs in open_routes(1):
            code = getattr(client(), method)(path, headers=bad, **kwargs).status_code
            if code not in (401, 403):
                failures.append((method.upper(), path, code))
        self.assertFalse(failures, failures)


def _mock_pdf():
    response = MagicMock()
    response.status_code = 200
    response.headers = {"Content-Type": "application/pdf"}
    response.iter_content.return_value = [b"%PDF-1.4"]
    response.raise_for_status = MagicMock()
    return response


class TestAuthenticatedRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not _db_up():
            raise unittest.SkipTest("Postgres is not reachable; authenticated route tests skipped")
        cls.created = []
        cls.admin = cls._user("admin")
        cls.agent = cls._user("agent")
        db = SessionLocal()
        try:
            if db.query(WorkflowTemplate).count() == 0:
                db.add(WorkflowTemplate(
                    persona_type="BUYER", step_number=1, step_name="t",
                    ai_action_instruction="i", message_template="m",
                ))
                db.commit()
            cls.step_id = db.query(WorkflowTemplate).order_by(WorkflowTemplate.id).first().id
        finally:
            db.close()

    @classmethod
    def tearDownClass(cls):
        if not getattr(cls, "created", None):
            return
        db = SessionLocal()
        try:
            db.query(User).filter(User.id.in_(cls.created)).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()

    @classmethod
    def _user(cls, role, active=True):
        db = SessionLocal()
        try:
            user = User(
                id=uuid.uuid4(),
                username=f"sec_{uuid.uuid4().hex[:8]}",
                email=f"sec_{uuid.uuid4().hex[:8]}@example.test",
                hashed_password=get_password_hash("x"),
                role=role,
                is_active=active,
            )
            db.add(user)
            db.commit()
            cls.created.append(user.id)
            return {"Authorization": f"Bearer {create_access_token({'sub': str(user.id)})}"}
        finally:
            db.close()

    def test_inactive_user_rejected(self):
        headers = self._user("admin", active=False)
        self.assertEqual(client().get("/api/v1/customers", headers=headers).status_code, 403)
        self.assertEqual(client().get("/api/v1/documents/view/1", headers=headers).status_code, 403)

    def test_admin_routes_reject_non_admin(self):
        self.assertEqual(client().get("/api/v1/admin/workflows", headers=self.agent).status_code, 403)
        response = client().put(
            f"/api/v1/admin/workflows/{self.step_id}",
            json={"step_name": "nope"},
            headers=self.agent,
        )
        self.assertEqual(response.status_code, 403)

    def test_logged_in_reads_ok(self):
        for path in (
            "/api/v1/customers",
            "/api/v1/properties",
            "/api/v1/properties/sync-status",
            "/api/v1/properties/embeddings/summary",
            "/api/v1/acknowledgements",
            "/api/v1/settings/ai-status",
            "/api/v1/settings/followup-status",
        ):
            response = client().get(path, headers=self.agent)
            self.assertEqual(response.status_code, 200, (path, response.status_code, response.text[:200]))

    def test_admin_reads_workflows_and_agent_cannot(self):
        self.assertEqual(client().get("/api/v1/admin/workflows", headers=self.admin).status_code, 200)
        self.assertEqual(client().get("/api/v1/admin/workflows/BUYER", headers=self.admin).status_code, 200)
        self.assertEqual(client().get("/api/v1/admin/workflows", headers=self.agent).status_code, 403)

    def test_transcript_pdf_and_send_authenticated(self):
        with patch("app.api.transcripts.generate_conversation_transcript_pdf", return_value=(b"%PDF-1.4", "t.pdf")):
            downloaded = client().get("/api/v1/conversations/1/transcript.pdf", headers=self.agent)
        self.assertEqual(downloaded.status_code, 200)
        with patch("app.api.transcripts.generate_conversation_transcript_pdf", return_value=(b"%PDF-1.4", "t.pdf")), \
             patch("app.api.transcripts.chatwoot.send_message_with_attachment") as send, \
             patch("app.api.transcripts.chatwoot.send_private_note"):
            sent = client().post("/api/v1/conversations/1/send-transcript-whatsapp", headers=self.agent)
        self.assertEqual(sent.status_code, 200)
        self.assertTrue(send.called)

    def test_toggle_posts_authenticated(self):
        with patch("app.api.settings.set_system_toggle", return_value=True), \
             patch("app.api.settings.get_system_toggle", return_value=True):
            self.assertEqual(
                client().post("/api/v1/settings/ai-status", json={"enabled": True}, headers=self.agent).status_code,
                200,
            )
            self.assertEqual(
                client().post("/api/v1/settings/followup-status", json={"enabled": True}, headers=self.agent).status_code,
                200,
            )

    def test_document_view_signed_link(self):
        token = generate_link_token("doc_view", "no-such-doc")
        self.assertEqual(client().get("/api/v1/documents/view/no-such-doc", params={"token": token}).status_code, 404)
        other = generate_link_token("doc_view", "other")
        self.assertEqual(client().get("/api/v1/documents/view/no-such-doc", params={"token": other}).status_code, 401)
        proxy_token = generate_link_token("doc_proxy", "no-such-doc")
        self.assertEqual(client().get("/api/v1/documents/view/no-such-doc", params={"token": proxy_token}).status_code, 401)

    def test_ack_download_signed_link(self):
        token = generate_link_token("ack_download", "NOPE-1")
        self.assertEqual(
            client().get("/api/v1/acknowledgements/NOPE-1/download", params={"token": token}).status_code,
            404,
        )
        self.assertEqual(client().get("/api/v1/acknowledgements", params={"token": token}).status_code, 401)
        self.assertEqual(
            client().get("/api/v1/acknowledgements/NOPE-2/download", params={"token": token}).status_code,
            401,
        )

    def test_proxy_signed_link_allowed_host(self):
        token = generate_link_token("doc_proxy", GOOD)
        with patch("app.api.documents.fetch_chatwoot_attachment", return_value=_mock_pdf()):
            response = client().get("/api/v1/documents/proxy/Plan.pdf", params={"url": GOOD, "token": token})
        self.assertEqual(response.status_code, 200, response.text[:300])

    def test_proxy_ssrf_rejected_even_when_authenticated(self):
        targets = [
            "http://169.254.169.254/latest/meta-data/",
            "http://127.0.0.1:8000/api/v1/customers",
            "http://crm-postgres:5432/",
            "https://evil.example/rails/active_storage/blobs/x",
            "https://inbox.bentongland.com.my/api/v1/accounts",
            "https://inbox.bentongland.com.my.evil.example/rails/active_storage/x",
            "file:///etc/passwd",
            "https://user:pw@inbox.bentongland.com.my/rails/active_storage/x",
        ]
        for bad in targets:
            with patch("app.api.documents.fetch_chatwoot_attachment", return_value=_mock_pdf()) as fetch:
                response = client().get("/api/v1/documents/proxy", params={"url": bad}, headers=self.admin)
            self.assertEqual(response.status_code, 400, (bad, response.status_code, response.text[:200]))
            self.assertFalse(fetch.called, bad)

    def test_login_rejects_unknown_user(self):
        response = client().post("/api/v1/auth/login", json={"username_or_email": "nobody", "password": "x"})
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
