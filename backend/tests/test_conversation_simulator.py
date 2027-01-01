"""Staging simulator: refuse outside staging, capture sends, and exercise pause."""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.conversation_simulator import (
    EMPTY_HANDOVER,
    MemoryRedis,
    SimulatorInputError,
    SimulatorRefused,
    handover_report,
    load_scenario,
    run_scenario,
    simulated_contact_name,
    simulated_phone,
    simulator_enabled,
)
from app.services.lead_handover import AgentSpecializationScorer, LeadHandoverService

SCENARIOS = os.path.join(backend_dir, "scenarios")


class SimulatorGateTests(unittest.TestCase):
    def test_refuses_outside_staging_and_when_the_flag_is_off(self):
        with patch.dict(os.environ, {"ENVIRONMENT": "production", "SIMULATOR_ENABLED": "1"}):
            self.assertFalse(simulator_enabled())
            with self.assertRaises(SimulatorRefused):
                run_scenario({"name": "nope", "turns": []})
        with patch.dict(os.environ, {"ENVIRONMENT": "staging", "SIMULATOR_ENABLED": "0"}):
            self.assertFalse(simulator_enabled())
        with patch.dict(os.environ, {"ENVIRONMENT": "staging"}):
            os.environ.pop("SIMULATOR_ENABLED", None)
            self.assertTrue(simulator_enabled())

    def test_identity_format_is_obviously_reserved(self):
        self.assertEqual(simulated_phone(1), "+60000000001")
        self.assertEqual(simulated_phone(1000), "+60000000000")
        self.assertEqual(simulated_contact_name("buyer", 1), "SIMULATED buyer 001")
        self.assertTrue(simulated_contact_name("SIMULATED buyer", 12).startswith("SIMULATED "))

    def test_refuses_a_real_conversation_id(self):
        with patch.dict(os.environ, {"ENVIRONMENT": "staging", "SIMULATOR_ENABLED": "1"}):
            with self.assertRaises(SimulatorInputError):
                run_scenario({"name": "bad", "conversation_id": 330, "turns": []}, redis_client=MemoryRedis())

    def test_scenario_files_exist(self):
        expected = [
            "conv463_like.yaml",
            "conv464_like.yaml",
            "buyer.yaml",
            "tenant.yaml",
            "landlord.yaml",
            "agent.yaml",
            "style_five_turns.yaml",
        ]
        for name in expected:
            loaded = load_scenario(os.path.join(SCENARIOS, name))
            self.assertTrue(loaded.get("turns"))
            blob = open(os.path.join(SCENARIOS, name), encoding="utf-8").read()
            self.assertNotIn("Thyash", blob)
            self.assertNotIn("Chinyee", blob)
            self.assertNotIn("60129663589", blob)


class SimulatorPauseTests(unittest.TestCase):
    def test_staff_turn_pauses_and_the_next_customer_turn_is_not_sent(self):
        scenario = load_scenario(os.path.join(SCENARIOS, "conv464_like.yaml"))
        # Keep the test off the database: staff first, then the customer "sure".
        short = {
            "name": "pause-check",
            "turns": [scenario["turns"][2], scenario["turns"][4]],
        }
        env = {
            "ENVIRONMENT": "staging",
            "SIMULATOR_ENABLED": "1",
            "STAGING_INBOX_ID": "4",
            "CHATWOOT_WEBHOOK_SECRET": "",
        }
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("CHATWOOT_WEBHOOK_SECRET", None)
            report = run_scenario(short, redis_client=MemoryRedis())
        self.assertGreaterEqual(report["conversation_id"], 8000000)
        self.assertRegex(report["phone"], r"^\+60000000\d{3}$")
        self.assertTrue(report["contact_name"].startswith("SIMULATED "))
        self.assertRegex(report["contact_name"], r"^SIMULATED .+ \d{3}$")
        self.assertEqual(report["turns"][0]["outcome"], "human_outgoing")
        self.assertIn("pause_set", report["turns"][0]["events"])
        self.assertEqual(report["turns"][1]["outcome"], "skipped_paused")
        self.assertEqual(report["turns"][1]["reply"], "")
        self.assertTrue(report["phone"].startswith("+60000"))
        self.assertNotIn("60129663589", report["markdown"])


class SimulatorContinuationTests(unittest.TestCase):
    def _env(self):
        return {
            "ENVIRONMENT": "staging",
            "SIMULATOR_ENABLED": "1",
            "STAGING_INBOX_ID": "4",
            "CHATWOOT_WEBHOOK_SECRET": "",
            "HUMAN_PAUSE_MINUTES": "120",
        }

    def test_conv_id_continues_the_same_simulated_contact(self):
        store = MemoryRedis()
        with patch.dict(os.environ, self._env(), clear=False):
            os.environ.pop("CHATWOOT_WEBHOOK_SECRET", None)
            first = run_scenario(
                {"name": "buyer", "turns": [{"role": "customer", "text": "hello from the sim"}]},
                redis_client=store,
            )
            second = run_scenario(
                {
                    "conv_id": first["conversation_id"],
                    "turns": [{"role": "customer", "text": "second turn"}],
                },
                redis_client=store,
            )
        self.assertEqual(second["conversation_id"], first["conversation_id"])
        self.assertEqual(second["phone"], first["phone"])
        self.assertTrue(second["contact_name"].startswith("SIMULATED "))
        transcript = store.get(f"sim_transcript:{first['conversation_id']}")
        self.assertIn("hello from the sim", transcript)
        self.assertIn("second turn", transcript)

    def test_unknown_conv_id_is_rejected(self):
        with patch.dict(os.environ, self._env(), clear=False):
            with self.assertRaises(SimulatorInputError):
                run_scenario({"conv_id": 8000001, "turns": []}, redis_client=MemoryRedis())

    def test_resolve_reopen_and_two_hour_expiry(self):
        store = MemoryRedis()
        env = self._env()
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("CHATWOOT_WEBHOOK_SECRET", None)
            opened = run_scenario(
                {"name": "pause", "turns": [{"role": "staff", "name": "Staff", "text": "I have this."}]},
                redis_client=store,
            )
            conv = opened["conversation_id"]
            still = run_scenario(
                {"conv_id": conv, "turns": [{"role": "advance_minutes", "minutes": 119}, {"role": "customer", "text": "still paused"}]},
                redis_client=store,
            )
            self.assertEqual(still["turns"][1]["outcome"], "skipped_paused")
            resumed = run_scenario(
                {"conv_id": conv, "turns": [{"role": "resolve"}, {"role": "reopen"}, {"role": "customer", "text": "back"}]},
                redis_client=store,
            )
            self.assertNotEqual(resumed["turns"][-1]["outcome"], "skipped_paused")
            run_scenario(
                {"conv_id": conv, "turns": [{"role": "staff", "name": "Staff", "text": "pausing again"}]},
                redis_client=store,
            )
            expired = run_scenario(
                {"conv_id": conv, "turns": [{"role": "advance_minutes", "minutes": 120}, {"role": "customer", "text": "after two hours"}]},
                redis_client=store,
            )
        self.assertEqual(expired["turns"][0]["outcome"], "clock_advanced")
        self.assertNotEqual(expired["turns"][1]["outcome"], "skipped_paused")

    def test_vision_text_stands_in_for_the_model(self):
        store = MemoryRedis()
        with patch.dict(os.environ, self._env(), clear=False):
            os.environ.pop("CHATWOOT_WEBHOOK_SECRET", None)
            report = run_scenario(
                {
                    "name": "card",
                    "turns": [{
                        "role": "customer",
                        "text": "",
                        "images": 1,
                        "vision_text": "BUSINESS CARD ERA Realtor Irene",
                    }],
                },
                redis_client=store,
            )
        self.assertEqual(report["turns"][0]["vision_reads"], 1)

    def test_admin_alert_event_is_masked_after_override_and_dry_run(self):
        from app.services.alert_safety import send_admin_alert
        from app.services.outbound_capture import capture_events

        events = []
        token = capture_events.set(events)
        try:
            env = {
                "ENVIRONMENT": "staging",
                "ADMIN_ALERTS_DRY_RUN": "1",
                "ADMIN_ALERT_RECIPIENTS_OVERRIDE": "+60126761818",
            }
            with patch.dict(os.environ, env, clear=False):
                send_admin_alert(lambda **kwargs: (_ for _ in ()).throw(AssertionError("live send")), to_phone="+60126761818")
                skipped = send_admin_alert(lambda **kwargs: {"messages": [{"id": "x"}]}, to_phone="+601165144931")
        finally:
            capture_events.reset(token)
        self.assertEqual(skipped.get("skipped"), "not_override_recipient")
        self.assertEqual(events, [{"kind": "admin_alert", "recipient": "…•1818"}])


def _handover_service(agents, templates, notes):
    return LeadHandoverService(
        scorer=AgentSpecializationScorer(),
        get_active_agents_func=lambda: agents,
        send_template_func=lambda **kwargs: templates.append(kwargs.get("to_phone")) or {"messages": [{"id": "wamid.1"}]},
        send_contact_func=lambda **kwargs: None,
        send_private_note_func=lambda conversation_id, text: notes.append(text),
        apply_label_func=lambda *args, **kwargs: None,
        set_priority_func=lambda *args, **kwargs: None,
        update_status_func=lambda *args, **kwargs: None,
        get_or_create_contact_func=lambda *args, **kwargs: 1,
        create_conversation_func=lambda *args, **kwargs: 2,
        get_agent_id_func=lambda email: 77,
        assign_agent_func=lambda conversation_id, agent_id: True,
        session_factory=lambda: MagicMock(),
        default_fallback_admins=["+601165144931"],
    )


class SimulatorHandoverTests(unittest.TestCase):
    def test_every_turn_includes_an_empty_handover_when_none_fired(self):
        store = MemoryRedis()
        env = {
            "ENVIRONMENT": "staging",
            "SIMULATOR_ENABLED": "1",
            "STAGING_INBOX_ID": "4",
        }
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("CHATWOOT_WEBHOOK_SECRET", None)
            report = run_scenario(
                {"name": "quiet", "turns": [{"role": "advance_minutes", "minutes": 1}]},
                redis_client=store,
            )
        self.assertEqual(report["turns"][0]["handover"], EMPTY_HANDOVER)

    def test_matched_specialist_below_threshold_and_irene_agent(self):
        specialist = {
            "name": "Sale Agent",
            "phone_number": "+60120000077",
            "email": "sale.agent@example.com",
            "assigned_locations": ["Bentong"],
            "assigned_property_types": ["Land / Agriculture"],
        }
        notes = []
        service = _handover_service([specialist], [], notes)
        matched = service.dispatch(
            conversation_id=9100101,
            customer_name="SIMULATED seller 001",
            customer_phone="+60000000001",
            intent="SELLER",
            location="Bentong",
            property_type="Land / Agriculture",
            budget="RM 600,000",
            conversation_summary="Seller in Bentong.",
        )
        view = handover_report(matched, notes[-1])
        self.assertTrue(view["fired"])
        self.assertEqual(view["assignee"], "Sale Agent")
        self.assertIsNone(view["routing_reason"])
        self.assertIn("Sale Agent", view["private_note"])
        self.assertEqual(notes[-1], view["private_note"])

        notes.clear()
        missed = _handover_service([], [], notes).dispatch(
            conversation_id=9100102,
            customer_name="SIMULATED seller 002",
            customer_phone="+60000000002",
            intent="BUYER",
            location="Bentong",
            property_type="Land / Agriculture",
            budget="RM 800,000",
            conversation_summary="No specialist covers this.",
        )
        missed_view = handover_report(missed, notes[-1])
        self.assertTrue(missed_view["fired"])
        self.assertIsNone(missed_view["assignee"])
        self.assertEqual(missed_view["routing_reason"], "below_threshold")
        self.assertEqual(missed_view["private_note"], notes[-1])
        self.assertIn("below_threshold", missed_view["private_note"])

        notes.clear()
        irene = _handover_service([], [], notes).dispatch(
            conversation_id=9100103,
            customer_name="SIMULATED agent 003",
            customer_phone="+60000000003",
            intent="AGENT",
            location="Bentong",
            property_type="Land / Agriculture",
            budget="RM 500,000",
            conversation_summary="Co-broke enquiry.",
        )
        irene_view = handover_report(irene, notes[-1])
        self.assertTrue(irene_view["fired"])
        self.assertEqual(irene_view["routing_reason"], "irene_agent")
        self.assertIn("Irene", irene_view["assignee"])
        self.assertIn("Irene", irene_view["private_note"])


class SimulatorSkipReasonTests(unittest.TestCase):
    def _env(self):
        return {
            "ENVIRONMENT": "staging",
            "SIMULATOR_ENABLED": "1",
            "STAGING_INBOX_ID": "4",
        }

    def _run(self, turns, store=None, secret=None):
        store = store or MemoryRedis()
        with patch.dict(os.environ, self._env(), clear=False), \
             patch("app.api.webhooks.CHATWOOT_WEBHOOK_SECRET", secret):
            return run_scenario({"name": "skip", "turns": turns}, redis_client=store)

    def test_master_ai_off_reports_the_webhook_skip(self):
        store = MemoryRedis()
        store.set("master_ai_enabled", b"false")
        report = self._run([{"role": "customer", "text": "hello"}], store=store)
        turn = report["turns"][0]
        self.assertEqual(turn["outcome"], "skipped")
        self.assertEqual(turn["webhook_status"], "skipped")
        self.assertEqual(turn["webhook_reason"], "master_ai_disabled")
        self.assertEqual(turn["skip_reason"], "empty queue")
        self.assertIn("Webhook reason: master_ai_disabled", report["markdown"])
        self.assertIn("Skip reason: empty queue", report["markdown"])

    def test_bypass_ai_reports_the_processor_skip(self):
        customer = MagicMock()
        customer.id = "+60000000001"
        customer.metadata_json = {"manual_bypass_ai": True}
        with patch(
            "app.services.conversation_processor.ConversationQueueProcessor.resolve_customer",
            return_value=(customer, True, "+60000000001", "SIMULATED skip 001", {}),
        ):
            report = self._run([{"role": "customer", "text": "hello"}])
        turn = report["turns"][0]
        self.assertEqual(turn["outcome"], "skipped")
        self.assertEqual(turn["webhook_status"], "queued")
        self.assertEqual(turn["skip_reason"], "bypass_ai is true")

    def test_pause_reports_the_processor_skip(self):
        report = self._run([
            {"role": "staff", "name": "Staff", "text": "I have this."},
            {"role": "customer", "text": "still there?"},
        ])
        self.assertEqual(report["turns"][0]["outcome"], "human_outgoing")
        self.assertIsNone(report["turns"][0]["skip_reason"])
        self.assertEqual(report["turns"][0]["webhook_status"], "human_pause_set")
        turn = report["turns"][1]
        self.assertEqual(turn["outcome"], "skipped_paused")
        self.assertEqual(turn["webhook_status"], "queued")
        self.assertEqual(turn["skip_reason"], "human_takeover_pause")

    def test_signed_request_is_queued_when_the_secret_is_set(self):
        customer = MagicMock()
        customer.id = "+60000000001"
        customer.metadata_json = {}
        with patch(
            "app.services.conversation_processor.ConversationQueueProcessor.resolve_customer",
            return_value=(customer, False, "+60000000001", "SIMULATED skip 001", {}),
        ), patch(
            "app.services.conversation_processor.ConversationQueueProcessor.build_rbac_and_context",
            return_value=("customer", {"role": "customer", "data": {}}, "", "general", False, 0.0),
        ), patch(
            "app.services.agent_logic.process_persona_state_machine",
            return_value={"response": "Noted.", "handover": False, "updated_session": {"collected_data": {}}},
        ):
            report = self._run(
                [{"role": "customer", "text": "hello"}],
                secret="sim-test-secret",
            )
        turn = report["turns"][0]
        self.assertEqual(turn["webhook_status"], "queued")
        self.assertIsNone(turn["webhook_reason"])
        self.assertNotEqual(turn["outcome"], "skipped")
        self.assertNotIn("Missing signature", report["markdown"])

    def test_wrong_signature_is_still_rejected(self):
        import asyncio
        from app.api import webhooks as webhooks_module

        class _BadRequest:
            headers = {
                "X-Chatwoot-Signature": "sha256=00",
                "X-Chatwoot-Timestamp": "1",
            }

            async def body(self):
                return b'{"event":"message_created"}'

        with patch("app.api.webhooks.CHATWOOT_WEBHOOK_SECRET", "sim-test-secret"):
            result = asyncio.run(webhooks_module.chatwoot_webhook(_BadRequest()))
        self.assertEqual(result["status"], "ignored")
        self.assertEqual(result["reason"], "Invalid signature")

    def test_message_ids_are_unique_across_two_runs_on_one_conversation(self):
        store = MemoryRedis()
        env_secret = None
        with patch.dict(os.environ, self._env(), clear=False), \
             patch("app.api.webhooks.CHATWOOT_WEBHOOK_SECRET", env_secret):
            first = run_scenario(
                {"name": "ids", "turns": [{"role": "customer", "text": "one"}]},
                redis_client=store,
            )
            second = run_scenario(
                {
                    "conv_id": first["conversation_id"],
                    "turns": [{"role": "customer", "text": "two"}],
                },
                redis_client=store,
            )
        locks = [key for key in store.values if str(key).startswith("chatwoot_lock_msg_")]
        self.assertEqual(len(locks), 2)
        self.assertEqual(len(set(locks)), 2)
        self.assertNotIn("chatwoot_lock_msg_1", locks)
        self.assertEqual(second["turns"][0]["webhook_status"], "queued")
        self.assertNotEqual(second["turns"][0]["webhook_reason"], "exact message already processed (debounced)")
        self.assertIn("webhook_status", first["turns"][0])
        self.assertIn("skip_reason", first["turns"][0])


class SimulatorAuthTests(unittest.TestCase):
    def test_missing_jwt_is_401_and_non_admin_is_403(self):
        from types import SimpleNamespace

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.simulator import router
        from app.core.auth import get_current_user

        app = FastAPI()
        app.include_router(router, prefix="/api/v1/admin")
        client = TestClient(app)
        missing = client.post("/api/v1/admin/simulate/turns", json={"turns": []})
        self.assertEqual(missing.status_code, 401)

        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(role="agent", id=2)
        denied = client.post(
            "/api/v1/admin/simulate/turns",
            json={"turns": []},
            headers={"Authorization": "Bearer not-admin"},
        )
        self.assertEqual(denied.status_code, 403)

        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(role="admin", id=1)
        with patch.dict(os.environ, {"ENVIRONMENT": "production", "SIMULATOR_ENABLED": "1"}):
            blocked = client.post("/api/v1/admin/simulate/turns", json={"turns": []})
        self.assertEqual(blocked.status_code, 403)
        with patch.dict(os.environ, {"ENVIRONMENT": "staging", "SIMULATOR_ENABLED": "1"}):
            bad = client.post("/api/v1/admin/simulate/turns", json={"conv_id": 12, "turns": []})
        self.assertEqual(bad.status_code, 400)
        app.dependency_overrides.clear()
