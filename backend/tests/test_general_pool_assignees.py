"""General Pool membership for photo no-match and 131026 assignment.

The pool is active, approved, untagged admins. Employees and agents are not
members. One assignee is chosen: earliest created_at, then lowest id, among
users who map to a non-bot Chatwoot agent.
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

    def test_resolver_picks_the_earliest_admin_with_a_chatwoot_agent(self):
        no_agent = _member(
            id="user-no-cw",
            full_name="No Chatwoot",
            email="none@example.com",
            created_at=datetime.datetime(2020, 1, 1),
        )
        later = _member(
            id="user-later",
            full_name="Later Admin",
            email="later@example.com",
            created_at=datetime.datetime(2023, 6, 1),
        )
        earlier = _member(
            id="user-earlier",
            full_name="Earlier Admin",
            email="earlier@example.com",
            created_at=datetime.datetime(2022, 1, 1),
        )
        employee = _member(
            id="user-employee",
            role="employee",
            full_name="Employee",
            email="employee@example.com",
            created_at=datetime.datetime(2019, 1, 1),
        )
        tagged = _member(
            id="user-tagged",
            full_name="Tagged Admin",
            email="tagged@example.com",
            assigned_locations=["KL"],
            created_at=datetime.datetime(2018, 1, 1),
        )
        bot = _member(
            id="user-bot",
            full_name="AI Agent",
            email="ai-agent@example.com",
            created_at=datetime.datetime(2017, 1, 1),
        )
        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = [
            later, no_agent, employee, tagged, bot, earlier,
        ]
        looked_up = []

        def _lookup(email):
            looked_up.append(email)
            if email == "none@example.com":
                return None
            if email == "earlier@example.com":
                return {"id": 15, "name": "Earlier Admin", "email": email}
            if email == "later@example.com":
                return {"id": 16, "name": "Later Admin", "email": email}
            return {"id": 99, "name": "Other", "email": email}

        with patch.dict(os.environ, _QUIET_ENV, clear=False), \
             patch("app.services.general_assignee.get_chatwoot_agent_by_email", side_effect=_lookup), \
             self.assertLogs("app.services.general_assignee", level="INFO") as logs:
            found = resolve_general_handover_assignees(db)
        self.assertEqual([row.full_name for row in found], ["Earlier Admin"])
        self.assertEqual(looked_up, ["none@example.com", "earlier@example.com"])
        self.assertIn(
            "General pool skip user=user-no-cw reason=no_chatwoot_agent",
            "\n".join(logs.output),
        )
        self.assertNotIn("employee@example.com", looked_up)
        self.assertNotIn("ai-agent@example.com", looked_up)
        db.close.assert_not_called()

    def test_chatwoot_ai_agent_is_skipped_and_the_next_admin_is_used(self):
        mapped_to_bot = _member(
            id="user-mapped",
            full_name="System Administrator",
            email="sys@example.com",
            created_at=datetime.datetime(2020, 1, 1),
        )
        human = _member(
            id="user-human",
            full_name="Human Admin",
            email="human@example.com",
            created_at=datetime.datetime(2021, 1, 1),
        )
        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = [mapped_to_bot, human]

        def _lookup(email):
            if email == "sys@example.com":
                return {"id": 7, "name": "AI Agent", "email": email}
            return {"id": 22, "name": "Human Admin", "email": email}

        with patch.dict(os.environ, _QUIET_ENV, clear=False), \
             patch("app.services.general_assignee.get_chatwoot_agent_by_email", side_effect=_lookup), \
             self.assertLogs("app.services.general_assignee", level="INFO") as logs:
            found = resolve_general_handover_assignees(db)
        self.assertEqual([row.email for row in found], ["human@example.com"])
        self.assertIn(
            "General pool skip user=user-mapped reason=bot_account",
            "\n".join(logs.output),
        )

    def test_bot_agent_id_follows_staging_or_explicit_config(self):
        human = _member(
            id="user-human",
            full_name="Human Admin",
            email="human@example.com",
        )
        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = [human]
        agent = {"id": 1, "name": "Human Admin", "email": "human@example.com"}

        with patch.dict(os.environ, _QUIET_ENV, clear=False), \
             patch("app.services.general_assignee.get_chatwoot_agent_by_email", return_value=agent):
            kept = resolve_general_handover_assignees(db)
        self.assertEqual([row.email for row in kept], ["human@example.com"])

        staging = dict(_QUIET_ENV)
        staging["APP_ENV"] = "staging"
        with patch.dict(os.environ, staging, clear=False), \
             patch("app.services.general_assignee.get_chatwoot_agent_by_email", return_value=agent):
            dropped = resolve_general_handover_assignees(db)
        self.assertEqual(dropped, [])

        configured = dict(_QUIET_ENV)
        configured["CHATWOOT_BOT_AGENT_ID"] = "9"
        other = dict(agent)
        other["id"] = 9
        with patch.dict(os.environ, configured, clear=False), \
             patch("app.services.general_assignee.get_chatwoot_agent_by_email", return_value=other):
            by_env = resolve_general_handover_assignees(db)
        self.assertEqual(by_env, [])
        with patch.dict(os.environ, configured, clear=False), \
             patch("app.services.general_assignee.get_chatwoot_agent_by_email", return_value=agent):
            id_one_off_staging = resolve_general_handover_assignees(db)
        self.assertEqual([row.email for row in id_one_off_staging], ["human@example.com"])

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

    def test_pool_member_assignment_replaces_the_previous_agent(self):
        notes = []
        with patch("app.services.handover_assignee.unassign_agent") as unassign, \
             patch("app.services.lead_handover.send_private_note", side_effect=lambda _cid, content: notes.append(content)), \
             patch("app.services.lead_handover.send_whatsapp_template") as template, \
             patch("app.services.lead_handover.assign_agent", return_value=True) as assign, \
             patch("app.services.lead_handover.get_agent_id_by_email", return_value=44), \
             patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}):
            result = handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent.",
                assignees=[{"email": "pool@example.com", "full_name": "Pool Agent"}],
                photo_urls=["https://inbox.example/photo.jpg"],
            )
        self.assertTrue(result["assignment_verified"])
        assign.assert_called_once_with(453, 44)
        unassign.assert_not_called()
        template.assert_not_called()
        self.assertTrue(any("Assigned to Pool Agent" in note for note in notes))
        self.assertTrue(any("Photo: https://inbox.example/photo.jpg" in note for note in notes))
        self.assertNotIn("no pool member", notes)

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
