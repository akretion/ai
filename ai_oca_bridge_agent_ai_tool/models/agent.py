# Copyright 2026-TODAY Akretion - Raphael Valyi <raphael.valyi@akretion.com>
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import time
import uuid

from odoo import _, fields, models
from odoo.exceptions import AccessError


class AiBridgeAgent(models.Model):
    _inherit = "ai.bridge.agent"

    approve_write_tools = fields.Boolean(
        string="Ask before writing",
        default=True,
        help="A tool that changes records asks the user to approve it in "
        "Discuss first, and only runs when the answer is 'Approve'.",
    )
    approval_timeout_seconds = fields.Integer(
        string="Approval Timeout",
        default=180,
        help="How long the assistant waits for an approval before it refuses "
        "the tool and tells the model so.",
    )

    tool_ids = fields.Many2many(
        "ai.tool",
        "ai_bridge_agent_tool_rel",
        "agent_id",
        "tool_id",
        string="Tools",
        help="Declared operations this agent may perform. Empty means the "
        "agent performs none: tools are assigned explicitly, because a tool "
        "that mutates records must not reach an agent by accident. Skills "
        "bring their own tools on top of these. Data read is a separate "
        "question, answered by the grants under Hermes > Data access.",
    )
    readonly_tools = fields.Boolean(
        string="Only read-only tools",
        help="Refuse every tool not flagged as read-only. Use it for an agent "
        "whose answer must never change a record.",
    )

    def _get_declared_tools(self, user):
        """Tools of this agent: its own, plus the ones its skills carry.

        Same idea as the Enterprise skills bundles: a skill is a prompt *and*
        the tools it expects, so reusing the skill does not mean re-picking
        tools on every agent.
        """
        self.ensure_one()
        tools = self.tool_ids | self.skill_ids.tool_ids
        tools = tools.filtered(lambda tool: tool._is_usable_by(user))
        if self.readonly_tools:
            tools = tools.filtered("readonly")
        return tools

    def _find_declared_tool(self, user, name):
        """The tool this agent may run under that name, if usable."""
        self.ensure_one()
        tools = (self.tool_ids | self.skill_ids.tool_ids).filtered(
            lambda tool: tool.name == name
        )
        if len(tools) > 1:
            # Two tools sharing a name would make the call ambiguous, which is
            # the kind of accident a silent pick would hide.
            return None
        tools = tools.filtered(lambda tool: tool._is_usable_by(user))
        if self.readonly_tools:
            tools = tools.filtered("readonly")
        return tools[:1]

    # ------------------------------------------------------------- approvals
    #: The ai_tool_orm functions that change records. A tool set up for a need
    #: says it with its ``orm_operation``; the generic ones only with the name
    #: of the function they run.
    WRITE_FUNCTIONS = frozenset(
        {
            "_ai_orm_create_records",
            "_ai_orm_update_records",
            "_ai_orm_archive_records",
            "_ai_orm_delete_records",
        }
    )
    WRITE_OPERATIONS = ("create", "update", "archive", "delete")

    def _tool_needs_approval(self, tool):
        """Whether running this tool must be approved by the person first.

        Only the operations that CHANGE records: ``readonly`` alone is not
        enough, because a tool that does not say it is read-only (the date, a
        report...) is not a write either.
        """
        self.ensure_one()
        if not self.approve_write_tools:
            return False
        if tool.function_name in self.WRITE_FUNCTIONS:
            return True
        if "orm_operation" in tool._fields:
            return tool.orm_operation in self.WRITE_OPERATIONS
        return False

    def _approval_channel(self, user):
        """The DM between the person and the AI user: always theirs to open."""
        self.ensure_one()
        info = (
            self.env["discuss.channel"]
            .with_user(user)
            .channel_get([self.ai_user_id.partner_id.id])
        )
        return self.env["discuss.channel"].browse(info["id"])

    def _ask_tool_approval(self, user, tool, arguments):
        """Ask the person to approve running ``tool``, and wait for the answer.

        A write never runs on the model's word alone: the question is posted in
        Discuss (the same page as any other question of the assistant), and the
        tool runs only when the answer is ``approve``. A refusal, an expiry or
        the timeout raises AccessError, which the caller turns into
        ``tool_refused``.

        TODO: replace with OCA ai_tool_confirm (#168) when it lands on 18.0: it
        approves a write from an ai.tool.request form plus an activity, runs it
        as the approver and keeps the audit trail. Until then this gate makes
        sure a write tool of ai_tool_orm is never executed because the model
        said it should be; it reuses the question model of the clarify flow
        instead of inventing a second one.
        """
        self.ensure_one()
        channel = self._approval_channel(user)
        summary = ", ".join(sorted(arguments or {})) or _("no argument")
        question, error = (
            self.env["ai.bridge.agent.question"]
            .sudo()
            ._create_question(
                self,
                {
                    "user_id": user.id,
                    "channel_id": channel.id,
                    "question": _(
                        "The assistant wants to run %(tool)s (%(arguments)s). "
                        "Approve it?",
                        tool=tool.name,
                        arguments=summary,
                    )[:500],
                    "choices": [
                        {"id": "approve", "label": _("Approve")},
                        {"id": "refuse", "label": _("Refuse")},
                    ],
                    "question_ref": f"tool-approval:{tool.id}:{uuid.uuid4().hex}",
                },
            )
        )
        if error:
            raise AccessError(
                _("The approval of %(tool)s could not be requested.", tool=tool.name)
            )
        timeout = max(self.approval_timeout_seconds or 0, 10)
        deadline = time.monotonic() + timeout
        while question.state == "pending" and time.monotonic() < deadline:
            # The answer comes from another request: the transaction must not
            # keep the row (nor the cursor) while we wait for it. This runs in
            # a public JSON call, not inside a business transaction, so the usual
            # "never commit" rule does not apply here.
            self.env.cr.commit()  # pylint: disable=E8102
            time.sleep(2)
            self.env.invalidate_all()
        if question.state == "answered" and question.answer == "approve":
            return True
        if question.state == "answered":
            raise AccessError(_("The user refused %(tool)s.", tool=tool.name))
        raise AccessError(
            _("The approval of %(tool)s was not given in time.", tool=tool.name)
        )
