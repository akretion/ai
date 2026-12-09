# Copyright 2026-TODAY Akretion - Raphael Valyi <raphael.valyi@akretion.com>
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import json
import time

from odoo.tests import HttpCase, tagged


@tagged("post_install", "-at_install")
class TestMultiAgent(HttpCase):
    """Several agents in one channel: mention routing and handoff."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        group_user = cls.env.ref("base.group_user")
        group_agent = cls.env.ref("ai_oca_bridge_agent.group_agent_user")
        # Production parity: an agent's AI user carries ai_bridge_id, which is
        # also the link the message loop guard uses to recognize AI authors.
        cls.ai_bridge = cls.env["ai.bridge"].create(
            {"name": "Test Bridge", "usage": "chatter"}
        )

        def make_user(name, login, ai=False):
            values = {
                "name": name,
                "login": login,
                "email": f"{login}@example.com",
                "groups_id": [(6, 0, [group_user.id])],
            }
            if ai:
                values["ai_bridge_id"] = cls.ai_bridge.id
            return cls.env["res.users"].create(values)

        cls.ai_user1 = make_user("Primary AI", "primary_ai", ai=True)
        cls.ai_user2 = make_user("Specialist AI", "specialist_ai", ai=True)
        cls.ai_user3 = make_user("Outsider AI", "outsider_ai", ai=True)
        cls.agent1 = cls.env["ai.bridge.agent"].create(
            {"name": "Primary", "ai_user_id": cls.ai_user1.id}
        )
        cls.agent2 = cls.env["ai.bridge.agent"].create(
            {"name": "Specialist", "ai_user_id": cls.ai_user2.id}
        )
        cls.agent3 = cls.env["ai.bridge.agent"].create(
            {"name": "Outsider", "ai_user_id": cls.ai_user3.id}
        )
        cls.user = cls.env["res.users"].create(
            {
                "name": "Talking User",
                "login": "talking_user",
                "password": "talking_password",
                "email": "talking@example.com",
                "groups_id": [(6, 0, [group_user.id, group_agent.id])],
            }
        )

    def _make_channel(self, member_users, agent=None):
        channel = self.env["discuss.channel"].create(
            {
                "name": "multi-agent channel",
                "channel_type": "channel",
                "agent_id": agent.id if agent else False,
            }
        )
        channel.add_members([u.partner_id.id for u in member_users])
        return channel

    def _post(self, channel, body="hello", partner_ids=None):
        return (
            channel.with_user(self.user.id)
            .with_context(mail_create_nosubscribe=True, mail_notrack=True)
            .message_post(
                body=body,
                partner_ids=partner_ids or [],
                message_type="comment",
                subtype_xmlid="mail.mt_comment",
            )
        )

    def _queued(self, channel, agent):
        return self.env["ai.bridge.agent.message"].search(
            [("channel_id", "=", channel.id), ("agent_id", "=", agent.id)]
        )

    def _post_webhook(self, agent, payload):
        body = json.dumps(payload)
        timestamp = str(int(time.time()))
        signature = agent._compute_signature(timestamp, body)
        return self.url_open(
            f"/ai_agent/webhook/{agent.webhook_token}",
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-AI-Agent-Timestamp": timestamp,
                "X-AI-Agent-Signature": f"sha256={signature}",
            },
        )

    def test_mention_routes_to_the_mentioned_agent_only(self):
        channel = self._make_channel(
            [self.user, self.ai_user1, self.ai_user2], agent=self.agent1
        )
        self._post(
            channel,
            "@Specialist what do you think?",
            partner_ids=[self.ai_user2.partner_id.id],
        )
        self.assertEqual(len(self._queued(channel, self.agent2)), 1)
        self.assertEqual(len(self._queued(channel, self.agent1)), 0)

    def test_unmentioned_routes_to_the_channel_agent(self):
        channel = self._make_channel(
            [self.user, self.ai_user1, self.ai_user2], agent=self.agent1
        )
        self._post(channel, "anyone here?")
        self.assertEqual(len(self._queued(channel, self.agent1)), 1)
        self.assertEqual(len(self._queued(channel, self.agent2)), 0)

    def test_mention_of_two_agents_queues_for_both(self):
        channel = self._make_channel(
            [self.user, self.ai_user1, self.ai_user2], agent=self.agent1
        )
        self._post(
            channel,
            "@Primary @Specialist fight it out",
            partner_ids=[
                self.ai_user1.partner_id.id,
                self.ai_user2.partner_id.id,
            ],
        )
        self.assertEqual(len(self._queued(channel, self.agent1)), 1)
        self.assertEqual(len(self._queued(channel, self.agent2)), 1)

    def test_handoff_switches_the_channel_agent(self):
        # agent2's AI user is NOT a member yet: the handoff must pull it in.
        channel = self._make_channel([self.user, self.ai_user1], agent=self.agent1)
        response = self._post_webhook(
            self.agent1,
            {
                "action": "handoff",
                "channel_id": channel.id,
                "agent_id": self.agent2.id,
            },
        )
        result = response.json()["result"]
        self.assertEqual(result["status"], "ok", response.text)
        self.assertEqual(channel.agent_id, self.agent2)
        self.assertIn(self.ai_user2.partner_id, channel.channel_member_ids.partner_id)
        note = self.env["mail.message"].search(
            [("model", "=", "discuss.channel"), ("res_id", "=", channel.id)],
            order="id desc",
            limit=1,
        )
        self.assertIn("handed the conversation over", note.body)
        # Follow-up messages now route to the new agent without a mention.
        self._post(channel, "still there?")
        self.assertEqual(len(self._queued(channel, self.agent2)), 1)
        self.assertEqual(len(self._queued(channel, self.agent1)), 0)

    def test_handoff_refused_for_an_outsider_agent(self):
        channel = self._make_channel([self.user, self.ai_user1], agent=self.agent1)
        response = self._post_webhook(
            self.agent3,
            {
                "action": "handoff",
                "channel_id": channel.id,
                "agent_id": self.agent3.id,
            },
        )
        result = response.json()["result"]
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"], "not_in_channel")
        self.assertEqual(channel.agent_id, self.agent1)

    def test_post_message_can_mention_a_user(self):
        channel = self._make_channel([self.user, self.ai_user1], agent=self.agent1)
        response = self._post_webhook(
            self.agent1,
            {
                "action": "post_message",
                "channel_id": channel.id,
                "body": "Fixed! Please check.",
                "mention_user_ids": [self.user.id],
            },
        )
        self.assertEqual(response.json()["result"]["status"], "ok", response.text)
        message = self.env["mail.message"].search(
            [("model", "=", "discuss.channel"), ("res_id", "=", channel.id)],
            order="id desc",
            limit=1,
        )
        self.assertIn(self.user.partner_id, message.partner_ids)
