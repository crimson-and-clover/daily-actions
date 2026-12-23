"""批次邮件身份绑定与部分分流核验回归测试。"""

import unittest
from unittest.mock import MagicMock, patch

from inbox_agent.engine import AgentEngine
from inbox_agent.imap.labels import PartialRouteError
from inbox_agent.tools import execute_tool
from inbox_agent.tracker import BatchTracker
from tests import test_email_read_guards as guards
from tests.test_email_read_guards import call, response


def _route_args(uids: list[int], destination: str, **extra) -> dict:
    return {
        "emails": [{"email_uid": uid, "tldr": f"邮件 {uid} 独立处置理由"} for uid in uids],
        "destination": destination,
        **extra,
    }


class TestBatchIdentity(unittest.TestCase):
    def setUp(self):
        fixture = guards.TestEmailReadGuards()
        fixture.setUp()
        self.ctx = fixture.context
        self.mail = self.ctx.current_emails[0]
        self.ctx.fully_read_emails[("INBOX", 1)] = self.mail.message_id

    def test_other_folder_same_uid_is_blocked_even_after_read(self):
        self.ctx.fully_read_emails[("[Gmail]/垃圾邮件", 1)] = "<other>"
        for name, args in [
            ("route_emails", _route_args([1], "promotions", code="spam")),
            ("mark_email_flags", {"email_uids": [1], "is_read": True, "code": "spam"}),
        ]:
            result = execute_tool(name, args, self.ctx)
            self.assertEqual(result["code"], "email_out_of_batch")
        self.ctx.label_service.route_emails.assert_not_called()
        self.ctx.flag_service.mark_flags.assert_not_called()

    def test_mixed_batch_is_rejected_before_any_write(self):
        self.ctx.fully_read_emails[("INBOX", 2)] = "<outside>"
        result = execute_tool("route_emails", _route_args([1, 2], "spam"), self.ctx)
        self.assertEqual(result["code"], "email_out_of_batch")
        self.ctx.label_service.route_emails.assert_not_called()

    def test_read_identity_must_match_batch(self):
        self.ctx.fully_read_emails[("INBOX", 1)] = "<wrong>"
        result = execute_tool("route_emails", _route_args([1], "inbox"), self.ctx)
        self.assertEqual(result["code"], "email_read_required")
        self.ctx.label_service.route_emails.assert_not_called()

    def test_success_returns_resolved_identity_and_folder_alias(self):
        result = execute_tool("route_emails", _route_args([1], "inbox", code="INBOX"), self.ctx)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["source_code"], "inbox")
        self.assertEqual(result["source_folder"], "INBOX")
        self.assertEqual(
            result["affected_emails"],
            [{"uid": 1, "message_id": self.mail.message_id, "tldr": "邮件 1 独立处置理由"}],
        )

    def test_tracker_separates_same_uid_and_preserves_source(self):
        other = self.mail.model_copy(update={"message_id": "<other>", "subject": "另一封"})
        tracker = BatchTracker()
        tracker.register_batch_emails([self.mail, other])
        tracker.record_route({self.mail.message_id: "保留收件箱"}, "inbox")
        tracker.record_route({other.message_id: "垃圾箱中广告"}, "promotions", source_code="spam")
        self.assertEqual(tracker.importants[0]["subject"], self.mail.subject)
        self.assertEqual(tracker.marketings[0]["subject"], "另一封")
        self.assertEqual(tracker.marketings_moved_count, 0)
        with self.assertRaises(ValueError):
            tracker.record_route({"<unknown>": "未知邮件"}, "spam")

    def test_engine_only_commits_successful_batch_identity(self):
        engine = AgentEngine(api_key="test")
        tracker = BatchTracker()
        engine.client.chat.completions.create = MagicMock(side_effect=[
            response([call("r", "read_email_content", {"email_uid": 1})]),
            response([call("bad", "route_emails", _route_args([1], "spam", code="spam"))]),
            response([call("ok", "route_emails", _route_args([1], "inbox"))]),
            response([]),
        ])
        with patch("inbox_agent.engine.build_system_prompt", return_value="system"):
            engine.run_batch_triage([self.mail], 1, 1, self.ctx, tracker=tracker)
        self.ctx.memory.mark_processed.assert_called_once_with(self.mail.message_id, is_spam=False)
        self.ctx.label_service.route_emails.assert_called_once_with(uids=[1], destination="inbox")
        self.assertEqual(tracker.triage_decisions[self.mail.message_id].destination, "inbox")

    def test_engine_records_only_verified_mail_when_route_stops(self):
        other = self.mail.model_copy(update={"uid": 2, "message_id": "<mail-2@example.com>"})
        self.ctx.label_service.route_emails.side_effect = PartialRouteError([1], RuntimeError("第二封核验失败"))
        engine = AgentEngine(api_key="test")
        tracker = BatchTracker()
        engine.client.chat.completions.create = MagicMock(side_effect=[
            response([call("r1", "read_email_content", {"email_uid": 1}), call("r2", "read_email_content", {"email_uid": 2})]),
            response([call("route", "route_emails", _route_args([1, 2], "archive"))]),
            response([]),
            response([]),
        ])
        with patch("inbox_agent.engine.build_system_prompt", return_value="system"):
            engine.run_batch_triage([self.mail, other], 1, 1, self.ctx, tracker=tracker)
        self.ctx.memory.mark_processed.assert_called_once_with(self.mail.message_id, is_spam=False)
        self.assertEqual(tracker.triage_decisions[self.mail.message_id].destination, "archive")
        self.assertIsNone(tracker.triage_decisions[other.message_id].destination)


if __name__ == "__main__":
    unittest.main()
