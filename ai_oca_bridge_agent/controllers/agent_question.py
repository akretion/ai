# Copyright 2026-TODAY Akretion - Raphael Valyi <raphael.valyi@akretion.com>
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

"""The page a user answers an agent question on, and the collect endpoint.

No custom JS: the Discuss message carries a signed link, this page renders the
choices as a plain POST form (CSRF protected), and the chat message is updated
in place so the conversation shows the outcome. Answering twice, answering
someone else's question, or answering late all render a clear page instead of
failing silently.
"""

import html as html_module
import logging

from odoo import http
from odoo.http import request

_logger = logging.getLogger(__name__)

PAGE = """<!DOCTYPE html>
<html><head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>{title}</title>
<style>
 body {{ font-family: sans-serif; background: #f0f1f5; margin: 0;
        display: flex; justify-content: center; padding: 24px; }}
 .card {{ background: #fff; border-radius: 8px; padding: 24px; max-width: 480px;
         width: 100%%; box-shadow: 0 1px 4px rgba(0,0,0,.15); align-self: flex-start; }}
 h1 {{ font-size: 18px; margin: 0 0 4px; }}
 .agent {{ color: #666; font-size: 13px; margin-bottom: 16px; }}
 .question {{ white-space: pre-wrap; margin-bottom: 20px; }}
 button {{ display: block; width: 100%%; padding: 12px; margin: 8px 0;
          font-size: 15px; border: 1px solid #714B67; border-radius: 6px;
          background: #fff; color: #714B67; cursor: pointer; }}
 button.primary {{ background: #714B67; color: #fff; }}
 .done {{ font-size: 22px; }}
 .hint {{ color: #666; font-size: 13px; margin-top: 16px; }}
</style>
</head><body><div class="card">{body}</div></body></html>"""

ERROR_TITLES = {
    "expired": "This question has expired",
    "already_answered": "Already answered",
    "wrong_user": "Not your question",
    "unknown_choice": "Unknown choice",
}


class AgentQuestion(http.Controller):
    def _get_question(self, token):
        return (
            request.env["ai.bridge.agent.question"]
            .sudo()
            .search([("token", "=", token)], limit=1)
        )

    def _render(self, title, body_html, status=200):
        page = PAGE.format(title=html_module.escape(title), body=body_html)
        return request.make_response(
            page, headers=[("Content-Type", "text/html; charset=utf-8")], status=status
        )

    def _render_error(self, code, question=None):
        title = ERROR_TITLES.get(code, "Cannot answer")
        detail = ""
        if code == "wrong_user" and question:
            detail = (
                f"<p class='hint'>Only "
                f"{html_module.escape(question.user_id.name)} may answer it. "
                f"You are logged in as "
                f"{html_module.escape(request.env.user.name)}.</p>"
            )
        elif code == "already_answered" and question:
            detail = (
                f"<p class='hint'>{html_module.escape(question.answered_by.name)} "
                f"answered: <b>{html_module.escape(question.answer_label or '')}</b>"
                f"</p>"
            )
        elif code == "expired":
            detail = "<p class='hint'>Ask the agent again in the chat.</p>"
        return self._render(title, f"<h1>{html_module.escape(title)}</h1>{detail}", 403)

    @http.route(
        "/ai_agent/question/<string:token>",
        type="http",
        auth="user",
        methods=["GET"],
    )
    def question_page(self, token, **kwargs):
        question = self._get_question(token)
        if not question:
            return request.not_found()
        problem = question._check_answerable(request.env.user)
        if problem:
            return self._render_error(problem, question)
        esc = html_module.escape
        buttons = []
        for index, choice in enumerate(question.choices):
            css = "primary" if index == 0 else ""
            buttons.append(
                f'<button type="submit" name="choice" value="{esc(choice["id"])}"'
                f' class="{css}">{esc(choice["label"])}</button>'
            )
        body = (
            f"<h1>The agent asks:</h1>"
            f'<div class="agent">{esc(question.agent_id.name)} · '
            f"expires {esc(str(question.expires_at))} UTC</div>"
            f'<div class="question">{esc(question.question)}</div>'
            f'<form method="post" action="/ai_agent/question/{esc(token)}/answer">'
            f'<input type="hidden" name="csrf_token" value="{request.csrf_token()}"/>'
            f"{''.join(buttons)}</form>"
            f'<p class="hint">Your answer is recorded as '
            f"{esc(request.env.user.name)} and shown in the conversation.</p>"
        )
        return self._render("Question from the agent", body)

    @http.route(
        "/ai_agent/question/<string:token>/answer",
        type="http",
        auth="user",
        methods=["POST"],
    )
    def question_answer(self, token, choice=None, **kwargs):
        question = self._get_question(token)
        if not question:
            return request.not_found()
        ok, problem = question._answer(request.env.user, choice or "")
        if not ok:
            return self._render_error(problem, question)
        esc = html_module.escape
        body = (
            f'<div class="done">✅</div>'
            f"<h1>Answer recorded</h1>"
            f"<p>You answered: <b>{esc(question.answer_label)}</b></p>"
            f'<p class="hint">The conversation in Discuss shows your answer. '
            f"You can close this tab.</p>"
        )
        return self._render("Answer recorded", body)

    @http.route(
        "/ai_agent/questions/collect",
        type="json",
        auth="public",
        methods=["POST"],
        csrf=False,
    )
    def questions_collect(self, **kwargs):
        """Return the answers waiting for this agent, marking them delivered."""
        auth_header = request.httprequest.headers.get("Authorization", "")
        token = auth_header.replace("Bearer ", "").strip() if auth_header else ""
        agent = request.env["ai.bridge.agent"].sudo()._find_by_token(token)
        if not agent:
            return {"status": "error", "error": "invalid_token"}
        answers = request.env["ai.bridge.agent.question"].sudo()._collect_answers(agent)
        return {"status": "ok", "answers": answers}
