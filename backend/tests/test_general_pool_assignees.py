"""General Pool membership for photo no-match and 131026 notification.

The pool is every active, approved, untagged admin. Employees and agents are
not members. Each qualifying admin with a phone is notified. Nobody is
assigned individually.
"""

import datetime
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.db.models import User
from app.services.general_assignee import (
    GENERAL_POOL_REQUIRES_RECEIVE_LEAD_HANDOVERS,
    general_pool_filters,
    is_general_pool_member,
    resolve_general_handover_assignees,
)
from app.services.handover_assignee import NO_POOL_MEMBER_NOTE, handover_without_specialist
from app.services.lead_handover import clear_admin_alert_dedupe, forget_admin_alert


def _member(**overrides):
    base = dict(
        id="admin-1",
        is_active=True,
        is_approved=True,
        role="admin",
        receive_lead_handovers=True,
        assigned_locations=[],
        assigned_property_types=[],
        full_name="Pool Admin",
        email="pool@example.com",
        username="pool",
        created_at=datetime.datetime(2024, 1, 1),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


_QUIET_ENV = {
    "CHATWOOT_BOT_AGENT_ID": "",
    "CHATWOOT_BOT_AGENT_EMAIL": "",
    "APP_ENV": "",
    "ENVIRONMENT": "",
    "DB_HOST": "",
    "REDIS_HOST": "",
}


class GeneralPoolMembershipTests(unittest.TestCase):
    def test_untagged_admin_is_a_member_and_staff_roles_are_not(self):
        self.assertTrue(is_general_pool_member(_member(role="admin")))
        self.assertTrue(is_general_pool_member(_member(role="Admin")))
        self.assertFalse(is_general_pool_member(_member(role="employee")))
        self.assertFalse(is_general_pool_member(_member(role="agent", full_name="Agent Pool")))
        self.assertFalse(is_general_pool_member(_member(role="Employee")))
        self.assertFalse(is_general_pool_member(_member(role="viewer")))

    def test_inactive_and_unapproved_admins_are_excluded(self):
        self.assertFalse(is_general_pool_member(_member(is_active=False)))
        self.assertFalse(is_general_pool_member(_member(is_approved=False)))

    def test_receive_lead_handovers_is_not_required(self):
        """The flag defaults TRUE and the dashboard never edits it.

        Nick's rule is untagged admins. Requiring the flag would hide an
        admin whose column was cleared outside the UI.
        """
        self.assertFalse(GENERAL_POOL_REQUIRES_RECEIVE_LEAD_HANDOVERS)
        self.assertTrue(is_general_pool_member(_member(receive_lead_handovers=False)))
        self.assertTrue(is_general_pool_member(_member(receive_lead_handovers=None)))

    def test_tagged_admins_are_excluded(self):
        self.assertFalse(is_general_pool_member(_member(assigned_locations=["Bentong"])))
        self.assertFalse(is_general_pool_member(_member(assigned_property_types=["Rental"])))
        self.assertFalse(is_general_pool_member(_member(assigned_locations=["Bentong", ""])))

    def test_null_empty_and_blank_tags_are_untagged(self):
        self.assertTrue(is_general_pool_member(_member(
            assigned_locations=None,
            assigned_property_types=None,
        )))
        self.assertTrue(is_general_pool_member(_member(
            assigned_locations=[],
            assigned_property_types=[],
        )))
        self.assertTrue(is_general_pool_member(_member(
            assigned_locations="",
            assigned_property_types="",
        )))
        self.assertTrue(is_general_pool_member(_member(
            assigned_locations=["", "  "],
            assigned_property_types=[None, ""],
        )))

    def test_ai_agent_account_is_excluded_by_name_or_email(self):
        self.assertFalse(is_general_pool_member(_member(full_name="AI Agent")))
        self.assertFalse(is_general_pool_member(_member(full_name="ai_agent", email="human@example.com")))
        self.assertFalse(is_general_pool_member(_member(
            full_name="Office Admin",
            username="ai-agent",
            email="human@example.com",
        )))
        self.assertFalse(is_general_pool_member(_member(
            full_name="Office Admin",
            email="ai-agent@inbox.example",
        )))
        self.assertTrue(is_general_pool_member(_member(
            full_name="Irene Admin",
            email="irene@example.com",
        )))

    def test_legacy_arrays_are_ignored_when_assigned_tags_are_empty(self):
        """Scorer fallback does not see a distinct legacy column on User."""
        user = _member(
            assigned_locations=[],
            assigned_property_types=None,
            specialization_locations=["Bentong"],
            specialization_property_types=["Rental"],
        )
        self.assertTrue(is_general_pool_member(user))

        orm = User(
            username="pool",
            email="pool-orm@example.com",
            hashed_password="x",
            role="admin",
            is_active=True,
            is_approved=True,
            receive_lead_handovers=False,
            assigned_locations=[],
            assigned_property_types=[],
        )
        self.assertEqual(list(orm.specialization_locations), [])
        self.assertTrue(is_general_pool_member(orm))
        orm.specialization_locations = ["Raub"]
        self.assertEqual(orm.assigned_locations, ["Raub"])
        self.assertFalse(is_general_pool_member(orm))

    def test_query_filters_admins_with_null_or_empty_assigned_arrays(self):
        statement = select(User).where(*general_pool_filters())
        sql = str(statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        ))
        self.assertIn("assigned_locations", sql)
        self.assertIn("assigned_property_types", sql)
        self.assertIn("cardinality", sql)
        self.assertIn("array_remove", sql)
        self.assertIn("is_active", sql)
        self.assertIn("is_approved", sql)
        self.assertIn("lower", sql)
        where = sql.split("WHERE", 1)[1]
        self.assertIn("admin", where)
        self.assertNotIn("employee", where)
        self.assertNotIn("receive_lead_handovers", where)
        self.assertNotIn("specialization_locations", sql)
        self.assertNotIn("specialization_property_types", sql)

    def test_resolver_returns_every_qualifying_admin(self):
        first = _member(id="user-first", full_name="First Admin", email="first@example.com")
        second = _member(id="user-second", full_name="Second Admin", email="second@example.com")
        employee = _member(id="user-employee", role="employee", full_name="Employee", email="employee@example.com")
        tagged = _member(
            id="user-tagged",
            full_name="Tagged Admin",
            email="tagged@example.com",
            assigned_locations=["KL"],
        )
        bot = _member(id="user-bot", full_name="AI Agent", email="ai-agent@example.com")
        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = [
            second, employee, tagged, bot, first,
        ]
        found = resolve_general_handover_assignees(db)
        self.assertEqual([row.full_name for row in found], ["Second Admin", "First Admin"])
        db.close.assert_not_called()

    def test_crm_bot_identity_is_excluded_without_a_chatwoot_lookup(self):
        """Notification uses the crm phone, so a missing Chatwoot agent id is not a skip.

        A row whose own name or stored agent id is the bot is still excluded.
        """
        human = _member(id="user-human", full_name="Human Admin", email="human@example.com")
        named_bot = _member(id="user-bot", full_name="AI Agent", email="bot@example.com")
        staged_bot = _member(
            id="user-staged",
            full_name="Human Admin",
            email="staged@example.com",
            chatwoot_agent_id=1,
        )
        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = [human, named_bot, staged_bot]
        with patch.dict(os.environ, _QUIET_ENV, clear=False):
            kept = resolve_general_handover_assignees(db)
        self.assertEqual([row.email for row in kept], ["human@example.com", "staged@example.com"])

        db.query.return_value.filter.return_value.all.return_value = [human, staged_bot]
        staging = dict(_QUIET_ENV)
        staging["APP_ENV"] = "staging"
        with patch.dict(os.environ, staging, clear=False):
            dropped = resolve_general_handover_assignees(db)
        self.assertEqual([row.email for row in dropped], ["human@example.com"])

    def test_empty_pool_posts_no_pool_member_and_keeps_the_admin_alert(self):
        notes = []
        templates = []

        def _note(_cid, content):
            notes.append(content)

        def _template(**kwargs):
            templates.append(kwargs.get("template_name"))
            return {"messages": [{"id": "wamid.1"}]}

        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = []
        with patch("app.services.general_assignee.SessionLocal", return_value=db), \
             patch("app.services.handover_assignee.unassign_agent", return_value=True) as unassign, \
             patch("app.services.lead_handover.send_private_note", side_effect=_note), \
             patch("app.services.lead_handover.send_whatsapp_template", side_effect=_template), \
             patch("app.services.lead_handover.assign_agent") as assign, \
             patch("app.services.lead_handover.get_agent_id_by_email", return_value=9), \
             patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}):
            result = handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent.",
                inbox_id=4,
                photo_urls=["https://inbox.example/rails/active_storage/blobs/photo.jpg"],
            )
        self.assertFalse(result["assignment_verified"])
        self.assertTrue(result["admin_alert"])
        self.assertTrue(result["unassigned"])
        self.assertTrue(any("No general assignee was found" in note for note in notes))
        self.assertTrue(any("is unassigned" in note for note in notes))
        self.assertTrue(any("Photo: https://inbox.example/rails/active_storage/blobs/photo.jpg" in note for note in notes))
        self.assertIn(NO_POOL_MEMBER_NOTE, notes)
        self.assertTrue(any(note.strip() == "no pool member" for note in notes))
        self.assertFalse(any("no pool member" in note and "@" in note for note in notes))
        alert_notes = [note for note in notes if "Admin-only handover" in note]
        self.assertTrue(alert_notes)
        self.assertIn("Irene Leong", alert_notes[0])
        self.assertTrue(templates)
        assign.assert_not_called()
        unassign.assert_called_once_with(453)
        db.close.assert_called()

    def test_unassign_failure_does_not_claim_the_conversation_was_cleared(self):
        notes = []

        def _note(_cid, content):
            notes.append(content)

        with patch("app.services.handover_assignee.resolve_general_pool", return_value={"users": [], "error": None}), \
             patch("app.services.handover_assignee.unassign_agent", return_value=False), \
             patch("app.services.lead_handover.send_private_note", side_effect=_note), \
             patch("app.services.lead_handover.send_whatsapp_template", return_value={"messages": [{"id": "1"}]}), \
             patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}):
            result = handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent.",
                photo_urls=[],
            )
        self.assertFalse(result["unassigned"])
        self.assertTrue(any("Unassign failed" in note for note in notes))
        self.assertTrue(any("Photo: no attachment URL" in note for note in notes))
        self.assertFalse(any("is unassigned" in note for note in notes))
        self.assertIn("no pool member", notes)

    def _pool(self):
        return [
            _member(id="ada", full_name="Ada Admin", email="ada@example.com", phone_number="+60198887777"),
            _member(id="ben", full_name="Ben Admin", email="ben@example.com", phone_number="+60197776666"),
            _member(id="dup", full_name="Irene Duplicate", email="dup@example.com", phone_number="01165144931"),
            _member(id="user-nophone", full_name="No Phone", email="nophone@example.com", phone_number=""),
            _member(
                id="tagged",
                full_name="Tagged Admin",
                email="tagged@example.com",
                phone_number="+60191112222",
                assigned_locations=["KL"],
            ),
            _member(id="bot", full_name="AI Agent", email="ai-agent@example.com", phone_number="+60193334444"),
        ]

    def test_every_qualifying_admin_is_alerted_once_and_deduped(self):
        clear_admin_alert_dedupe()
        notes = []
        templates = []

        def _note(_cid, content):
            notes.append(content)

        def _template(**kwargs):
            templates.append(kwargs)
            return {"messages": [{"id": "wamid.1"}]}

        quiet = dict(_QUIET_ENV)
        quiet["CHATWOOT_ADMIN_TEAM_ID"] = ""
        with patch.dict(os.environ, quiet, clear=False), \
             patch("app.services.handover_assignee.unassign_agent", return_value=True) as unassign, \
             patch("app.services.handover_assignee.assign_team") as assign_team, \
             patch("app.services.lead_handover.assign_agent") as assign_agent, \
             patch("app.services.lead_handover.send_private_note", side_effect=_note), \
             patch("app.services.lead_handover.send_whatsapp_template", side_effect=_template), \
             patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}), \
             self.assertLogs("app.services.general_assignee", level="INFO") as logs:
            result = handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent.",
                assignees=self._pool(),
                photo_urls=["https://inbox.example/photo.jpg"],
            )
            phones = [item["to_phone"] for item in templates]
            self.assertEqual(phones, [
                "+601165144931",
                "+14709202239",
                "+60198887777",
                "+60197776666",
            ])
            self.assertEqual(len(phones), len(set(phones)))
            self.assertTrue(all(item["template_name"] == "new_lead_alert_utility" for item in templates))
            self.assertEqual(result["notified"], ["Ada Admin", "Ben Admin", "Irene Duplicate"])
            self.assertFalse(result["assignment_verified"])
            self.assertTrue(result["unassigned"])
            self.assertFalse(result["team_assigned"])
            self.assertTrue(any("Notified: Ada Admin, Ben Admin, Irene Duplicate." in note for note in notes))
            self.assertTrue(any("Photo: https://inbox.example/photo.jpg" in note for note in notes))
            self.assertNotIn("no pool member", notes)
            self.assertNotIn("Tagged Admin", "\n".join(notes))
            self.assertNotIn("AI Agent", "\n".join(notes))
            self.assertNotIn("No Phone", "\n".join(notes))
            self.assertIn("General pool skip user=user-nophone reason=no_phone", "\n".join(logs.output))
            assign_agent.assert_not_called()
            assign_team.assert_not_called()
            unassign.assert_called_once_with(453)

            again = handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Second photo while the handover is open.",
                assignees=self._pool(),
                handover_active=True,
                alert_already_sent=True,
            )
            self.assertTrue(again["alert_skipped"])
            self.assertEqual(len(templates), 4)
            self.assertEqual(unassign.call_count, 1)

            forget_admin_alert(453)
            handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Fresh photo after resolve.",
                assignees=self._pool(),
                handover_active=False,
                alert_already_sent=False,
            )
            self.assertEqual(len(templates), 8)
            self.assertEqual([item["to_phone"] for item in templates[4:]], phones)

    def test_team_assign_when_configured_and_unassign_when_not(self):
        clear_admin_alert_dedupe()
        notes = []
        admin = _member(id="ada", full_name="Ada Admin", email="ada@example.com", phone_number="+60198887777")
        with patch.dict(os.environ, {"CHATWOOT_ADMIN_TEAM_ID": "15"}, clear=False), \
             patch("app.services.handover_assignee.unassign_agent") as unassign, \
             patch("app.services.handover_assignee.assign_team", return_value=True) as assign_team, \
             patch("app.services.lead_handover.assign_agent") as assign_agent, \
             patch("app.services.lead_handover.send_private_note", side_effect=lambda _cid, content: notes.append(content)), \
             patch("app.services.lead_handover.send_whatsapp_template", return_value={"messages": [{"id": "1"}]}), \
             patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}):
            assigned = handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent.",
                assignees=[admin],
            )
        self.assertTrue(assigned["team_assigned"])
        self.assertEqual(assigned["team_id"], 15)
        self.assertFalse(assigned["unassigned"])
        self.assertFalse(assigned["assignment_verified"])
        assign_team.assert_called_once_with(453, 15)
        unassign.assert_not_called()
        assign_agent.assert_not_called()
        self.assertTrue(any("Notified: Ada Admin." in note for note in notes))
        self.assertNotIn("no pool member", notes)

        notes.clear()
        clear_admin_alert_dedupe()
        with patch.dict(os.environ, {"CHATWOOT_ADMIN_TEAM_ID": ""}, clear=False), \
             patch("app.services.handover_assignee.unassign_agent", return_value=True) as unassign_again, \
             patch("app.services.handover_assignee.assign_team") as assign_team_again, \
             patch("app.services.lead_handover.send_private_note", side_effect=lambda _cid, content: notes.append(content)), \
             patch("app.services.lead_handover.send_whatsapp_template", return_value={"messages": [{"id": "1"}]}), \
             patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}):
            cleared = handover_without_specialist(
                454,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent.",
                assignees=[admin],
            )
        self.assertTrue(cleared["unassigned"])
        self.assertFalse(cleared["team_assigned"])
        unassign_again.assert_called_once_with(454)
        assign_team_again.assert_not_called()
        self.assertTrue(any("Notified: Ada Admin." in note for note in notes))

    def test_lookup_error_does_not_claim_the_pool_was_empty(self):
        notes = []
        with patch("app.services.handover_assignee.resolve_general_pool", return_value={"users": [], "error": "db down"}), \
             patch("app.services.handover_assignee.unassign_agent", return_value=True), \
             patch("app.services.lead_handover.send_private_note", side_effect=lambda _cid, content: notes.append(content)), \
             patch("app.services.lead_handover.send_whatsapp_template", return_value={"messages": [{"id": "1"}]}), \
             patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}):
            handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent.",
            )
        self.assertTrue(any("lookup failed" in note for note in notes))
        self.assertNotIn("no pool member", notes)


if __name__ == "__main__":
    unittest.main()
