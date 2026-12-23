"""
测试时区统一（Timezone-Aware Datetime）与强类型日期运算/比较体系
"""

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

import pendulum
from cryptography.fernet import Fernet

from inbox_agent.imap.models import Email
from inbox_agent.memory import InboxMemory
from utils.timezone import (
    BJT_TIMEZONE_NAME,
    parse_bjt_datetime,
)


class TestTimezoneAwareSuite(unittest.TestCase):
    """验证 pendulum 与时区统一工具集在各层的健壮性"""

    def test_parse_bjt_datetime_various_formats(self):
        # 1. 仅有日期字符串，默认对齐为北京时间 00:00:00
        dt1 = parse_bjt_datetime("2026-11-25")
        self.assertEqual(dt1.year, 2026)
        self.assertEqual(dt1.month, 11)
        self.assertEqual(dt1.day, 25)
        self.assertEqual(dt1.hour, 0)
        self.assertEqual(dt1.timezone_name, BJT_TIMEZONE_NAME)

        # 2. ISO-8601 带时区
        dt2 = parse_bjt_datetime("2026-11-25T14:30:00+08:00")
        self.assertEqual(dt2.hour, 14)
        self.assertEqual(dt2.minute, 30)
        self.assertEqual(dt2.timezone_name, BJT_TIMEZONE_NAME)

        # 3. UTC 时间转换为北京时间 (UTC 06:00 -> BJT 14:00)
        dt_utc = parse_bjt_datetime("2026-11-25T06:00:00Z")
        self.assertEqual(dt_utc.hour, 14)
        self.assertEqual(dt_utc.timezone_name, BJT_TIMEZONE_NAME)

        # 4. RFC 2822 邮件标头时间
        dt_rfc = parse_bjt_datetime("Mon, 20 Oct 2026 10:00:00 +0000")
        self.assertEqual(dt_rfc.year, 2026)
        self.assertEqual(dt_rfc.month, 10)
        self.assertEqual(dt_rfc.day, 20)
        self.assertEqual(dt_rfc.hour, 18)  # +8 hours
        self.assertEqual(dt_rfc.timezone_name, BJT_TIMEZONE_NAME)

        # 5. 标准 datetime (naive -> 自动绑定 BJT)
        naive_dt = datetime(2026, 5, 1, 9, 0)
        dt_naive = parse_bjt_datetime(naive_dt)
        self.assertEqual(dt_naive.timezone_name, BJT_TIMEZONE_NAME)

        # 6. 标准 date 对象
        d = date(2026, 12, 31)
        dt_d = parse_bjt_datetime(d)
        self.assertEqual(dt_d.format("YYYY-MM-DD"), "2026-12-31")
        self.assertEqual(dt_d.timezone_name, BJT_TIMEZONE_NAME)

    def test_email_model_datetime_field(self):
        """测试 Email 实体强类型 datetime 属性及模板格式化输出"""
        # 默认构造注入 aware datetime
        e1 = Email(
            uid=1,
            message_id="msg-1",
            subject="测试",
            from_addr="a@b.com",
            to_addr="c@d.com",
            date="2026-10-27 10:00:00",
            snippet="s",
            body="b",
        )
        self.assertIsInstance(e1.date, datetime)
        self.assertIsNotNone(e1.date.tzinfo)

        # 传入字符串自动转换为 aware datetime
        e2 = Email(
            uid=2,
            message_id="msg-2",
            subject="旧格式邮件",
            from_addr="a@b.com",
            to_addr="c@d.com",
            date="2026-10-20 15:30:00",
            snippet="s",
            body="b",
        )
        self.assertIsInstance(e2.date, datetime)
        self.assertEqual(e2.date.year, 2026)
        self.assertEqual(e2.date.month, 10)
        self.assertEqual(e2.date.day, 20)
        self.assertEqual(e2.date_str, "2026-10-20T15:30:00+08:00")

        # to_dict 序列化中包含格式化字符串与 id 兼容字段
        d = e2.to_dict()
        self.assertEqual(d["date"], "2026-10-20T15:30:00+08:00")
        self.assertEqual(d["id"], 2)

    def test_schedule_due_days_and_pruning_with_datetime(self):
        """测试内存中日程的到期计算与过期淘汰完全基于强类型比对"""
        with tempfile.TemporaryDirectory() as tmpdir:
            key = Fernet.generate_key().decode()
            state_file = Path(tmpdir) / "test_state.enc"
            mem = InboxMemory(filepath=state_file, key=key)

            base_now = parse_bjt_datetime("2026-10-27 10:00:00")

            # 1. 添加今日到期日程
            item_today = mem.add_schedule({
                "message_id": "msg-1",
                "title": "今日评审会",
                "start_date": "2026-10-27",
                "advance_days": 3,
            })
            self.assertIsNotNone(item_today)
            self.assertIsInstance(item_today.start_date, datetime)

            # 2. 添加 2 天后到期日程 (预警期内)
            mem.add_schedule({
                "message_id": "msg-2",
                "title": "后天考试",
                "start_date": "2026-10-29",
                "advance_days": 3,
            })

            # 3. 添加 10 天后到期日程 (超出 advance_days 预警期)
            mem.add_schedule({
                "message_id": "msg-3",
                "title": "月底结算",
                "start_date": "2026-11-06",
                "advance_days": 3,
            })

            # 4. 添加已逾期 1 天日程
            mem.add_schedule({
                "message_id": "msg-4",
                "title": "昨日截期",
                "start_date": "2026-10-26",
                "advance_days": 3,
            })

            # 5. 添加已逾期 5 天的历史日程
            mem.add_schedule({
                "message_id": "msg-5",
                "title": "上周活动",
                "start_date": "2026-10-22",
                "advance_days": 3,
            })

            # 验证 get_due_schedules 强类型天数差计算
            due_list = mem.get_due_schedules(now=base_now)
            titles = [d["title"] for d in due_list]
            self.assertIn("今日评审会", titles)
            self.assertIn("后天考试", titles)
            self.assertIn("昨日截期", titles)
            self.assertNotIn("月底结算", titles)
            self.assertNotIn("上周活动", titles)

            # 验证 prune_expired_schedules 清理逾期超过 3 天的日程
            mem.prune_expired_schedules(now=base_now)
            active_titles = [s.title for s in mem.data.active_schedules]
            self.assertNotIn("上周活动", active_titles)  # 逾期 5 天被淘汰
            self.assertIn("昨日截期", active_titles)  # 逾期 1 天被保留
            self.assertIn("今日评审会", active_titles)
            self.assertIn("月底结算", active_titles)

            # 保存并重新加载，验证加密持久化与反序列化完整保留 aware datetime
            mem.save()
            reloaded_mem = InboxMemory(filepath=state_file, key=key)
            self.assertIsInstance(reloaded_mem.data.last_run, datetime)
            for item in reloaded_mem.data.active_schedules:
                self.assertIsInstance(item.start_date, datetime)
                self.assertIsNotNone(item.start_date.tzinfo)

    def test_json_dumps_safety_for_schedules(self):
        """验证所有导出给 tool_result 的日程数据均满足 JSON-safe 序列化要求 (防止 DateTime 导致 json.dumps 崩溃)"""
        import json
        with tempfile.TemporaryDirectory() as tmpdir:
            key = Fernet.generate_key().decode()
            state_file = Path(tmpdir) / "test_state.enc"
            mem = InboxMemory(filepath=state_file, key=key)

            item = mem.add_schedule({
                "message_id": "msg-json-1",
                "title": "测试日程序列化",
                "start_date": "2026-11-10",
                "start_time": "14:00",
                "end_time": "15:30",
            })
            self.assertIsNotNone(item)

            # 1. 验证 get_active_schedules 可以直接送入 json.dumps
            active = mem.get_active_schedules()
            dumped_active = json.dumps({"events": active}, ensure_ascii=False)
            self.assertIn("测试日程序列化", dumped_active)
            self.assertIn("2026-11-10", dumped_active)

            # 2. 验证 get_due_schedules 可以直接送入 json.dumps
            due = mem.get_due_schedules(now=parse_bjt_datetime("2026-11-10 10:00:00"))
            dumped_due = json.dumps({"due": due}, ensure_ascii=False)
            self.assertIn("今天到期", dumped_due)

    def test_empty_start_date_rejection(self):
        """验证空 start_date 会被显式拦截拒绝，绝不会被静默落成当天"""
        with tempfile.TemporaryDirectory() as tmpdir:
            key = Fernet.generate_key().decode()
            state_file = Path(tmpdir) / "test_state.enc"
            mem = InboxMemory(filepath=state_file, key=key)

            res1 = mem.add_schedule({"title": "空日期", "start_date": ""})
            self.assertIsNone(res1)

            res2 = mem.add_schedule({"title": "空白字符", "start_date": "   "})
            self.assertIsNone(res2)

            self.assertEqual(len(mem.data.active_schedules), 0)

    def test_memory_schema_migration_v1_to_v2(self):
        """测试 Schema v1 到 v2 的平滑升级迁移机制 (保留已处理 message_id 且单条坏数据不影响全局)"""
        import json
        with tempfile.TemporaryDirectory() as tmpdir:
            key = Fernet.generate_key().decode()
            state_file = Path(tmpdir) / "test_state.enc"
            fernet = Fernet(key.encode())

            # 构造 Schema v1 的旧状态数据
            v1_dict = {
                "version": 1,
                "processed_message_ids": ["msg-legacy-1", "msg-legacy-2"],
                "spam_message_ids": ["msg-spam-1"],
                "active_schedules": [
                    {
                        "schedule_id": "sch-001",
                        "title": "旧版合法会议",
                        "start_date": "2026-11-05",
                        "start_time": "10:00",
                        "added_at": "2026-10-25 09:00:00",
                    },
                    {
                        "schedule_id": "sch-002",
                        "title": "旧版坏数据无日期",
                        "start_date": "",
                        "added_at": "2026-10-25 09:00:00",
                    },
                ],
                "total_processed": 2,
                "total_spam_filtered": 1,
                "last_run": "2026-10-26 12:00:00",
            }
            state_file.write_bytes(fernet.encrypt(json.dumps(v1_dict).encode("utf-8")))

            # 加载并触发平滑升级迁移
            mem = InboxMemory(filepath=state_file, key=key)
            self.assertEqual(mem.data.version, 2)
            self.assertIn("msg-legacy-1", mem.data.processed_message_ids)
            self.assertIn("msg-legacy-2", mem.data.processed_message_ids)
            # 坏条目被剔除，有效日程被正确升级且转为 aware datetime
            self.assertEqual(len(mem.data.active_schedules), 1)
            valid_item = mem.data.active_schedules[0]
            self.assertEqual(valid_item.title, "旧版合法会议")
            self.assertIsInstance(valid_item.start_date, datetime)
            self.assertEqual(valid_item.start_date_str, "2026-11-05")
            self.assertEqual(valid_item.start_time, "10:00")

    def test_parser_dirty_date_fallback(self):
        """验证 parse_email_message 对异常畸形 Date 头的容错兜底"""
        from inbox_agent.imap.parser import parse_email_message

        # 构造带有严重损坏 Date 标头的邮件报文
        corrupted_raw = (
            b"From: spammer@example.com\r\n"
            b"To: user@example.com\r\n"
            b"Subject: Test Dirty Date\r\n"
            b"Date: Thu, 32 Oct 2026 25:99:99 +0800\r\n"
            b"Message-ID: <dirty-1@example.com>\r\n"
            b"\r\n"
            b"Hello world"
        )
        parsed = parse_email_message(corrupted_raw)
        self.assertEqual(parsed["subject"], "Test Dirty Date")
        self.assertIsInstance(parsed["date"], datetime)
        self.assertIsNotNone(parsed["date"].tzinfo)

    def test_create_calendar_event_tool_start_end_time_and_json_safety(self):
        """验证 create_calendar_event 工具对 start_time/end_time 的解析、防日期漂移以及 json.dumps 安全性"""
        import json
        from unittest.mock import MagicMock, patch

        from inbox_agent.tools import CreateCalendarEventArgs, ToolContext, _handle_create_calendar_event

        fixed_now = parse_bjt_datetime("2027-10-20 10:00:00")
        with tempfile.TemporaryDirectory() as tmpdir, patch("inbox_agent.tools.get_now_bjt", return_value=fixed_now):
            key = Fernet.generate_key().decode()
            state_file = Path(tmpdir) / "test_state.enc"
            mem = InboxMemory(filepath=state_file, key=key)

            ctx = ToolContext(
                connection=MagicMock(),
                repo=MagicMock(),
                label_service=MagicMock(),
                flag_service=MagicMock(),
                draft_service=MagicMock(),
                memory=mem,
                current_emails=[
                    Email(
                        uid=101,
                        message_id="<conf-2026@test.com>",
                        subject="战略规划研讨会",
                        from_addr="pm@test.com",
                        to_addr="me@test.com",
                        date="2026-11-01 10:00:00",
                        snippet="会议通知",
                        body="会议将于 11月1日 09:30 至 11:30 举行",
                    )
                ],
                current_code="inbox",
            )

            ctx.calendar_checked = True

            # 1. 采用结构化 start_date / end_date / start_time / end_time
            args1 = CreateCalendarEventArgs(
                title="战略规划研讨会",
                start_date="2027-11-01",
                end_date="2027-11-02",
                start_time="09:30",
                end_time="11:30",
                message_id="<conf-2026@test.com>",
            )
            res1 = _handle_create_calendar_event(args1, ctx)
            self.assertEqual(res1["status"], "success")
            self.assertEqual(res1["schedule"]["start_date"], "2027-11-01")
            self.assertEqual(res1["schedule"]["end_date"], "2027-11-02")
            self.assertEqual(res1["schedule"]["start_time"], "09:30")
            self.assertEqual(res1["schedule"]["end_time"], "11:30")
            self.assertNotIn("event_date", res1["schedule"])
            self.assertNotIn("event_time", res1["schedule"])

            # 关键验证：直接执行 json.dumps，绝不能报 TypeError
            dumped = json.dumps(res1, ensure_ascii=False)
            self.assertIn("战略规划研讨会", dumped)

            # 2. 单日仅开始时间日程
            args2 = CreateCalendarEventArgs(
                title="战略规划研讨会-单日测试",
                start_date="2027-11-01",
                start_time="09:30",
                end_time="11:30",
                message_id="<conf-2026@test.com>",
            )
            res2 = _handle_create_calendar_event(args2, ctx)
            self.assertEqual(res2["status"], "success")
            self.assertEqual(res2["schedule"]["start_date"], "2027-11-01")
            self.assertEqual(res2["schedule"]["start_time"], "09:30")
            self.assertEqual(res2["schedule"]["end_time"], "11:30")
            json.dumps(res2, ensure_ascii=False)  # 同样可序列化

    def test_parse_email_message_with_internaldate_and_received_header(self):
        """测试 parse_email_message 优先采用 internal_date 与 Received 标头，不依赖 Date 标头"""
        from inbox_agent.imap.parser import parse_email_message

        # 1. 优先使用传入的 IMAP internal_date (即使邮件 Date 标头缺失或篡改)
        raw_msg = (
            b"From: test@example.com\r\n"
            b"To: me@example.com\r\n"
            b"Subject: Test Subject\r\n"
            b"Date: Wed, 01 Jan 2000 00:00:00 +0000\r\n\r\n"
            b"Hello World"
        )
        fake_internal = pendulum.datetime(2026, 10, 28, 15, 30, tz="Asia/Shanghai")
        parsed1 = parse_email_message(raw_msg, internal_date=fake_internal)
        self.assertTrue(parsed1["date_parsed"])
        self.assertEqual(parsed1["date"].year, 2026)
        self.assertEqual(parsed1["date"].month, 10)
        self.assertEqual(parsed1["date"].day, 28)

        # 2. 无 internal_date 时，使用最顶层的 Received 标头
        raw_msg_with_received = (
            b"Received: from mail.example.com by mx.google.com with ESMTPS id xyz;\r\n"
            b"        Wed, 28 Oct 2026 08:00:00 +0000\r\n"
            b"From: test@example.com\r\n"
            b"To: me@example.com\r\n"
            b"Subject: Test Subject\r\n\r\n"
            b"Hello World"
        )
        parsed2 = parse_email_message(raw_msg_with_received)
        self.assertTrue(parsed2["date_parsed"])
        # UTC 08:00 -> BJT 16:00
        self.assertEqual(parsed2["date"].year, 2026)
        self.assertEqual(parsed2["date"].month, 10)
        self.assertEqual(parsed2["date"].day, 28)
        self.assertEqual(parsed2["date"].hour, 16)

    def test_memory_migration_and_item_level_fault_tolerance(self):
        """测试状态数据条目级容错加载：坏日程被隔离跳过，其余正常日程与数据 100% 保全"""
        import json
        with tempfile.TemporaryDirectory() as td:
            key = Fernet.generate_key()
            state_file = Path(td) / "state.enc"

            # 模拟 Schema v1 旧状态字典，包含 1 条正常日程、1 条格式损坏日程（缺少 event_date）
            raw_v1 = {
                "version": 1,
                "total_processed": 42,
                "processed_message_ids": ["<msg-1@test.com>"],
                "active_schedules": [
                    {
                        "start_date": "2026-11-15",
                        "added_at": "2026-10-25 10:00:00",
                        "title": "合法日程",
                        "action_summary": "参加会议",
                        "message_id": "<msg-valid@test.com>",
                    },
                    {
                        "start_date": "   ",  # 坏数据
                        "title": "损坏日程",
                        "action_summary": "测试",
                        "message_id": "<msg-bad@test.com>",
                    },
                ],
            }
            # 先写入加密数据
            encrypted = Fernet(key).encrypt(json.dumps(raw_v1).encode("utf-8"))
            state_file.write_bytes(encrypted)

            mem = InboxMemory(filepath=state_file, key=key.decode())
            state = mem.data
            # 验证：版本已平滑升级为 2
            self.assertEqual(state.version, 2)
            self.assertEqual(state.total_processed, 42)
            self.assertIn("<msg-1@test.com>", state.processed_message_ids)
            # 关键验证：损坏日程被跳过，合法日程绝对没有被清空！
            self.assertEqual(len(state.active_schedules), 1)
            self.assertEqual(state.active_schedules[0].title, "合法日程")
            self.assertEqual(state.active_schedules[0].start_date.year, 2026)

    def test_schedule_overwrite_clears_stale_end_date_and_supports_multiday(self):
        """验证覆盖更新日程时不会残留旧 end_date，且跨天日程的预警与清理正常"""
        with tempfile.TemporaryDirectory() as tmpdir:
            key = Fernet.generate_key().decode()
            state_file = Path(tmpdir) / "test_state.enc"
            mem = InboxMemory(filepath=state_file, key=key)

            # 先创建跨天日程
            first = mem.add_schedule({
                "schedule_id": "sch-multi-1",
                "message_id": "<m-multi@test>",
                "title": "现场面试期",
                "start_date": "2026-12-19",
                "end_date": "2026-12-24",
                "start_time": "09:00",
                "end_time": "18:00",
            })
            self.assertIsNotNone(first)
            self.assertEqual(first.end_date_str, "2026-12-24")

            # 跨天进行中应被提醒且不被提前清理
            due_mid = mem.get_due_schedules(now=parse_bjt_datetime("2026-12-21 12:00:00"))
            self.assertEqual(len(due_mid), 1)
            self.assertEqual(due_mid[0]["due_status"], "进行中（剩 3 天）")
            mem.prune_expired_schedules(now=parse_bjt_datetime("2026-12-24 12:00:00"))
            self.assertEqual(len(mem.data.active_schedules), 1)

            # 覆盖更新为单日日程（省略 end_date，且 start_date 晚于旧 end_date）
            updated = mem.add_schedule({
                "schedule_id": "sch-multi-1",
                "message_id": "<m-multi@test>",
                "title": "现场面试期",
                "start_date": "2026-12-28",
                "start_time": "14:00",
            })
            self.assertIsNotNone(updated)
            self.assertIsNone(updated.end_date)
            self.assertEqual(updated.start_date_str, "2026-12-28")
            self.assertEqual(updated.start_time, "14:00")
            self.assertEqual(updated.end_time, "")

            # 保存并重新加载，确认不触发 end_date < start_date 校验失败
            mem.save()
            reloaded = InboxMemory(filepath=state_file, key=key)
            self.assertEqual(len(reloaded.data.active_schedules), 1)
            self.assertIsNone(reloaded.data.active_schedules[0].end_date)

    def test_html_template_schedule_rendering(self):
        """测试 HTML 邮件模板对 start_date / end_date 及起止时间 (start_time, end_time) 的结构化支持"""
        from inbox_agent.renderer import render_email_report

        today_due_schedules = [
            {
                "title": "季度预算复核会",
                "subject": "季度预算复核会",
                "due_status": "今天到期",
                "start_date": "2026-10-29",
                "end_date": "",
                "start_time": "14:00",
                "end_time": "15:30",
                "tldr": "准备好 Q3 财报初稿",
                "action_items": ["打印预算表格", "带笔记本"],
            }
        ]
        schedules = [
            {
                "title": "下周产品上线发布会",
                "subject": "下周产品上线发布会",
                "start_date": "2026-11-05",
                "end_date": "2026-11-06",
                "start_time": "10:00",
                "end_time": "11:30",
                "timezone": "Asia/Tokyo",
                "from": "pm@example.com",
                "tldr": "全员准时到场发布新版本",
                "action_items": ["检查灰度进度"],
            }
        ]

        html = render_email_report(
            date_str="2026-10-29 09:00",
            run_slot="早晨",
            schedules=schedules,
            today_due_schedules=today_due_schedules,
            importants=[],
            systems=[],
            marketings=[],
            spams=[],
            marketings_moved_count=0,
        )

        # 重点预警日程同时渲染日期与起止时间区间
        self.assertIn("2026-10-29 14:00 - 15:30", html)
        self.assertIn("今天到期", html)

        # 本期新增跨天日程同时渲染起止日期时间、时区与来源邮件
        self.assertIn("2026-11-05 10:00 ~ 2026-11-06 11:30 (Asia/Tokyo)", html)
        self.assertIn("来源邮件：pm@example.com", html)


if __name__ == "__main__":
    unittest.main()
