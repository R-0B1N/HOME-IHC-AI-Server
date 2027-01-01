"""Seller and landlord handover triggers, specialist routing, and canned lines."""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.canned_lines import canned_lines_path, load_canned_lines, missing_translations
from app.services.human_takeover import note_pause_once, pause_note_text
from app.services.lead_handover import AgentSpecializationScorer, LeadHandoverService
from app.services.photo_quality import guard_unbacked_photo_promise, photo_ack_plain
from app.services.qualification_questions import next_qualification_question, qualification_turn
from app.services.agent_logic import process_persona_state_machine
from app.services.qualification_questions import tenant_intake_complete
from app.services.role_contract import apply_role_evidence, hot_lead_qualified
from app.services.system_prompts import get_multilingual_greeting


def _service(agents, templates):
    return LeadHandoverService(
        scorer=AgentSpecializationScorer(),
        get_active_agents_func=lambda: agents,
        send_template_func=lambda **kwargs: templates.append(kwargs["to_phone"]) or {"messages": [{"id": "wamid.1"}]},
        send_contact_func=MagicMock(),
        send_private_note_func=MagicMock(),
        apply_label_func=MagicMock(),
        set_priority_func=MagicMock(),
        update_status_func=MagicMock(),
        get_or_create_contact_func=MagicMock(return_value=1),
        create_conversation_func=MagicMock(return_value=2),
        get_agent_id_func=lambda email: 77,
        assign_agent_func=lambda conversation_id, agent_id: True,
        session_factory=lambda: MagicMock(),
        default_fallback_admins=["+601165144931"],
    )


class HandoverTriggerTests(unittest.TestCase):
    def test_seller_needs_type_location_and_asking_price(self):
        details = {"location": "Bentong", "property_type": "House", "seller_evidence": "explicit"}
        self.assertFalse(hot_lead_qualified("seller", details, "I want to sell my house in Bentong"))
        priced = dict(details, asking_price="RM600,000", asking_price_grounded=True)
        self.assertTrue(hot_lead_qualified("seller", priced, "Selling price RM600,000"))

    def test_landlord_needs_type_location_and_expected_rent(self):
        session, collected = {}, {}
        text = "I want to rent out my shop in Bentong."
        apply_role_evidence(session, collected, text)
        self.assertEqual(collected.get("customer_category"), "landlord")
        self.assertFalse(hot_lead_qualified("landlord", collected, text))
        priced = "I want to rent out my shop in Bentong. Expected rent RM 2500."
        session, collected = {}, {}
        apply_role_evidence(session, collected, priced)
        self.assertTrue(hot_lead_qualified("landlord", collected, priced))

    def test_tenant_rent_request_is_not_a_landlord(self):
        session, collected = {}, {}
        apply_role_evidence(session, collected, "I want to rent a shop in Bentong.")
        self.assertNotEqual(collected.get("customer_category"), "landlord")


def _dispatch(service, conversation_id, summary):
    return service.dispatch(
        conversation_id=conversation_id,
        customer_name="Synthetic Seller",
        customer_phone="+60000000001",
        intent="SELLER",
        location="Bentong",
        property_type="Land / Agriculture",
        budget="RM 600,000",
        conversation_summary=summary,
    )


_CLEAN_ALERT_ENV = {
    "ENVIRONMENT": "production",
    "HANDOVER_FALLBACK_RECIPIENT": "",
    "ADMIN_ALERT_RECIPIENTS_OVERRIDE": "",
    "ADMIN_ALERTS_DRY_RUN": "",
    "ADMIN_ALERT_RECIPIENTS": "",
}


class RoutingTests(unittest.TestCase):
    def test_match_still_copies_irene_when_a_fallback_number_is_set(self):
        """A match assigns the specialist. The fallback number is for no-match only."""
        templates = []
        agents = [{
            "name": "Sale Agent",
            "phone_number": "+60120000077",
            "email": "sale.agent@example.com",
            "assigned_locations": ["Bentong"],
            "assigned_property_types": ["Land / Agriculture"],
        }]
        service = _service(agents, templates)
        env = dict(_CLEAN_ALERT_ENV, HANDOVER_FALLBACK_RECIPIENT="+60120000999")
        with patch.dict(os.environ, env, clear=False):
            result = _dispatch(service, 9100001, "Seller in Bentong.")
        self.assertEqual(result["assigned_agents"][0]["name"], "Sale Agent")
        self.assertEqual(templates[0], "+60120000077")
        self.assertIn("+601165144931", templates)
        self.assertNotIn("+60120000999", templates)

    def test_no_match_keeps_the_admin_list_when_fallback_is_unset(self):
        templates = []
        service = _service([], templates)
        with patch.dict(os.environ, _CLEAN_ALERT_ENV, clear=False):
            _dispatch(service, 9100002, "No specialist.")
        self.assertIn("+601165144931", templates)
        self.assertNotIn("+60120000999", templates)

    def test_no_match_sends_only_the_fallback_number_when_it_is_set(self):
        templates = []
        service = _service([], templates)
        env = dict(_CLEAN_ALERT_ENV, HANDOVER_FALLBACK_RECIPIENT="+60120000999")
        with patch.dict(os.environ, env, clear=False):
            _dispatch(service, 9100003, "Fallback number.")
        self.assertEqual(templates, ["+60120000999"])

    def test_staging_override_and_dry_run_win_over_the_fallback_number(self):
        templates = []
        service = _service([], templates)
        override_env = {
            "ENVIRONMENT": "staging",
            "ADMIN_ALERTS_DRY_RUN": "0",
            "ADMIN_ALERT_RECIPIENTS_OVERRIDE": "+60126761818",
            "HANDOVER_FALLBACK_RECIPIENT": "+60120000999",
        }
        with patch.dict(os.environ, override_env, clear=False):
            _dispatch(service, 9100004, "Override wins.")
        self.assertEqual(templates, ["+60126761818"])

        templates.clear()
        dry_env = {
            "ENVIRONMENT": "staging",
            "ADMIN_ALERTS_DRY_RUN": "1",
            "ADMIN_ALERT_RECIPIENTS_OVERRIDE": "+60126761818",
            "HANDOVER_FALLBACK_RECIPIENT": "+60120000999",
        }
        with patch.dict(os.environ, dry_env, clear=False):
            _dispatch(service, 9100005, "Dry run wins.")
        self.assertEqual(templates, [])


class CannedLineTests(unittest.TestCase):
    def test_every_leaf_has_english_malay_and_simplified_chinese(self):
        self.assertTrue(canned_lines_path().is_file())
        self.assertEqual(missing_translations(load_canned_lines()), [])

    def test_flag_off_keeps_the_current_malay_greeting(self):
        with patch.dict(os.environ, {"MULTILANG_CANNED_ENABLED": "0"}):
            greeting = get_multilingual_greeting("ms", "Aina")
        self.assertIn("Selamat sejahtera", greeting)
        self.assertIn("Pembeli Peribadi", greeting)

    def test_chinese_lines_address_the_customer_with_nin(self):
        def _walk(node):
            if isinstance(node, dict) and isinstance(node.get("zh"), str) and not any(
                isinstance(child, dict) for child in node.values()
            ):
                self.assertNotIn("你", node["zh"])
                return
            if isinstance(node, dict):
                for child in node.values():
                    _walk(child)

        _walk(load_canned_lines())
        self.assertIn("您", load_canned_lines()["photo"]["ack_handover"]["zh"])

    def test_flag_on_greeting_matches_the_flag_off_text(self):
        with patch.dict(os.environ, {"MULTILANG_CANNED_ENABLED": "0"}):
            off_en = get_multilingual_greeting("en", "Aina")
            off_ms = get_multilingual_greeting("ms", "Aina")
            off_zh = get_multilingual_greeting("zh", "Aina")
        with patch.dict(os.environ, {"MULTILANG_CANNED_ENABLED": "1"}):
            on_en = get_multilingual_greeting("en", "Aina")
            on_ms = get_multilingual_greeting("ms", "Aina")
            on_zh = get_multilingual_greeting("zh", "Aina")
        self.assertEqual(on_en, off_en)
        self.assertEqual(on_ms, off_ms)
        self.assertEqual(on_zh, off_zh)
        self.assertIn("😊", on_en)
        self.assertIn("\n🙋", on_en)
        self.assertIn("\n🤝", on_ms)
        self.assertIn("\n🏡", on_zh)

    def test_plain_photo_ack_is_read_from_canned_lines(self):
        with patch("app.services.canned_lines.line", return_value="CANNED PLAIN") as mocked:
            self.assertEqual(photo_ack_plain("zh"), "CANNED PLAIN")
            self.assertEqual(mocked.call_args.args[0], "photo.ack_plain")
            self.assertEqual(mocked.call_args.args[1], "zh")
        cleaned = guard_unbacked_photo_promise(
            "Thanks for the photo! I'll check this unit with our team and update you here shortly.",
            turn_has_image=True,
            handover_backed=False,
            language="zh",
        )
        self.assertEqual(cleaned, "谢谢，我看到您发来的图片了。")

    def test_pause_note_uses_the_conversation_language(self):
        class _Redis:
            def __init__(self):
                self.values = {}

            def set(self, key, value, nx=False, ex=None):
                if nx and key in self.values:
                    return False
                self.values[key] = value
                return True

        notes = []
        with patch.dict(os.environ, {"MULTILANG_CANNED_ENABLED": "1"}):
            note_pause_once(_Redis(), 8800100, lambda _cid, text: notes.append(text), language="zh")
            self.assertIn("已在此对话中发送了消息", notes[0])
            self.assertIn("dalam perbualan ini", pause_note_text("ms"))

    def test_tenant_intake_follows_the_signed_order_one_question_at_a_time(self):
        session, collected = {}, {"customer_category": "tenant"}
        first = qualification_turn(session, collected, None, "en", turn_text="")
        self.assertIn("residential", first.lower())
        self.assertEqual(first.count("?"), 1)
        second = qualification_turn(session, collected, None, "en", turn_text="Residential")
        self.assertIn("property you are interested", second.lower())
        third = qualification_turn(session, collected, None, "en", turn_text="Yes")
        self.assertIn("yourself", third.lower())
        fourth = qualification_turn(session, collected, None, "en", turn_text="For myself")
        self.assertIn("personal name or a company", fourth.lower())
        commercial = {}
        session_c, collected_c = {}, {"customer_category": "tenant", "property_type": "commercial shop", "location": "Raub"}
        collected_c["tenant_answers"] = {"listing_link": "no", "location": "Raub", "property_type": "commercial shop"}
        collected_c["qualification_skipped"] = ["listing_link", "location", "property_type"]
        session_c["qualification_active"] = True
        session_c["qualification_last_key"] = "property_type"
        card = qualification_turn(session_c, collected_c, None, "zh", turn_text="商业")
        self.assertIn("名片", card)
        self.assertIn("您", card)
        self.assertNotIn("入住", card)


class TenantHandoverTimingTests(unittest.TestCase):
    def setUp(self):
        self.patches = [
            patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"),
            patch("app.services.agent_logic.find_matching_property", return_value=None),
            patch("app.services.agent_logic.search_properties", return_value=[]),
            patch("app.services.agent_logic.generate_conversational_response", return_value={
                "response": "Thanks, I have noted those details.",
                "intent": "general",
                "extracted_data": {},
            }),
            patch("app.services.agent_logic.classify_turn_intent", return_value="general"),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()

    def _turn(self, text, session):
        return process_persona_state_machine(
            phone_number="+60000000111",
            raw_text=text,
            session=session,
            conversation_history="Assistant: Hello",
            contact_name="SIMULATED tenant 001",
        )

    def _walk(self, first_text, answer="Noted"):
        session = {}
        result = self._turn(first_text, session)
        replies = [result.get("response") or ""]
        handovers = [bool(result.get("handover"))]
        for _ in range(24):
            if result.get("handover"):
                break
            session = result["updated_session"]
            result = self._turn(answer, session)
            replies.append(result.get("response") or "")
            handovers.append(bool(result.get("handover")))
        return replies, handovers, result

    def test_location_type_and_budget_alone_do_not_hand_over(self):
        result = self._turn(
            "I want to rent a house in Bentong. My budget is RM 1,200 per month.",
            {},
        )
        collected = result["updated_session"]["collected_data"]
        self.assertTrue(collected.get("rent_budget_grounded"))
        self.assertFalse(result.get("handover"))
        self.assertNotEqual(result.get("handover_reason"), "qualified")
        self.assertFalse(hot_lead_qualified("tenant", collected, ""))

    def test_budget_is_second_after_location_and_before_the_other_requirements(self):
        replies, handovers, _result = self._walk("I want to rent a house in Bentong.")
        budget_at = next(i for i, reply in enumerate(replies) if "monthly rental budget" in reply.lower())
        nationality_at = next(i for i, reply in enumerate(replies) if "nationality" in reply.lower())
        furnishing_at = next(i for i, reply in enumerate(replies) if "furnished" in reply.lower())
        purpose_at = next(i for i, reply in enumerate(replies) if "own use" in reply.lower())
        entity_at = next(i for i, reply in enumerate(replies) if "personal name or a company" in reply.lower())
        self.assertLess(entity_at, nationality_at)
        self.assertLess(nationality_at, budget_at)
        self.assertLess(budget_at, furnishing_at)
        self.assertLess(furnishing_at, purpose_at)
        self.assertEqual(replies[budget_at].count("?"), 1)
        self.assertFalse(any(handovers[: purpose_at + 1]))
        self.assertEqual(handovers.count(True), 1)
        self.assertTrue(handovers[-1])

    def test_handover_fires_once_when_step_4_is_complete(self):
        replies, handovers, result = self._walk("I want to rent a house in Bentong.")
        self.assertTrue(any("own use" in reply.lower() for reply in replies))
        self.assertEqual(handovers.count(True), 1)
        self.assertTrue(handovers[-1])
        self.assertEqual(result.get("handover_reason"), "qualified")
        self.assertTrue(result["updated_session"]["collected_data"].get("tenant_intake_handed_over"))

    def test_early_budget_is_kept_and_does_not_skip_the_other_questions(self):
        replies, handovers, result = self._walk(
            "I want to rent a house in Bentong. My budget is RM 900 per month."
        )
        self.assertTrue(result["updated_session"]["collected_data"].get("rent_budget_grounded"))
        self.assertFalse(any("monthly rental budget" in reply.lower() for reply in replies))
        self.assertTrue(any("nationality" in reply.lower() for reply in replies))
        self.assertTrue(any("furnished" in reply.lower() for reply in replies))
        self.assertEqual(handovers.count(True), 1)
        self.assertTrue(handovers[-1])

    def test_land_tenant_has_no_background_and_budget_comes_before_the_land_fields(self):
        replies, handovers, result = self._walk("I want to rent land in Raub.")
        self.assertFalse(any("nationality" in reply.lower() for reply in replies))
        self.assertFalse(any("name card" in reply.lower() for reply in replies))
        self.assertTrue(any("industrial or commercial" in reply.lower() for reply in replies))
        self.assertTrue(any("tnb" in reply.lower() or "jba" in reply.lower() for reply in replies))
        budget_at = next(i for i, reply in enumerate(replies) if "monthly rental budget" in reply.lower())
        land_type_at = next(i for i, reply in enumerate(replies) if "industrial or commercial" in reply.lower())
        lease_at = next(i for i, reply in enumerate(replies) if "lease" in reply.lower())
        self.assertLess(budget_at, land_type_at)
        self.assertLess(land_type_at, lease_at)
        self.assertFalse(any(handovers[:lease_at]))
        self.assertEqual(handovers.count(True), 1)
        self.assertTrue(handovers[-1])
        self.assertTrue(tenant_intake_complete(result["updated_session"]["collected_data"]))

    def test_company_name_is_asked_only_after_a_company_tenancy(self):
        personal_replies, _, _ = self._walk("I want to rent a house in Bentong.")
        self.assertFalse(any("company name should the tenancy" in reply.lower() for reply in personal_replies))
        session = {}
        result = self._turn("I want to rent a house in Bentong.", session)
        replies = [result.get("response") or ""]
        handovers = [bool(result.get("handover"))]
        for _ in range(24):
            if result.get("handover"):
                break
            session = result["updated_session"]
            asked = (replies[-1] or "").lower()
            answer = "The tenancy is under a company" if "personal name or a company" in asked else "Noted"
            if "company name should the tenancy" in asked:
                answer = "QA Holdings"
            result = self._turn(answer, session)
            replies.append(result.get("response") or "")
            handovers.append(bool(result.get("handover")))
        company_at = next(i for i, reply in enumerate(replies) if "company name should the tenancy" in reply.lower())
        entity_at = next(i for i, reply in enumerate(replies) if "personal name or a company" in reply.lower())
        self.assertLess(entity_at, company_at)
        self.assertEqual(handovers.count(True), 1)
        self.assertTrue(result["updated_session"]["collected_data"].get("tenant_intake_handed_over"))

    def test_simulator_handover_stays_false_until_the_final_step(self):
        from app.services.conversation_simulator import MemoryRedis, run_scenario

        from contextlib import contextmanager

        sessions = {}

        def get_session(phone):
            return sessions.setdefault(phone, {"collected_data": {}, "state": "INIT"})

        def save_session(phone, data):
            sessions[phone] = data

        @contextmanager
        def lock_session(phone, timeout=10):
            yield

        db = MagicMock()
        db.query.return_value.filter.return_value.limit.return_value.all.return_value = []
        db.query.return_value.filter.return_value.first.return_value = None
        db.query.return_value.all.return_value = []
        customer = MagicMock()
        customer.metadata_json = {}
        customer.id = "+60000000999"
        store = MemoryRedis()
        env = {
            "ENVIRONMENT": "staging",
            "SIMULATOR_ENABLED": "1",
            "STAGING_INBOX_ID": "4",
            "CHATWOOT_WEBHOOK_SECRET": "",
        }
        turns = [{"role": "customer", "text": "I want to rent land in Raub."}]
        turns.extend({"role": "customer", "text": f"Answer {index}"} for index in range(1, 12))
        with patch.dict(os.environ, env, clear=False), \
             patch("app.services.conversation_simulator._session_factory", return_value=db), \
             patch("app.services.session_manager.SessionManager.get_session", side_effect=get_session), \
             patch("app.services.session_manager.SessionManager.save_session", side_effect=save_session), \
             patch("app.services.session_manager.SessionManager.lock_session", side_effect=lock_session), \
             patch("app.services.conversation_processor.SessionManager.get_session", side_effect=get_session), \
             patch("app.services.conversation_processor.SessionManager.save_session", side_effect=save_session), \
             patch("app.services.conversation_processor.SessionManager.lock_session", side_effect=lock_session), \
             patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"), \
             patch("app.services.agent_logic.find_matching_property", return_value=None), \
             patch("app.services.agent_logic.search_properties", return_value=[]), \
             patch("app.services.agent_logic.classify_turn_intent", return_value="tenant"), \
             patch("app.services.agent_logic.generate_conversational_response", return_value={
                 "response": "Thanks, I have noted those details.",
                 "intent": "general",
                 "extracted_data": {},
             }), \
             patch("app.services.conversation_processor.classify_turn_intent", return_value="tenant"), \
             patch("app.services.lead_handover.get_active_agents_and_employees", return_value=[]), \
             patch("app.services.conversation_processor.extract_property_search_criteria", return_value={}), \
             patch("app.services.conversation_processor.search_properties", return_value=[]), \
             patch("app.services.conversation_processor.get_or_create_customer", return_value=customer):
            os.environ.pop("CHATWOOT_WEBHOOK_SECRET", None)
            report = run_scenario({"name": "land", "turns": turns}, redis_client=store)
        fired = [turn["handover"]["fired"] for turn in report["turns"]]
        self.assertGreaterEqual(len(fired), 2)
        self.assertIn(True, fired)
        self.assertFalse(any(fired[:fired.index(True)]))
        self.assertEqual(fired.count(True), 1)

    def test_agent_step_asks_for_a_name_card_instead_of_ren(self):
        _key, text = next_qualification_question(
            "agent",
            {"name": "Ken", "company_name": "ERA"},
            "en",
        )
        self.assertIn("name card", text.lower())
        self.assertNotIn("ren", text.lower())


class CalendarTests(unittest.TestCase):
    def test_backend_does_not_create_calendar_events(self):
        root = Path(backend_dir) / "app"
        banned = ("calendar.events().insert", "create_calendar_event", "googleapiclient")
        for path in root.rglob("*.py"):
            text = path.read_text(encoding="utf-8", errors="replace")
            for needle in banned:
                self.assertNotIn(needle, text, f"{path} contains {needle}")
