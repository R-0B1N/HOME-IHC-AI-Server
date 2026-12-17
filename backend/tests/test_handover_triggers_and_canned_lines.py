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
from app.services.lead_handover import AgentSpecializationScorer, LeadHandoverService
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


class RoutingTests(unittest.TestCase):
    def test_match_goes_to_the_specialist_not_only_irene(self):
        templates = []
        agents = [{
            "name": "Sale Agent",
            "phone_number": "+60120000077",
            "email": "sale.agent@example.com",
            "assigned_locations": ["Bentong"],
            "assigned_property_types": ["Land / Agriculture"],
        }]
        service = _service(agents, templates)
        result = service.dispatch(
            conversation_id=9100001,
            customer_name="Synthetic Seller",
            customer_phone="+60000000001",
            intent="SELLER",
            location="Bentong",
            property_type="Land / Agriculture",
            budget="RM 600,000",
            conversation_summary="Seller in Bentong.",
        )
        self.assertEqual(result["assigned_agents"][0]["name"], "Sale Agent")
        self.assertEqual(templates[0], "+60120000077")

    def test_no_match_uses_the_admin_list_unless_a_fallback_is_configured(self):
        templates = []
        service = _service([], templates)
        service.dispatch(
            conversation_id=9100002,
            customer_name="Synthetic Seller",
            customer_phone="+60000000002",
            intent="SELLER",
            location="Bentong",
            property_type="Land / Agriculture",
            budget="RM 600,000",
            conversation_summary="No specialist.",
        )
        self.assertIn("+601165144931", templates)
        templates.clear()
        with patch.dict(os.environ, {"HANDOVER_FALLBACK_RECIPIENT": "+60120000999", "ENVIRONMENT": "production"}):
            service.dispatch(
                conversation_id=9100003,
                customer_name="Synthetic Seller",
                customer_phone="+60000000003",
                intent="SELLER",
                location="Bentong",
                property_type="Land / Agriculture",
                budget="RM 600,000",
                conversation_summary="Fallback number.",
            )
        self.assertEqual(templates, ["+60120000999"])


class CannedLineTests(unittest.TestCase):
    def test_every_leaf_has_english_malay_and_simplified_chinese(self):
        self.assertTrue(canned_lines_path().is_file())
        self.assertEqual(missing_translations(load_canned_lines()), [])

    def test_flag_off_keeps_the_current_malay_greeting(self):
        with patch.dict(os.environ, {"MULTILANG_CANNED_ENABLED": "0"}):
            greeting = get_multilingual_greeting("ms", "Aina")
        self.assertIn("Selamat sejahtera", greeting)
        self.assertIn("Pembeli Peribadi", greeting)

    def test_flag_on_uses_the_yaml_malay_greeting(self):
        with patch.dict(os.environ, {"MULTILANG_CANNED_ENABLED": "1"}):
            greeting = get_multilingual_greeting("ms", "Aina")
        self.assertIn("pembeli, ejen", greeting)
        self.assertNotIn("Pembeli Peribadi", greeting)


class CalendarTests(unittest.TestCase):
    def test_backend_does_not_create_calendar_events(self):
        root = Path(backend_dir) / "app"
        banned = ("calendar.events().insert", "create_calendar_event", "googleapiclient")
        for path in root.rglob("*.py"):
            text = path.read_text(encoding="utf-8", errors="replace")
            for needle in banned:
                self.assertNotIn(needle, text, f"{path} contains {needle}")
