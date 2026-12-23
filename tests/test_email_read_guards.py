"""验证 Profile 前置校验及完整正文交付门槛。"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from inbox_agent.agent import main
from inbox_agent.engine import AgentEngine
from inbox_agent.imap.models import Email
from inbox_agent.memory import InboxMemory, ScheduleItem
from inbox_agent.tools import ToolContext, execute_tool


def call(call_id, name, args):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def response(calls):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=calls))])


def _route_args(uids, destination, **extra):
    return {
        "emails": [{"email_uid": uid, "tldr": f"邮件 {uid} 独立处置理由"} for uid in uids],
        "destination": destination,
        **extra,
    }


class TestEmailReadGuards(unittest.TestCase):
    def setUp(self):
        self.memory = MagicMock(spec=InboxMemory)
        self.memory.add_schedule.side_effect = ScheduleItem.model_validate
        self.memory.remove_schedule.return_value = True
        self.context = ToolContext(
            connection=MagicMock(), repo=MagicMock(), label_service=MagicMock(),
            flag_service=MagicMock(), draft_service=MagicMock(), memory=self.memory,
        )
        self.context.current_emails = [Email(
            uid=1, message_id="<mail-1@example.com>", subject="会议通知",
            from_addr="sender@example.com", to_addr="me@example.com", date="2026-11-04",
            snippet="摘要", body="完整正文",
        )]
        self.context.calendar_checked = True
        self.context.repo.read_email_content.side_effect = lambda **args: {
            "status": "success", "uid": args["email_uid"],
            "message_id": f"<mail-{args['email_uid']}@example.com>", "body": "完整正文", "truncated": False,
        }

    def read(self, uid=1):
        return execute_tool("read_email_content", {"email_uid": uid}, self.context)

    def test_invalid_profile_stops_before_mailbox_or_memory(self):
        with (
            patch("inbox_agent.agent.validate_config"),
            patch("inbox_agent.agent.load_user_profile", side_effect=ValueError("配置损坏")),
            patch("inbox_agent.agent.ImapConnection") as connection,
            patch("inbox_agent.agent.InboxMemory") as memory,
        ):
            with self.assertRaises(ValueError):
                main()
        connection.assert_not_called()
        memory.assert_not_called()

    def test_writes_require_their_own_complete_source(self):
        tools = [
            ("mark_email_flags", {"email_uids": [1], "is_starred": True}),
            ("create_calendar_event", {"title": "会议", "start_date": "2099-01-01", "message_id": "<mail-1@example.com>"}),
            ("remove_calendar_event", {"schedule_id": "old-event", "message_id": "<mail-1@example.com>"}),
            ("create_email_draft", {"to_addr": "recipient@example.com", "subject": "回复", "body": "正文", "in_reply_to": "<mail-1@example.com>"}),
            ("create_email_draft", {"to_addr": "recipient@example.com", "subject": "新信", "body": "正文", "source_message_id": "<mail-1@example.com>"}),
            ("route_emails", _route_args([1], "inbox")),
        ]
        for name, args in tools:
            with self.subTest(tool=name, stage="unread"):
                self.assertEqual(execute_tool(name, args, self.context)["code"], "email_read_required")
        self.context.label_service.route_emails.assert_not_called()
        self.context.flag_service.mark_flags.assert_not_called()
        self.context.draft_service.create_draft.assert_not_called()
        self.memory.add_schedule.assert_not_called()
        self.memory.remove_schedule.assert_not_called()
        self.read()
        for name, args in tools:
            with self.subTest(tool=name, stage="read"):
                self.assertEqual(execute_tool(name, args, self.context)["status"], "success")

    def test_truncated_or_failed_read_never_unlocks_writes(self):
        for result in ({"status": "success", "truncated": True}, RuntimeError("读取失败")):
            with self.subTest(result=type(result).__name__):
                self.context.fully_read_emails.clear()
                if isinstance(result, Exception):
                    self.context.repo.read_email_content.side_effect = result
                else:
                    self.context.repo.read_email_content.side_effect = None
                    self.context.repo.read_email_content.return_value = result
                self.read()
                blocked = execute_tool("route_emails", _route_args([1], "spam"), self.context)
                self.assertEqual(blocked["code"], "email_read_required")
        self.context.label_service.route_emails.assert_not_called()

    def test_uid_in_another_folder_is_not_authorized(self):
        self.read()
        blocked = execute_tool("route_emails", _route_args([1], "inbox", code="spam"), self.context)
        self.assertEqual(blocked["code"], "email_out_of_batch")
        self.context.label_service.route_emails.assert_not_called()

    def test_batch_requires_every_message_read_before_any_write(self):
        self.context.current_emails.append(self.context.current_emails[0].model_copy(update={"uid": 2, "message_id": "<mail-2@example.com>"}))
        self.read(1)
        args = _route_args([1, 2], "inbox")
        self.assertEqual(execute_tool("route_emails", args, self.context)["code"], "email_read_required")
        self.context.label_service.route_emails.assert_not_called()
        self.read(2)
        self.assertEqual(execute_tool("route_emails", args, self.context)["status"], "success")

    def test_notification_id_is_required_for_cancellation(self):
        self.read(1)
        result = execute_tool("remove_calendar_event", {"schedule_id": "old-event", "message_id": "<different-notice>"}, self.context)
        self.assertEqual(result["code"], "email_read_required")
        self.memory.remove_schedule.assert_not_called()

    def test_draft_without_source_cannot_use_an_unrelated_read(self):
        self.read()
        result = execute_tool("create_email_draft", {"to_addr": "recipient@example.com", "subject": "新信", "body": "正文"}, self.context)
        self.assertEqual(result["code"], "email_read_required")
        self.context.draft_service.create_draft.assert_not_called()

    def test_engine_delivers_full_text_before_flags_and_routing(self):
        engine = AgentEngine(api_key="")
        engine.client = MagicMock()
        engine.client.chat.completions.create.side_effect = [
            response([
                call("read", "read_email_content", {"email_uid": 1}),
                call("early-flag", "mark_email_flags", {"email_uids": [1], "is_starred": True}),
                call("early-route", "route_emails", _route_args([1], "inbox")),
            ]),
            response([
                call("flag", "mark_email_flags", {"email_uids": [1], "is_starred": True}),
                call("route", "route_emails", _route_args([1], "inbox")),
            ]),
        ]
        engine.run_batch_triage(self.context.current_emails, 1, 1, self.context, max_turns=2)
        messages = engine.client.chat.completions.create.call_args.kwargs["messages"]
        results = {m["tool_call_id"]: json.loads(m["content"]) for m in messages if m["role"] == "tool"}
        self.assertEqual(results["early-flag"]["code"], "email_read_required")
        self.assertEqual(results["early-route"]["code"], "email_read_required")
        self.assertEqual(results["route"]["status"], "success")
        self.context.flag_service.mark_flags.assert_called_once()
        self.context.label_service.route_emails.assert_called_once()
        self.memory.mark_processed.assert_called_once_with("<mail-1@example.com>", is_spam=False)

    def test_full_reread_only_unlocks_following_turn(self):
        self.context.repo.read_email_content.side_effect = [
            {"status": "success", "truncated": True, "message_id": "<mail-1@example.com>"},
            {"status": "success", "truncated": False, "message_id": "<mail-1@example.com>"},
        ]
        engine = AgentEngine(api_key="")
        engine.client = MagicMock()
        engine.client.chat.completions.create.side_effect = [
            response([call("short", "read_email_content", {"email_uid": 1})]),
            response([
                call("full", "read_email_content", {"email_uid": 1, "max_length": 10000}),
                call("early", "route_emails", _route_args([1], "inbox")),
            ]),
            response([call("route", "route_emails", _route_args([1], "inbox"))]),
        ]
        engine.run_batch_triage(self.context.current_emails, 1, 1, self.context, max_turns=3)
        self.context.label_service.route_emails.assert_called_once()
        messages = engine.client.chat.completions.create.call_args.kwargs["messages"]
        early = next(json.loads(m["content"]) for m in messages if m.get("tool_call_id") == "early")
        self.assertEqual(early["code"], "email_read_required")

    def test_batch_boundary_discards_previous_full_read(self):
        self.read()
        AgentEngine(api_key="").run_batch_triage(self.context.current_emails, 2, 2, self.context)
        blocked = execute_tool("route_emails", _route_args([1], "inbox"), self.context)
        self.assertEqual(blocked["code"], "email_read_required")


if __name__ == "__main__":
    unittest.main()
