"""Staging dry-run and override for admin alert sends. Production ignores both."""

import os
import sys
import unittest
from unittest.mock import patch

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.alert_safety import (
    DEFAULT_ALERT_NUMBERS,
    alerts_dry_run,
    apply_recipient_policy,
    configured_seed_numbers,
    mask_recipient,
    phones_to_alert,
    send_admin_alert,
    staging_override_numbers,
)


class AlertSafetyTests(unittest.TestCase):
    def test_defaults_match_the_current_numbers(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ADMIN_ALERT_RECIPIENTS", None)
            self.assertEqual(configured_seed_numbers(), list(DEFAULT_ALERT_NUMBERS))
            self.assertEqual(DEFAULT_ALERT_NUMBERS[0], "+601165144931")
            self.assertEqual(DEFAULT_ALERT_NUMBERS[1], "+14709202239")

    def test_staging_dry_run_logs_a_mask_and_does_not_send(self):
        sent = []

        def _send(**kwargs):
            sent.append(kwargs)
            return {"messages": [{"id": "wamid.real"}]}

        env = {
            "ENVIRONMENT": "staging",
            "ADMIN_ALERTS_DRY_RUN": "",
            "ADMIN_ALERT_RECIPIENTS_OVERRIDE": "",
        }
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("ADMIN_ALERTS_DRY_RUN", None)
            os.environ.pop("ADMIN_ALERT_RECIPIENTS_OVERRIDE", None)
            self.assertTrue(alerts_dry_run())
            with self.assertLogs("app.services.alert_safety", level="INFO") as logs:
                result = send_admin_alert(
                    _send,
                    to_phone="+601165144931",
                    template_name="new_lead_alert_utility",
                    parameters=["secret customer text", "+600000000099"],
                )
        self.assertEqual(sent, [])
        self.assertTrue(result.get("dry_run"))
        joined = "\n".join(logs.output)
        self.assertIn(mask_recipient("+601165144931"), joined)
        self.assertNotIn("secret customer", joined)
        self.assertNotIn("+601165144931", joined)

    def test_staging_override_replaces_recipients_when_dry_run_is_off(self):
        sent = []

        def _send(**kwargs):
            sent.append(kwargs["to_phone"])
            return {"messages": [{"id": "wamid.1"}]}

        env = {
            "ENVIRONMENT": "staging",
            "ADMIN_ALERTS_DRY_RUN": "0",
            "ADMIN_ALERT_RECIPIENTS_OVERRIDE": "+15550001111,+15550002222",
        }
        with patch.dict(os.environ, env, clear=False):
            replaced = apply_recipient_policy(
                [{"phone": "+601165144931", "name": "Irene"}, {"phone": "+14709202239", "name": "Admin"}]
            )
            self.assertEqual([item["phone"] for item in replaced], ["+15550001111", "+15550002222"])
            self.assertEqual(staging_override_numbers(), ["+15550001111", "+15550002222"])
            send_admin_alert(_send, to_phone=replaced[0]["phone"], parameters=["hidden"])
        self.assertEqual(sent, ["+15550001111"])

    def test_production_ignores_dry_run_and_override(self):
        sent = []

        def _send(**kwargs):
            sent.append(kwargs["to_phone"])
            return {"messages": [{"id": "wamid.prod"}]}

        env = {
            "ENVIRONMENT": "production",
            "ADMIN_ALERTS_DRY_RUN": "1",
            "ADMIN_ALERT_RECIPIENTS_OVERRIDE": "+15550001111",
        }
        with patch.dict(os.environ, env, clear=False):
            self.assertFalse(alerts_dry_run())
            self.assertIsNone(staging_override_numbers())
            kept = apply_recipient_policy([{"phone": "+601165144931", "name": "Irene"}])
            self.assertEqual(kept[0]["phone"], "+601165144931")
            send_admin_alert(_send, to_phone="+601165144931", parameters=["hidden body"])
        self.assertEqual(sent, ["+601165144931"])

    def test_staging_override_sends_only_the_override_numbers(self):
        """A specialist number and Irene are dropped. Only the override is sent."""
        sent = []

        def _send(**kwargs):
            sent.append(kwargs["to_phone"])
            return {"messages": [{"id": "wamid.override"}]}

        env = {
            "ENVIRONMENT": "staging",
            "ADMIN_ALERTS_DRY_RUN": "0",
            "ADMIN_ALERT_RECIPIENTS_OVERRIDE": "+60126761818",
        }
        originals = ["+601165144931", "+60129990001", "+14709202239"]
        with patch.dict(os.environ, env, clear=False):
            self.assertEqual(phones_to_alert(originals), ["+60126761818"])
            for phone in phones_to_alert(originals):
                send_admin_alert(_send, to_phone=phone, parameters=["hidden"])
            skipped = send_admin_alert(_send, to_phone="+601165144931", parameters=["hidden"])
        self.assertEqual(sent, ["+60126761818"])
        self.assertEqual(skipped.get("skipped"), "not_override_recipient")
