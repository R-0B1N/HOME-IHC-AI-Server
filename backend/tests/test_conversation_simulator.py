"""Staging simulator: refuse outside staging, capture sends, and exercise pause."""

import os
import sys
import unittest
from unittest.mock import patch

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.conversation_simulator import (
    MemoryRedis,
    SimulatorRefused,
    load_scenario,
    run_scenario,
    simulated_contact_name,
    simulated_phone,
    simulator_enabled,
)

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
            with self.assertRaises(SimulatorRefused):
                run_scenario({"name": "bad", "conversation_id": 330, "turns": []})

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
