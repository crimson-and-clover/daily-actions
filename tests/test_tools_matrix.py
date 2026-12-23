import unittest
from unittest.mock import MagicMock, patch

from pydantic import ValidationError

from inbox_agent.imap.connection import ImapConnection
from inbox_agent.imap.flags import FlagService
from inbox_agent.imap.labels import LABEL_SPECS, LabelService, labels_to_codes
from inbox_agent.imap.models import Email
from inbox_agent.imap.repo import MessageRepo
from inbox_agent.memory import InboxMemory
from inbox_agent.tools import (
    CreateCalendarEventArgs,
    MarkFlagsArgs,
    RemoveCalendarEventArgs,
    RouteEmailsArgs,
    ToolContext,
    execute_tool,
)
from utils.timezone import parse_bjt_datetime


class TestToolSchemas(unittest.TestCase):
    """测试工具参数 Pydantic 模型的严格校验逻辑"""

    def test_create_calendar_event_args_date_format(self):
        # 合法 YYYY-MM-DD
        args = CreateCalendarEventArgs(
            title="季度复盘会",
            start_date="2026-10-25",
            end_date="2026-10-26",
            message_id="<msg-001@example.com>",
        )
        self.assertEqual(args.start_date, "2026-10-25")
        self.assertEqual(args.end_date, "2026-10-26")
        self.assertEqual(args.message_id, "<msg-001@example.com>")
        self.assertFalse(hasattr(args, "email_uid"))

        # 错误日期格式 2026/10/25 应触发 ValidationError
        with self.assertRaises(ValidationError):
            CreateCalendarEventArgs(
                title="季度复盘会",
                start_date="2026/10/25",
                message_id="<msg-001@example.com>",
            )

        # 错误日期格式 2026-1-1 应触发 ValidationError
        with self.assertRaises(ValidationError):
            CreateCalendarEventArgs(
                title="季度复盘会",
                start_date="2026-1-1",
                message_id="<msg-001@example.com>",
            )

        # 缺少 message_id 应触发 ValidationError
        with self.assertRaises(ValidationError):
            CreateCalendarEventArgs.model_validate({
                "title": "季度复盘会",
                "start_date": "2026-10-25",
            })

    def test_route_emails_args_defaults(self):
        args = RouteEmailsArgs(
            emails=[{"email_uid": 1, "tldr": "重要工作邮件"}, {"email_uid": 2, "tldr": "重要个人来信"}],
            destination="inbox",
        )
        self.assertIsNone(args.code)
        self.assertEqual(args.destination, "inbox")
        self.assertEqual(args.email_uids, [1, 2])

    def test_mark_flags_args_defaults(self):
        args = MarkFlagsArgs(email_uids=[3])
        self.assertIsNone(args.code)
        self.assertIsNone(args.is_read)
        self.assertIsNone(args.is_starred)

    def test_remove_calendar_event_args(self):
        args = RemoveCalendarEventArgs(schedule_id="sch-123456", message_id="<cancel@example.com>")
        self.assertEqual(args.schedule_id, "sch-123456")
        self.assertEqual(args.message_id, "<cancel@example.com>")
        with self.assertRaises(ValidationError):
            RemoveCalendarEventArgs.model_validate({})


class TestToolHandlersAndDispatcher(unittest.TestCase):
    """测试统一工具分发与执行器 (纯净无状态执行)"""

    def setUp(self):
        self.mock_conn = MagicMock(spec=ImapConnection)
        self.mock_repo = MagicMock(spec=MessageRepo)
        self.mock_labels = MagicMock(spec=LabelService)
        self.mock_flags = MagicMock(spec=FlagService)
        self.mock_drafts = MagicMock()
        self.mock_memory = MagicMock(spec=InboxMemory)

        self.context = ToolContext(
            connection=self.mock_conn,
            repo=self.mock_repo,
            label_service=self.mock_labels,
            flag_service=self.mock_flags,
            draft_service=self.mock_drafts,
            memory=self.mock_memory,
            current_code="inbox",
            current_emails=[],
        )

    def test_route_emails_default_code_inheritance(self):
        """测试 code 为 None 时自动继承 current_code"""
        self.context.current_code = "spam"
        self.context.current_emails = [
            Email(
                uid=10,
                message_id="<spam-10@domain.com>",
                subject="误判邮件",
                from_addr="hr@domain.com",
                to_addr="me@domain.com",
                date="2026-12-20",
                snippet="正文",
                body="正文",
            )
        ]
        self.context.fully_read_emails[(LABEL_SPECS["spam"].folder_name, 10)] = "<spam-10@domain.com>"
        result = execute_tool(
            "route_emails",
            {"emails": [{"email_uid": 10, "tldr": "重要招聘邮件误杀解救"}], "destination": "inbox"},
            self.context,
        )
        self.assertEqual(result["status"], "success")
        self.mock_conn.select_folder.assert_called_with(LABEL_SPECS["spam"].folder_name)
        self.mock_labels.route_emails.assert_called_with(uids=[10], destination="inbox")

    def test_route_emails_invalid_code(self):
        """测试非法标签被拦截"""
        result = execute_tool(
            "route_emails",
            {"emails": [{"email_uid": 10, "tldr": "测试"}], "destination": "non_existent_label"},
            self.context,
        )
        self.assertEqual(result["status"], "error")
        self.assertIn("参数校验失败", result["message"])

    def test_create_calendar_event_invalid_date_format(self):
        """测试非法日期格式被拦截"""
        result = execute_tool(
            "create_calendar_event",
            {
                "title": "会议",
                "start_date": "2026/10/25",
                "message_id": "<test-msg-id@domain.com>",
            },
            self.context,
        )
        self.assertEqual(result["status"], "error")
        self.assertIn("参数校验失败", result["message"])

    def test_create_calendar_event_invalid_calendar_date(self):
        """测试日历真实合法性校验 (拦截如 2026-02-30)"""
        execute_tool("list_calendar_events", {}, self.context)
        self.context.fully_read_emails[("INBOX", 1)] = "<test-msg-id@domain.com>"
        result = execute_tool(
            "create_calendar_event",
            {
                "title": "非法日期会议",
                "start_date": "2026-02-30",
                "message_id": "<test-msg-id@domain.com>",
            },
            self.context,
        )
        self.assertEqual(result["status"], "error")
        self.assertIn("不是合法的日历日期", result["message"])
        self.mock_memory.add_schedule.assert_not_called()

    def test_create_calendar_event_from_current_emails(self):
        """测试从当前批次传入邮件中快速匹配 message_id 并持久化落盘"""
        execute_tool("list_calendar_events", {}, self.context)
        msg_id = "<test-msg-id@domain.com>"
        self.context.current_emails = [
            Email(
                uid=12,
                message_id=msg_id,
                subject="周会通知",
                from_addr="leader@domain.com",
                to_addr="me@domain.com",
                date="2027-11-20",
                snippet="本周五下午开会",
                body="本周五下午开会",
            )
        ]
        self.context.fully_read_emails[("INBOX", 12)] = msg_id

        mock_schedule_item = MagicMock()
        mock_schedule_item.to_view_dict.return_value = {
            "schedule_id": "abc123456789",
            "message_id": msg_id,
            "title": "项目周会",
            "start_date": "2027-11-25",
            "end_date": "",
            "from": "leader@domain.com",
            "subject": "周会通知",
        }
        self.mock_memory.add_schedule.return_value = mock_schedule_item

        with patch("inbox_agent.tools.get_now_bjt", return_value=parse_bjt_datetime("2027-11-20 10:00:00")):
            result = execute_tool(
                "create_calendar_event",
                {
                    "title": "项目周会",
                    "start_date": "2027-11-25",
                    "message_id": msg_id,
                    "advance_days": 2,
                },
                self.context,
            )

        self.assertEqual(result["status"], "success")
        self.mock_memory.add_schedule.assert_called_once()
        self.mock_memory.save.assert_called_once()
        saved_payload = self.mock_memory.add_schedule.call_args[0][0]

        self.assertEqual(saved_payload["message_id"], msg_id)
        self.assertEqual(saved_payload["from_addr"], "leader@domain.com")
        self.assertEqual(parse_bjt_datetime(saved_payload["start_date"]).format("YYYY-MM-DD"), "2027-11-25")
        # 同批次创建成功后，可结合工具返回继续删除已确认的旧日程。
        self.mock_memory.remove_schedule.return_value = True
        removed = execute_tool(
            "remove_calendar_event",
            {"schedule_id": "old-event", "message_id": msg_id},
            self.context,
        )
        self.assertEqual(removed["status"], "success")
        self.mock_memory.remove_schedule.assert_called_once_with("old-event")
        self.mock_memory.get_active_schedules.assert_called_once()

    def test_create_calendar_event_expired_date_rejected(self):
        """测试早于今日基准日的过期日程被防御性拦截"""
        execute_tool("list_calendar_events", {}, self.context)
        msg_id = "<expired-msg-id@domain.com>"
        self.context.current_emails = [
            Email(
                uid=13,
                message_id=msg_id,
                subject="已结束活动",
                from_addr="event@domain.com",
                to_addr="me@domain.com",
                date="2026-10-01",
                snippet="活动已结束",
                body="活动正文",
            )
        ]
        self.context.fully_read_emails[("INBOX", 13)] = msg_id
        with patch("inbox_agent.tools.get_now_bjt", return_value=parse_bjt_datetime("2027-11-20 10:00:00")):
            result = execute_tool(
                "create_calendar_event",
                {
                    "title": "已结束的讲座",
                    "start_date": "2026-10-01",
                    "message_id": msg_id,
                },
                self.context,
            )
        self.assertEqual(result["status"], "ignored")
        self.assertIn("已过期失效", result["message"])
        self.mock_memory.add_schedule.assert_not_called()

    def test_create_calendar_event_fallback_to_repo_search(self):
        """测试批次缓存未命中时调用 repo.get_email_by_message_id 双引擎检索"""
        execute_tool("list_calendar_events", {}, self.context)
        msg_id = "<remote-msg-id@domain.com>"
        self.context.fully_read_emails[("INBOX", 99)] = msg_id
        self.mock_conn.is_connected.return_value = True
        self.mock_memory.is_processed.return_value = False
        self.mock_repo.get_email_by_message_id.return_value = {
            "message_id": msg_id,
            "subject": "远端邮件通知",
            "from_addr": "remote@domain.com",
            "body": "邮件正文",
        }

        mock_schedule_item = MagicMock()
        mock_schedule_item.to_view_dict.return_value = {
            "schedule_id": "fedcba987654",
            "message_id": msg_id,
            "title": "远端同步会",
            "start_date": "2027-11-26",
            "end_date": "",
        }
        self.mock_memory.add_schedule.return_value = mock_schedule_item

        with patch("inbox_agent.tools.get_now_bjt", return_value=parse_bjt_datetime("2027-11-20 10:00:00")):
            result = execute_tool(
                "create_calendar_event",
                {
                    "title": "远端同步会",
                    "start_date": "2027-11-26",
                    "message_id": msg_id,
                },
                self.context,
            )

        self.assertEqual(result["status"], "success")
        self.mock_repo.get_email_by_message_id.assert_called_with(msg_id, code="inbox")
        self.mock_memory.save.assert_called_once()

    def test_create_calendar_event_hallucination_prevention(self):
        """测试无法检索到真实邮件时防幻觉拒绝"""
        execute_tool("list_calendar_events", {}, self.context)
        msg_id = "<fake-id@domain.com>"
        self.context.fully_read_emails[("INBOX", 98)] = msg_id
        self.mock_conn.is_connected.return_value = True
        self.mock_memory.is_processed.return_value = False
        self.mock_repo.get_email_by_message_id.return_value = None

        with patch("inbox_agent.tools.get_now_bjt", return_value=parse_bjt_datetime("2027-11-20 10:00:00")):
            result = execute_tool(
                "create_calendar_event",
                {
                    "title": "虚构会议",
                    "start_date": "2027-11-27",
                    "message_id": msg_id,
                },
                self.context,
            )

        self.assertEqual(result["status"], "error")
        self.assertIn("未检索到真实邮件", result["message"])
        self.mock_memory.add_schedule.assert_not_called()

    def test_remove_calendar_event(self):
        """测试日程删除工具及即时落盘"""
        execute_tool("list_calendar_events", {}, self.context)
        self.context.fully_read_emails[("INBOX", 1)] = "<cancel@domain.com>"
        self.mock_memory.remove_schedule.return_value = True
        res1 = execute_tool(
            "remove_calendar_event",
            {"schedule_id": "s-1", "message_id": "<cancel@domain.com>"},
            self.context,
        )
        self.assertEqual(res1["status"], "success")
        self.mock_memory.save.assert_called_once()

        self.mock_memory.remove_schedule.return_value = False
        res2 = execute_tool(
            "remove_calendar_event",
            {"schedule_id": "s-none", "message_id": "<cancel@domain.com>"},
            self.context,
        )
        self.assertEqual(res2["status"], "not_found")
        self.mock_memory.get_active_schedules.assert_called_once()

    def test_calendar_writes_require_successful_list(self):
        """未查询时创建和删除均须被拦截，不能写入日程池。"""
        self.context.fully_read_emails[("INBOX", 1)] = "<meeting>"
        calls = [
            ("create_calendar_event", {"title": "会议", "start_date": "2099-01-01", "message_id": "<meeting>"}),
            ("remove_calendar_event", {"schedule_id": "s-1", "message_id": "<meeting>"}),
        ]
        for name, args in calls:
            with self.subTest(tool=name):
                result = execute_tool(name, args, self.context)
                self.assertEqual(result["code"], "calendar_check_required")
        self.mock_memory.add_schedule.assert_not_called()
        self.mock_memory.remove_schedule.assert_not_called()
        self.mock_memory.save.assert_not_called()

    def test_empty_calendar_list_allows_create(self):
        """空日程池也是有效查询，允许随后创建日程。"""
        self.context.fully_read_emails[("INBOX", 1)] = "<meeting>"
        self.mock_memory.get_active_schedules.return_value = []
        listed = execute_tool("list_calendar_events", {}, self.context)
        self.assertEqual(listed, {"status": "success", "count": 0, "events": []})
        result = execute_tool(
            "create_calendar_event",
            {"title": "会议", "start_date": "2099-01-01", "message_id": "<meeting>"},
            self.context,
        )
        self.assertEqual(result["status"], "success")
        self.mock_memory.add_schedule.assert_called_once()

    def test_failed_calendar_list_does_not_allow_writes(self):
        """首次查询失败时不能获得日程操作资格。"""
        self.context.fully_read_emails[("INBOX", 1)] = "<cancel>"
        self.mock_memory.get_active_schedules.side_effect = RuntimeError("读取失败")
        listed = execute_tool("list_calendar_events", {}, self.context)
        self.assertEqual(listed["status"], "error")
        result = execute_tool(
            "remove_calendar_event",
            {"schedule_id": "s-1", "message_id": "<cancel>"},
            self.context,
        )
        self.assertEqual(result["code"], "calendar_check_required")
        self.mock_memory.remove_schedule.assert_not_called()

    def test_failed_calendar_write_preserves_batch_check(self):
        """变更失败不清空本批次成功查询记录。"""
        self.context.fully_read_emails[("INBOX", 1)] = "<cancel>"
        execute_tool("list_calendar_events", {}, self.context)
        self.mock_memory.remove_schedule.side_effect = RuntimeError("删除失败")
        failed = execute_tool(
            "remove_calendar_event",
            {"schedule_id": "s-1", "message_id": "<cancel>"},
            self.context,
        )
        self.assertEqual(failed["status"], "error")
        self.mock_memory.remove_schedule.side_effect = None
        self.mock_memory.remove_schedule.return_value = True
        retried = execute_tool(
            "remove_calendar_event",
            {"schedule_id": "s-1", "message_id": "<cancel>"},
            self.context,
        )
        self.assertEqual(retried["status"], "success")
        self.mock_memory.get_active_schedules.assert_called_once()

    def test_later_query_failure_preserves_successful_batch_check(self):
        """追加查询失败不抹去上下文中已有的成功查询。"""
        self.context.fully_read_emails[("INBOX", 1)] = "<cancel>"
        execute_tool("list_calendar_events", {}, self.context)
        self.mock_memory.get_active_schedules.side_effect = RuntimeError("读取失败")
        listed = execute_tool("list_calendar_events", {}, self.context)
        self.assertEqual(listed["status"], "error")
        self.mock_memory.remove_schedule.return_value = True
        removed = execute_tool(
            "remove_calendar_event",
            {"schedule_id": "s-1", "message_id": "<cancel>"},
            self.context,
        )
        self.assertEqual(removed["status"], "success")

    def test_search_emails_returns_full_emails(self):
        """测试 search_emails 统一返回完整 13 字段的 Email 字典"""
        mock_email = Email(
            uid=88,
            message_id="<search-msg@domain.com>",
            subject="搜索结果邮件",
            from_addr="sender@domain.com",
            to_addr="me@domain.com",
            date="2026-10-20",
            snippet="摘要内容",
            body="完整正文内容很丰富",
            raw_html="<p>完整HTML</p>",
            attachments=[{"filename": "doc.pdf", "size": 1024}],
            unsubscribe_link="https://unsub.example.com",
            labels=["\\Inbox", "商业推广"],
            codes=["inbox", "promotions"],
        )
        self.mock_repo.search_emails.return_value = [mock_email]

        result = execute_tool("search_emails", {"query": "搜索"}, self.context)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["count"], 1)
        email_data = result["results"][0]

        # 验证 13 个完整字段均完整保留，且包含 labels 与 codes
        self.assertEqual(email_data["uid"], 88)
        self.assertEqual(email_data["body"], "完整正文内容很丰富")
        self.assertEqual(email_data["to_addr"], "me@domain.com")
        self.assertEqual(len(email_data["attachments"]), 1)
        self.assertEqual(email_data["labels"], ["\\Inbox", "商业推广"])
        self.assertEqual(email_data["codes"], ["inbox", "promotions"])


class TestEmailRepoMessageIdLookup(unittest.TestCase):
    """测试 EmailRepo.get_email_by_message_id 双引擎检索 (Gmail 原生语法 + RFC 3501 fallback)"""

    def setUp(self):
        self.mock_conn = MagicMock(spec=ImapConnection)
        self.mock_client = MagicMock()
        self.mock_conn.client = self.mock_client
        self.repo = MessageRepo(connection=self.mock_conn)

    def test_gmail_search_success(self):
        """测试 Gmail 原生语法检索成功"""
        self.mock_client.gmail_search.return_value = [101]

        with patch.object(self.repo, "read_email_content") as mock_read:
            mock_read.return_value = {"uid": 101, "subject": "Gmail 搜索成功"}
            result = self.repo.get_email_by_message_id("<test@gmail.com>", code="inbox")

            self.assertEqual(result["uid"], 101)
            self.mock_client.gmail_search.assert_called_once_with("rfc822msgid:test@gmail.com")
            self.mock_client.search.assert_not_called()

    def test_rfc3501_search_fallback_on_gmail_failure(self):
        """测试 Gmail 语法失败/不支持时，无缝回退至 RFC 3501 HEADER Message-ID 搜索"""
        self.mock_client.gmail_search.side_effect = Exception("Not supported")
        self.mock_client.search.return_value = [202]

        with patch.object(self.repo, "read_email_content") as mock_read:
            mock_read.return_value = {"uid": 202, "subject": "RFC 3501 搜索成功"}
            result = self.repo.get_email_by_message_id("<fallback@domain.com>", code="inbox")

            self.assertEqual(result["uid"], 202)
            self.mock_client.search.assert_called_with([b"HEADER", b"Message-ID", b"<fallback@domain.com>"])

    def test_message_not_found(self):
        """测试双引擎均未检索到邮件时返回 None"""
        self.mock_client.gmail_search.return_value = []
        self.mock_client.search.return_value = []

        result = self.repo.get_email_by_message_id("<notfound@domain.com>", code="inbox")
        self.assertIsNone(result)


class TestLabelsMapping(unittest.TestCase):
    """测试从 Gmail 原生 labels 映射到业务规范 codes"""

    def test_labels_to_codes_mapping(self):
        # 1. 混合系统标签与自定义中文标签
        raw_labels = [r"\Inbox", "商业推广", r"\Important"]
        codes = labels_to_codes(raw_labels)
        self.assertEqual(codes, ["inbox", "promotions"])

        # 2. 垃圾箱与对账单标签
        raw_labels_spam = [r"\Spam", "对账单"]
        codes_spam = labels_to_codes(raw_labels_spam)
        self.assertEqual(codes_spam, ["spam", "finance_banking"])

        # 3. 未知标签安全忽略
        self.assertEqual(labels_to_codes(["未知自定义分类"]), [])


if __name__ == "__main__":
    unittest.main()
