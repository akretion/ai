# Copyright 2026-TODAY Akretion - Raphael Valyi <raphael.valyi@akretion.com>
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import json
import re
import time
from datetime import timedelta

from odoo import fields
from odoo.tests import HttpCase, tagged


@tagged("post_install", "-at_install")
class TestAgentQuestion(HttpCase):
    """Ask flow: gateway asks, user answers on the signed page, agent collects."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ai_user = cls.env["res.users"].create(
            {
                "name": "Ask AI",
                "login": "ask_ai",
                "email": "ask_ai@example.com",
                "groups_id": [(6, 0, [cls.env.ref("base.group_user").id])],
            }
        )
        cls.agent = cls.env["ai.bridge.agent"].create(
            {"name": "Ask Agent", "ai_user_id": cls.ai_user.id}
        )
        cls.user = cls.env["res.users"].create(
            {
                "name": "Asked User",
                "login": "asked_user",
                "password": "asked_password",
                "email": "asked@example.com",
                "groups_id": [(6, 0, [cls.env.ref("base.group_user").id])],
            }
        )
        cls.other_user = cls.env["res.users"].create(
            {
                "name": "Other User",
                "login": "other_user",
                "password": "other_password",
                "email": "other@example.com",
                "groups_id": [(6, 0, [cls.env.ref("base.group_user").id])],
            }
        )
        cls.channel = cls.env["discuss.channel"].create(
            {"name": "Ask channel", "channel_type": "channel"}
        )

    def _post_webhook(self, payload):
        body = json.dumps(payload)
        timestamp = str(int(time.time()))
        signature = self.agent._compute_signature(timestamp, body)
        return self.url_open(
            f"/ai_agent/webhook/{self.agent.webhook_token}",
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-AI-Agent-Timestamp": timestamp,
                "X-AI-Agent-Signature": f"sha256={signature}",
            },
        )

    def _ask(self, **overrides):
        payload = {
            "action": "ask",
            "channel_id": self.channel.id,
            "user_id": self.user.id,
            "question": "Delete the 3 draft invoices?",
            "choices": [
                {"id": "approve", "label": "Approve"},
                {"id": "refuse", "label": "Refuse"},
            ],
        }
        payload.update(overrides)
        response = self._post_webhook(payload)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["result"]

    def _csrf(self, page):
        return re.search(r'csrf_token" value="([^"]+)"', page).group(1)

    def test_ask_creates_question_and_posts_message(self):
        result = self._ask(question_ref="q-1")
        self.assertEqual(result["status"], "ok")
        question = self.env["ai.bridge.agent.question"].browse(result["question_id"])
        self.assertEqual(question.state, "pending")
        self.assertEqual(question.user_id, self.user)
        self.assertIn(question.token, result["answer_url"])
        message = question.question_message_id
        self.assertTrue(message)
        self.assertEqual(message.model, "discuss.channel")
        self.assertIn("Delete the 3 draft invoices?", message.body)
        self.assertIn(f"/ai_agent/question/{question.token}", message.body)
        self.assertIn("Approve", message.body)
        # Idempotent: asking again with the same ref returns the same row.
        again = self._ask(question_ref="q-1")
        self.assertEqual(again["question_id"], question.id)
        self.assertTrue(again["duplicate"])

    def test_answer_flow_end_to_end(self):
        result = self._ask()
        question = self.env["ai.bridge.agent.question"].browse(result["question_id"])
        self.authenticate("asked_user", "asked_password")
        page = self.url_open(f"/ai_agent/question/{question.token}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Delete the 3 draft invoices?", page.text)
        response = self.url_open(
            f"/ai_agent/question/{question.token}/answer",
            data={"choice": "approve", "csrf_token": self._csrf(page.text)},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Answer recorded", response.text)
        self.assertEqual(question.state, "answered")
        self.assertEqual(question.answer, "approve")
        self.assertEqual(question.answered_by, self.user)
        # The chat message shows the outcome.
        self.assertIn("✅", question.question_message_id.body)
        self.assertIn("Approve", question.question_message_id.body)
        # The agent collects the answer exactly once.
        collected = self.url_open(
            "/ai_agent/questions/collect",
            data=json.dumps({}),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.agent.webhook_token}",
            },
        ).json()["result"]
        self.assertEqual(collected["status"], "ok")
        self.assertEqual(len(collected["answers"]), 1)
        self.assertEqual(collected["answers"][0]["answer"], "approve")
        self.assertEqual(question.state, "delivered")
        collected_again = self.url_open(
            "/ai_agent/questions/collect",
            data=json.dumps({}),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.agent.webhook_token}",
            },
        ).json()["result"]
        self.assertEqual(collected_again["answers"], [])

    def test_wrong_user_cannot_answer(self):
        result = self._ask()
        question = self.env["ai.bridge.agent.question"].browse(result["question_id"])
        self.authenticate("other_user", "other_password")
        page = self.url_open(f"/ai_agent/question/{question.token}")
        self.assertEqual(page.status_code, 403)
        self.assertIn("Not your question", page.text)
        self.assertEqual(question.state, "pending")

    def test_expired_question_refuses_answer(self):
        result = self._ask()
        question = self.env["ai.bridge.agent.question"].browse(result["question_id"])
        question.expires_at = fields.Datetime.now() - timedelta(hours=1)
        self.authenticate("asked_user", "asked_password")
        page = self.url_open(f"/ai_agent/question/{question.token}")
        self.assertEqual(page.status_code, 403)
        self.assertIn("expired", page.text)
        self.assertEqual(question.state, "expired")

    def test_second_answer_refused(self):
        result = self._ask()
        question = self.env["ai.bridge.agent.question"].browse(result["question_id"])
        self.authenticate("asked_user", "asked_password")
        page = self.url_open(f"/ai_agent/question/{question.token}")
        csrf = self._csrf(page.text)
        first = self.url_open(
            f"/ai_agent/question/{question.token}/answer",
            data={"choice": "refuse", "csrf_token": csrf},
        )
        self.assertEqual(first.status_code, 200)
        second = self.url_open(
            f"/ai_agent/question/{question.token}/answer",
            data={"choice": "approve", "csrf_token": csrf},
        )
        self.assertEqual(second.status_code, 403)
        self.assertIn("Already answered", second.text)
        self.assertEqual(question.answer, "refuse")

    def test_default_choices_when_missing(self):
        result = self._ask(choices=None, question="Proceed?")
        question = self.env["ai.bridge.agent.question"].browse(result["question_id"])
        self.assertEqual([c["id"] for c in question.choices], ["approve", "refuse"])
