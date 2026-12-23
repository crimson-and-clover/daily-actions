"""查询交付顺序、全文阅读门槛与垃圾箱未决状态回归测试。"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from inbox_agent.agent import main
from inbox_agent.engine import AgentEngine
from inbox_agent.imap.models import Email
from inbox_agent.memory import InboxMemory, ScheduleItem
from inbox_agent.tools import ToolContext, execute_tool
from inbox_agent.tracker import BatchTracker


def make_email():
    return Email(
        uid=501, message_id="<test@example.com>", subject="待复核邮件",
        from_addr="sender@example.com", to_addr="me@example.com",
        date="2026-11-03", snippet="摘要", body="正文",
    )


def tool(call_id, name, args):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def response(calls):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=calls))])


def _route_args(uids, destination, **extra):
    return {
        "emails": [{"email_uid": uid, "tldr": f"邮件 {uid} 独立处置理由"} for uid in uids],
        "destination": destination,
        **extra,
    }


class TestInboxReviewRegressions(unittest.TestCase):
    def setUp(self):
        self.memory = MagicMock(spec=InboxMemory)
        self.context = ToolContext(
            connection=MagicMock(), repo=MagicMock(), label_service=MagicMock(),
            flag_service=MagicMock(), draft_service=MagicMock(), memory=self.memory,
        )
        self.context.current_emails = [make_email()]
        self.context.repo.read_email_content.side_effect = lambda **args: {
            "status": "success",
            "uid": args["email_uid"],
            "message_id": "<test@example.com>",
            "body": "完整正文",
            "truncated": False,
        }
        self.engine = AgentEngine(api_key="")
        self.engine.client = MagicMock()

    def test_first_query_cannot_unlock_writes_in_same_turn(self):
        self.memory.get_active_schedules.return_value = [{"schedule_id": "old-event", "title": "旧日程"}]
        self.memory.add_schedule.side_effect = ScheduleItem.model_validate
        self.memory.remove_schedule.return_value = True
        create = {"title": "会议", "start_date": "2099-01-01", "message_id": "<test@example.com>"}
        remove = {"schedule_id": "old-event", "message_id": "<test@example.com>"}
        self.engine.client.chat.completions.create.side_effect = [
            response([tool("read", "read_email_content", {"email_uid": 501})]),
            response([
                tool("list", "list_calendar_events", {}),
                tool("early-create", "create_calendar_event", create),
                tool("early-remove", "remove_calendar_event", remove),
            ]),
            response([
                tool("create", "create_calendar_event", create),
                tool("remove", "remove_calendar_event", remove),
            ]),
        ]
        self.engine.run_batch_triage([make_email()], 1, 1, self.context, max_turns=3)
        messages = self.engine.client.chat.completions.create.call_args.kwargs["messages"]
        results = {m["tool_call_id"]: json.loads(m["content"]) for m in messages if m["role"] == "tool"}
        self.assertEqual(results["early-create"]["code"], "calendar_check_required")
        self.assertEqual(results["early-remove"]["code"], "calendar_check_required")
        self.assertEqual(results["create"]["status"], "success")
        self.assertEqual(results["remove"]["status"], "success")
        self.memory.get_active_schedules.assert_called_once()
        self.memory.add_schedule.assert_called_once()
        self.memory.remove_schedule.assert_called_once_with("old-event")

    def test_failed_query_does_not_unlock_next_turn(self):
        self.memory.get_active_schedules.side_effect = RuntimeError("查询失败")
        self.engine.client.chat.completions.create.side_effect = [
            response([tool("read", "read_email_content", {"email_uid": 501})]),
            response([tool("list", "list_calendar_events", {})]),
            response([tool("remove", "remove_calendar_event", {"schedule_id": "old-event", "message_id": "<test@example.com>"})]),
        ]
        self.engine.run_batch_triage([make_email()], 1, 1, self.context, max_turns=3)
        self.memory.remove_schedule.assert_not_called()
        self.assertFalse(self.context.calendar_checked)

    def test_unresolved_spam_keeps_retry_opportunity(self):
        self.memory.is_processed.return_value = False
        self.memory.get_due_schedules.return_value = []
        with (
            patch("inbox_agent.agent.validate_config"),
            patch("inbox_agent.agent.InboxMemory", return_value=self.memory),
            patch("inbox_agent.agent.ImapConnection"),
            patch("inbox_agent.agent.MessageRepo") as repo,
            patch("inbox_agent.agent.AgentEngine") as engine,
            patch("inbox_agent.agent.send_email_html") as send,
        ):
            repo.return_value.fetch_emails.side_effect = [[], [make_email()]]
            engine.return_value.run_batch_triage.return_value = "读取失败，保留未决"
            main()
        self.memory.mark_processed.assert_not_called()
        self.assertFalse(self.memory.is_processed(make_email().message_id))
        send.assert_called_once()

    def test_trash_tool_request_is_rejected_without_mailbox_changes(self):
        result = execute_tool("route_emails", _route_args([501], "trash"), self.context)
        self.assertEqual(result["status"], "error")
        self.context.connection.select_folder.assert_not_called()
        self.context.label_service.route_emails.assert_not_called()

    def test_spam_and_promotions_cannot_be_added_together(self):
        result = execute_tool(
            "route_emails",
            {"emails": [{"email_uid": 501, "tldr": "冲突去向"}], "destination": ["spam", "promotions"]},
            self.context,
        )
        self.assertEqual(result["status"], "error")
        self.context.label_service.route_emails.assert_not_called()

    def test_tool_returns_actual_automatic_removal(self):
        self.context.fully_read_emails[("INBOX", 501)] = "<test@example.com>"
        result = execute_tool("route_emails", _route_args([501], "spam"), self.context)
        self.assertEqual(result["destination"], "spam")
        self.assertEqual(result["affected_uids"], [501])
        self.assertNotIn("added_codes", result)
        self.assertNotIn("removed_codes", result)
        self.context.label_service.route_emails.assert_called_once_with(uids=[501], destination="spam")

    def test_routing_failure_does_not_commit_a_destination(self):
        tracker = BatchTracker()
        self.context.label_service.route_emails.side_effect = RuntimeError("标签变更失败")
        self.engine.client.chat.completions.create.side_effect = [
            response([tool("read", "read_email_content", {"email_uid": 501})]),
            response([tool("route", "route_emails", _route_args([501], "spam"))]),
        ]
        self.engine.run_batch_triage([make_email()], 1, 1, self.context, tracker=tracker, max_turns=2)
        self.memory.mark_processed.assert_not_called()
        self.assertIsNone(tracker.triage_decisions["<test@example.com>"].destination)
        self.assertEqual(tracker.importants, [])
        self.assertEqual(tracker.spams, [])

    def test_engine_and_report_use_final_exclusive_classification(self):
        tracker = BatchTracker()
        self.engine.client.chat.completions.create.side_effect = [
            response([tool("read", "read_email_content", {"email_uid": 501})]),
            response([tool("classify", "route_emails", _route_args([501], "spam"))]),
        ]
        self.engine.run_batch_triage([make_email()], 1, 1, self.context, tracker=tracker, max_turns=2)
        self.assertEqual(len(tracker.spams), 1)
        self.assertEqual(tracker.marketings, [])
        self.assertEqual(tracker.spams_moved_count, 1)
        self.assertEqual(tracker.marketings_moved_count, 0)
        self.assertEqual(tracker.importants, [])
        self.memory.mark_processed.assert_called_once_with("<test@example.com>", is_spam=True)
        # 再次改为留存收件箱后，垃圾分类也必须从最终投影中消失。
        tracker.record_route({"<test@example.com>": "复核后改判留存"}, destination="inbox")
        self.assertEqual(tracker.spams, [])
        self.assertEqual(tracker.marketings, [])
        self.assertEqual(len(tracker.importants), 1)

    def test_historical_classifier_accepts_delete_action(self):
        from inbox_agent.classifier import classify_history_email

        with patch("inbox_agent.classifier.OpenAI") as client:
            client.return_value.chat.completions.create.return_value = SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"action": "delete"})))]
            )
            decision = classify_history_email(make_email(), api_key="test-only")
            self.assertEqual(decision["action"], "delete")
            client.return_value.chat.completions.create.assert_called_once()


if __name__ == "__main__":
    unittest.main()
