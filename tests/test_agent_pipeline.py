"""
测试 Agent 业务流水线、BatchTracker 决策收集与端到端闭环
"""

import unittest
from unittest.mock import MagicMock, patch

from inbox_agent.agent import get_run_slot_name, main
from inbox_agent.imap.models import Email
from inbox_agent.tracker import BatchTracker


class TestBatchTracker(unittest.TestCase):
    def setUp(self):
        self.tracker = BatchTracker()
        self.emails = [
            Email(
                uid=101,
                message_id="msg-101",
                subject="会议通知：周四架构评审",
                from_addr="pm@example.com",
                to_addr="me@example.com",
                date="2026-10-20",
                snippet="请准时参加",
                body="周四下午两点会议室A架构评审",
            ),
            Email(
                uid=102,
                message_id="msg-102",
                subject="云服务扣费凭证",
                from_addr="billing@cloud.com",
                to_addr="me@example.com",
                date="2026-10-20",
                snippet="您的月度账单已出",
                body="九月份账单消费100元",
            ),
            Email(
                uid=103,
                message_id="msg-103",
                subject="双十一特惠大降价",
                from_addr="sale@shop.com",
                to_addr="me@example.com",
                date="2026-10-20",
                snippet="买一送一",
                body="全场五折特惠活动",
                unsubscribe_link="https://shop.com/unsub",
            ),
            Email(
                uid=104,
                message_id="msg-104",
                subject="中奖一亿元点击领奖",
                from_addr="scam@evil.com",
                to_addr="me@example.com",
                date="2026-10-20",
                snippet="点击恶意链接",
                body="点击链接立即领大奖",
            ),
        ]
        self.tracker.register_batch_emails(self.emails)

    def test_record_labels_and_property_projections(self):
        # 101: 留存在收件箱
        self.tracker.record_route(
            email_reasons={"msg-101": "架构评审会议待办"},
            destination="inbox",
            source_code="inbox",
        )
        # 102: 系统通知
        self.tracker.record_route(
            email_reasons={"msg-102": "云账单月度通知"},
            destination="system_notification",
            source_code="inbox",
        )
        # 103: 商业营销
        self.tracker.record_route(
            email_reasons={"msg-103": "促销推广"},
            destination="promotions",
            source_code="inbox",
        )
        # 104: 垃圾邮件
        self.tracker.record_route(
            email_reasons={"msg-104": "钓鱼诈骗"},
            destination="spam",
            source_code="inbox",
        )

        self.assertEqual(len(self.tracker.importants), 1)
        self.assertEqual(self.tracker.importants[0]["uid"], 101)
        self.assertEqual(self.tracker.importants[0]["tldr"], "架构评审会议待办")

        self.assertEqual(len(self.tracker.systems), 1)
        self.assertEqual(self.tracker.systems[0]["uid"], 102)
        self.assertEqual(self.tracker.systems_moved_count, 1)

        self.assertEqual(len(self.tracker.marketings), 1)
        self.assertEqual(self.tracker.marketings[0]["uid"], 103)
        self.assertEqual(self.tracker.marketings[0]["unsubscribe_link"], "https://shop.com/unsub")
        self.assertEqual(self.tracker.marketings_moved_count, 1)

        self.assertEqual(len(self.tracker.spams), 1)
        self.assertEqual(self.tracker.spams[0]["uid"], 104)
        self.assertEqual(self.tracker.spams_moved_count, 1)

    def test_record_rescue_from_spam(self):
        spam_email = Email(
            uid=201,
            message_id="msg-201",
            subject="重要招聘面试邀请",
            from_addr="hr@company.com",
            to_addr="me@example.com",
            date="2026-10-20",
            snippet="面试邀请函",
            body="诚挚邀请您参加面试",
        )
        self.tracker.register_batch_emails([spam_email])
        self.tracker.record_route(
            email_reasons={"msg-201": "Google 误判的面试信，已解救回收件箱"},
            destination="inbox",
            source_code="spam",
        )

        self.assertEqual(len(self.tracker.rescued_items), 1)
        self.assertEqual(self.tracker.rescued_items[0]["uid"], 201)
        self.assertIn("面试信", self.tracker.rescued_items[0]["tldr"])

    def test_record_schedule_and_draft(self):
        self.tracker.record_schedule({"title": "季度规划会", "start_date": "2026-10-25"})
        self.tracker.record_draft({"to_addr": "boss@corp.com", "subject": "Re: 汇报"})

        self.assertEqual(len(self.tracker.schedules), 1)
        self.assertEqual(self.tracker.schedules[0]["title"], "季度规划会")
        self.assertEqual(len(self.tracker.created_drafts), 1)
        self.assertEqual(self.tracker.created_drafts[0]["to_addr"], "boss@corp.com")


class TestAgentPipelineIntegration(unittest.TestCase):
    def test_run_slot_name(self):
        from datetime import datetime

        dt_morning = datetime(2026, 10, 20, 9, 0)
        dt_afternoon = datetime(2026, 10, 20, 14, 0)
        dt_evening = datetime(2026, 10, 20, 20, 0)
        dt_night = datetime(2026, 10, 20, 3, 0)

        self.assertEqual(get_run_slot_name(dt_morning), "晨间")
        self.assertEqual(get_run_slot_name(dt_afternoon), "午间")
        self.assertEqual(get_run_slot_name(dt_evening), "晚间")
        self.assertEqual(get_run_slot_name(dt_night), "夜间")

    @patch("inbox_agent.agent.validate_config")
    @patch("inbox_agent.agent.send_email_html")
    @patch("inbox_agent.agent.ImapConnection")
    @patch("inbox_agent.agent.InboxMemory")
    def test_main_pipeline_e2e_flow(self, mock_mem_cls, mock_conn_cls, mock_send_email, _mock_validate):
        # 模拟内存
        mock_mem = MagicMock()
        mock_mem.is_processed.return_value = False
        mock_mem.get_due_schedules.return_value = []
        mock_mem_cls.return_value = mock_mem

        # 模拟连接
        mock_conn = MagicMock()
        mock_conn.is_connected.return_value = True
        mock_conn_cls.return_value = mock_conn

        # 模拟 Repo 抓取到 1 封收件箱邮件和 0 封垃圾邮件
        test_email = Email(
            uid=301,
            message_id="msg-301",
            subject="年度体检通知",
            from_addr="hospital@health.com",
            to_addr="user@gmail.com",
            date="2026-10-20",
            snippet="请于本周日前来体检",
            body="请于本周日早晨空腹前往体检中心进行年度健康体检",
        )

        with patch("inbox_agent.agent.MessageRepo") as mock_repo_cls, \
             patch("inbox_agent.agent.AgentEngine") as mock_engine_cls:

            mock_repo = MagicMock()
            mock_repo.fetch_emails.side_effect = [[test_email], []]
            mock_repo_cls.return_value = mock_repo

            mock_engine = MagicMock()
            # 模拟 engine.run_batch_triage 执行并向 tracker 记录
            def mock_run_batch(batch_emails, batch_num, total_batches, context, user_email, tracker):
                tracker.register_batch_emails(batch_emails)
                tracker.record_route(
                    email_reasons={e.message_id: "体检通知已确立留存" for e in batch_emails},
                    destination="inbox",
                    source_code="inbox",
                )
                return "已完成 1 封邮件处置"

            mock_engine.run_batch_triage.side_effect = mock_run_batch
            mock_engine_cls.return_value = mock_engine

            # 执行 main()
            main()

            # 断言邮件发送被调用，且状态落地保存
            mock_send_email.assert_called_once()
            call_kwargs = mock_send_email.call_args.kwargs
            self.assertIn("收件箱简报", call_kwargs["subject"])
            self.assertIn("1封重要", call_kwargs["subject"])
            self.assertTrue(mock_mem.save.called)

    @patch("inbox_agent.agent.validate_config")
    @patch("inbox_agent.agent.send_email_html")
    @patch("inbox_agent.agent.AgentEngine")
    @patch("inbox_agent.agent.MessageRepo")
    @patch("inbox_agent.agent.ImapConnection")
    @patch("inbox_agent.agent.InboxMemory")
    def test_unresolved_spam_is_not_marked_processed(
        self, mock_mem_cls, mock_conn_cls, mock_repo_cls, mock_engine_cls, mock_send_email, _mock_validate
    ):
        """垃圾箱读取失败留存未决时，主流程不得擅自标记为已处理。"""
        memory = mock_mem_cls.return_value
        memory.is_processed.return_value = False
        memory.get_due_schedules.return_value = []
        spam = Email(
            uid=501, message_id="<unresolved-spam>", subject="可能被误判的重要邮件",
            from_addr="sender@example.com", to_addr="me@example.com", date="2026-11-03",
            snippet="摘要", body="正文",
        )
        mock_repo_cls.return_value.fetch_emails.side_effect = [[], [spam]]
        mock_engine_cls.return_value.run_batch_triage.return_value = "正文读取失败，保留未决"
        main()
        memory.mark_processed.assert_not_called()
        self.assertFalse(memory.is_processed(spam.message_id))
        mock_send_email.assert_called_once()
        mock_conn_cls.return_value.close.assert_called_once()

    def test_email_fail_fast_on_missing_required_fields(self):
        """测试 Email 模型针对核心必填字段严格执行 Fail-Fast，缺失字段时拒绝初始化"""
        from pydantic import ValidationError

        with self.assertRaises(ValidationError) as ctx:
            Email(subject="仅有主题的残缺邮件")
        errors = ctx.exception.errors()
        missing_fields = {e["loc"][0] for e in errors if e["type"] == "missing"}
        expected_missing = {"uid", "message_id", "from_addr", "to_addr", "date", "snippet", "body"}
        self.assertTrue(expected_missing.issubset(missing_fields))

    def test_prompt_rendering_rules_and_expiration_defense(self):
        """测试 System 与 User Prompt 正确渲染过期校验与时区准则"""
        from inbox_agent.engine import build_batch_user_prompt, build_system_prompt

        sys_prompt = build_system_prompt(user_email="test@user.com", current_code="inbox")
        self.assertIn("严格过期校验与防御", sys_prompt)
        self.assertIn("严禁为结束日期", sys_prompt)
        self.assertIn("起止日期、时分与时区提取", sys_prompt)

        user_prompt = build_batch_user_prompt(
            batch_emails=[
                Email(
                    uid=501,
                    message_id="msg-501",
                    subject="宣讲会",
                    from_addr="hr@test.com",
                    to_addr="test@user.com",
                    date="2026-10-27",
                    snippet="",
                    body="",
                )
            ],
            batch_num=1,
            total_batches=1,
            current_code="inbox",
            current_date="2026-10-27",
        )
        self.assertIn("严禁为结束日期早于当前基准日 2026-10-27 的已过期活动提取日程", user_prompt)
        self.assertIn("start_time / end_time（HH:mm）和 timezone", user_prompt)


if __name__ == "__main__":
    unittest.main()
