# Copyright 2026-TODAY Akretion - Raphael Valyi <raphael.valyi@akretion.com>
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

"""Questions an agent asks one user, answered from Discuss.

Shaped after MCP elicitation: a message plus a small set of choices, one of
which the user picks (``accept``/``decline``/``cancel`` semantics live in the
labels the agent sends). Free text is deliberately out of scope: the agent can
offer an "Other" choice and read the user's reply in the channel.

The flow: the gateway pushes an ``ask`` action, the row is created and a chat
message with a signed single-purpose link is posted in the channel; the user
opens the page (their Odoo session authenticates them), clicks a choice; the
chat message is updated in place (Discuss refreshes over the bus) and the
gateway collects the answer with ``/ai_agent/questions/collect``.
"""

import re
import secrets
from datetime import timedelta

from markupsafe import Markup

from odoo import api, fields, models

#: How long a question waits for an answer.
DEFAULT_TTL_HOURS = 4
MAX_CHOICES = 10
MAX_LABEL = 120
CHOICE_ID_RE = re.compile(r"^[a-z0-9_-]{1,40}$")


class AiBridgeAgentQuestion(models.Model):
    _name = "ai.bridge.agent.question"
    _description = "Question asked by an AI agent"
    _order = "id desc"

    agent_id = fields.Many2one(
        "ai.bridge.agent", required=True, ondelete="cascade", index=True
    )
    user_id = fields.Many2one(
        "res.users",
        string="Asked User",
        required=True,
        ondelete="cascade",
        index=True,
        help="Only this user may answer.",
    )
    channel_id = fields.Many2one("discuss.channel", required=True, index=True)
    queue_message_id = fields.Many2one(
        "ai.bridge.agent.message",
        ondelete="set null",
        help="Queued message the agent was processing when it asked.",
    )
    question_message_id = fields.Many2one(
        "mail.message",
        string="Chat Message",
        readonly=True,
        help="Discuss message carrying the answer link; updated on answer.",
    )
    question = fields.Text(required=True)
    choices = fields.Json(
        required=True,
        help="List of {id, label} the user picks one of.",
    )
    question_ref = fields.Char(
        index=True,
        help="Idempotency key from the agent: asking twice with the same ref "
        "returns the same question.",
    )
    token = fields.Char(
        required=True,
        index=True,
        copy=False,
        default=lambda self: secrets.token_urlsafe(32),
    )
    state = fields.Selection(
        [
            ("pending", "Pending"),
            ("answered", "Answered"),
            ("delivered", "Collected by agent"),
            ("expired", "Expired"),
        ],
        default="pending",
        required=True,
        index=True,
    )
    answer = fields.Char(readonly=True)
    answer_label = fields.Char(readonly=True)
    answered_by = fields.Many2one("res.users", readonly=True)
    answered_at = fields.Datetime(readonly=True)
    expires_at = fields.Datetime(required=True)
    company_id = fields.Many2one(
        "res.company",
        default=lambda self: self.env.company,
        index=True,
    )

    # ------------------------------------------------------------- creation
    @api.model
    def _normalize_choices(self, raw_choices):
        """Turn the agent payload into a list of {id, label}, or None.

        Accepts ["Approve", ...] or [{"id": "approve", "label": "Approve"}].
        Defaults to approve/refuse when nothing usable is sent.
        """
        choices = []
        for item in (raw_choices or [])[:MAX_CHOICES]:
            if isinstance(item, str):
                label = item.strip()
                choice_id = re.sub(r"[^a-z0-9_-]", "", label.lower().replace(" ", "_"))
            elif isinstance(item, dict):
                label = str(item.get("label") or "").strip()
                choice_id = str(item.get("id") or "").strip()
            else:
                continue
            if not label:
                continue
            if not CHOICE_ID_RE.match(choice_id):
                choice_id = re.sub(r"[^a-z0-9_-]", "", label.lower().replace(" ", "_"))
            if not CHOICE_ID_RE.match(choice_id):
                continue
            if choice_id in {c["id"] for c in choices}:
                continue
            choices.append({"id": choice_id, "label": label[:MAX_LABEL]})
        if not choices:
            choices = [
                {"id": "approve", "label": "Approve"},
                {"id": "refuse", "label": "Refuse"},
            ]
        return choices

    @api.model
    def _create_question(self, agent, data):
        """Create the row and post its message. Returns (record, error dict)."""
        question_text = (data.get("question") or "").strip()
        if not question_text:
            return self.browse(), {"error": "missing_question"}
        channel = self.env["discuss.channel"].sudo().browse(data.get("channel_id") or 0)
        if not channel.exists():
            return self.browse(), {"error": "channel_not_found"}
        user = self.env["res.users"].sudo().browse(data.get("user_id") or 0)
        if not user.exists() or not user.active:
            return self.browse(), {"error": "unknown_user"}
        ref = (data.get("question_ref") or "").strip()[:128]
        if ref:
            existing = self.search(
                [
                    ("agent_id", "=", agent.id),
                    ("question_ref", "=", ref),
                    ("state", "in", ("pending", "answered")),
                ],
                limit=1,
            )
            if existing:
                return existing, {"duplicate": True}
        ttl = data.get("ttl_hours") or DEFAULT_TTL_HOURS
        try:
            ttl = min(max(float(ttl), 0.25), 72)
        except (TypeError, ValueError):
            ttl = DEFAULT_TTL_HOURS
        question = self.create(
            {
                "agent_id": agent.id,
                "user_id": user.id,
                "channel_id": channel.id,
                "queue_message_id": data.get("queue_id") or False,
                "question": question_text[:4000],
                "choices": self._normalize_choices(data.get("choices")),
                "question_ref": ref or False,
                "expires_at": fields.Datetime.now() + timedelta(hours=ttl),
            }
        )
        question._post_question_message()
        return question, None

    # ------------------------------------------------------------- rendering
    def _get_answer_url(self):
        self.ensure_one()
        base = self.env["ir.config_parameter"].sudo().get_base_url()
        return f"{base}/ai_agent/question/{self.token}"

    def _question_body(self, answered=False):
        """The chat message: question, choices, link, and later the answer."""
        self.ensure_one()
        esc = lambda s: Markup.escape(s)  # noqa: E731
        parts = [
            Markup("<p>🤖 <b>Question from %s</b></p>") % esc(self.agent_id.name),
            Markup("<p>%s</p>") % esc(self.question),
            Markup("<ol>%s</ol>")
            % Markup(
                "".join(Markup("<li>%s</li>") % esc(c["label"]) for c in self.choices)
            ),
        ]
        if answered:
            parts.append(
                Markup("<p>✅ <b>%s</b> answered: <b>%s</b> (%s)</p>")
                % (
                    esc(self.answered_by.name),
                    esc(self.answer_label),
                    esc(fields.Datetime.to_string(self.answered_at)),
                )
            )
        else:
            parts.append(
                Markup(
                    '<p><a href="%s" target="_blank">👉 Answer this question</a>'
                    " — one click, expires %s</p>"
                )
                % (
                    esc(self._get_answer_url()),
                    esc(fields.Datetime.to_string(self.expires_at)),
                )
            )
        return Markup("").join(parts)

    def _post_question_message(self):
        """Post the question in the channel as the AI user."""
        self.ensure_one()
        ai_user = self.agent_id.ai_user_id
        if not ai_user:
            return
        message = (
            self.channel_id.with_user(ai_user.id)
            .with_context(mail_create_nosubscribe=True, mail_notrack=True)
            .message_post(
                body=self._question_body(),
                message_type="comment",
                subtype_xmlid="mail.mt_comment",
            )
        )
        self.question_message_id = message.id

    # -------------------------------------------------------------- answering
    def _check_answerable(self, user):
        """None when ``user`` may answer now, else an error code."""
        self.ensure_one()
        if self.state == "expired" or (
            self.state == "pending" and self.expires_at <= fields.Datetime.now()
        ):
            if self.state == "pending":
                self.state = "expired"
            return "expired"
        if self.state != "pending":
            return "already_answered"
        if user != self.user_id:
            return "wrong_user"
        return None

    def _answer(self, user, choice_id):
        """Record ``choice_id`` as the answer. Returns (ok, error code)."""
        self.ensure_one()
        problem = self._check_answerable(user)
        if problem:
            return False, problem
        choice = next((c for c in self.choices if c["id"] == choice_id), None)
        if not choice:
            return False, "unknown_choice"
        now = fields.Datetime.now()
        self.write(
            {
                "state": "answered",
                "answer": choice["id"],
                "answer_label": choice["label"],
                "answered_by": user.id,
                "answered_at": now,
            }
        )
        if self.question_message_id:
            # Discuss refreshes the message over the bus on write.
            self.question_message_id.sudo().write(
                {"body": self._question_body(answered=True)}
            )
        return True, None

    def _as_answer_payload(self):
        self.ensure_one()
        return {
            "question_id": self.id,
            "question_ref": self.question_ref or False,
            "queue_id": self.queue_message_id.id or False,
            "channel_id": self.channel_id.id,
            "user_id": self.user_id.id,
            "question": self.question,
            "answer": self.answer,
            "answer_label": self.answer_label,
            "answered_by": self.answered_by.id,
            "answered_at": fields.Datetime.to_string(self.answered_at),
        }

    @api.model
    def _collect_answers(self, agent):
        """Return the answers waiting for this agent and mark them delivered."""
        answered = self.search(
            [("agent_id", "=", agent.id), ("state", "=", "answered")],
            order="id asc",
            limit=100,
        )
        payload = [question._as_answer_payload() for question in answered]
        answered.write({"state": "delivered"})
        return payload

    @api.model
    def _cron_expire_questions(self):
        """Expire the questions nobody answered in time."""
        self.search(
            [("state", "=", "pending"), ("expires_at", "<=", fields.Datetime.now())]
        ).write({"state": "expired"})
