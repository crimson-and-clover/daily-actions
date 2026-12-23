import tempfile
import unittest
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet
from icalendar import Calendar
from redmail import EmailSender

from inbox_agent.ics_builder import build_schedules_ics
from inbox_agent.memory import InboxMemory
from inbox_agent.tools import ToolContext, execute_tool
from utils.mailer import send_email_html


class TestIcsBuilder(unittest.TestCase):
    def test_empty_or_invalid_schedules_return_none(self):
        self.assertIsNone(build_schedules_ics([]))
        self.assertIsNone(build_schedules_ics([{"title": "缺日期"}]))
        self.assertIsNone(build_schedules_ics([{"start_date": "2026-12-25", "title": "   "}]))
        self.assertIsNone(build_schedules_ics([{"start_date": "not-a-date", "title": "非法日期"}]))

    def test_timed_event_converts_timezone_to_utc_without_vtimezone(self):
        ics_bytes = build_schedules_ics([
            {
                "schedule_id": "abc123def456",
                "message_id": "<flight-1@example.com>",
                "title": "纽约技术终面",
                "subject": "Final Interview Invitation",
                "from": "hr@example.com",
                "tldr": "线上终面确认",
                "action_items": ["提前10分钟调试麦克风", "准备项目案例"],
                "start_date": "2026-12-28",
                "end_date": "2026-12-28",
                "start_time": "09:30",
                "end_time": "11:00",
                "timezone": "America/New_York",
                "priority": "P0",
            }
        ])
        self.assertIsNotNone(ics_bytes)
        raw_text = ics_bytes.decode("utf-8")
        # 统一转为 UTC，不产生悬空 TZID；个人导入附件不携带 METHOD:PUBLISH（避免 RFC 5546 要求 ORGANIZER）
        self.assertNotIn("TZID=", raw_text)
        self.assertNotIn("METHOD:PUBLISH", raw_text)

        cal = Calendar.from_ical(ics_bytes)
        events = [comp for comp in cal.walk("VEVENT")]
        self.assertEqual(len(events), 1)

        ev = events[0]
        self.assertEqual(str(ev["UID"]), "abc123def456@inbox-agent.daily-actions")
        self.assertEqual(str(ev["SUMMARY"]), "纽约技术终面")
        self.assertEqual(int(ev["SEQUENCE"]), 0)
        # EST (UTC-5): 09:30 -> 14:30Z, 11:00 -> 16:00Z
        self.assertEqual(ev["DTSTART"].dt, datetime(2026, 12, 28, 14, 30, tzinfo=UTC))
        self.assertEqual(ev["DTEND"].dt, datetime(2026, 12, 28, 16, 0, tzinfo=UTC))
        desc = str(ev["DESCRIPTION"])
        self.assertIn("线上终面确认", desc)
        self.assertIn("原日程时区: America/New_York", desc)
        self.assertIn("提前10分钟调试麦克风", desc)
        self.assertIn("<flight-1@example.com>", desc)

    def test_timed_event_missing_or_invalid_end_time_defaults_to_one_hour_in_utc(self):
        ics_bytes = build_schedules_ics([
            {
                "schedule_id": "t1",
                "title": "无结束时间会议",
                "start_date": "2026-12-28",
                "start_time": "14:00",
                "end_time": "",
                "timezone": "Asia/Shanghai",
            },
            {
                "schedule_id": "t2",
                "title": "结束早于开始兜底",
                "start_date": "2026-12-28",
                "start_time": "15:00",
                "end_time": "14:00",
                "timezone": "Invalid/Zone",
            },
        ])
        cal = Calendar.from_ical(ics_bytes)
        by_uid = {str(ev["UID"]): ev for ev in cal.walk("VEVENT")}

        # Asia/Shanghai (UTC+8): 14:00 -> 06:00Z, 15:00 -> 07:00Z
        ev1 = by_uid["t1@inbox-agent.daily-actions"]
        self.assertEqual(ev1["DTSTART"].dt, datetime(2026, 12, 28, 6, 0, tzinfo=UTC))
        self.assertEqual(ev1["DTEND"].dt, datetime(2026, 12, 28, 7, 0, tzinfo=UTC))

        ev2 = by_uid["t2@inbox-agent.daily-actions"]
        self.assertEqual(ev2["DTSTART"].dt, datetime(2026, 12, 28, 7, 0, tzinfo=UTC))
        self.assertEqual(ev2["DTEND"].dt, datetime(2026, 12, 28, 8, 0, tzinfo=UTC))

    def test_end_time_only_deadline_preserves_exact_deadline_timestamp(self):
        ics_bytes = build_schedules_ics([
            {
                "schedule_id": "ddl1",
                "title": "在线测评提交截止",
                "start_date": "2026-12-28",
                "start_time": "",
                "end_time": "23:59",
                "timezone": "Asia/Shanghai",
            },
            {
                "schedule_id": "ddl2",
                "title": "跨天申报截止",
                "start_date": "2026-12-25",
                "end_date": "2026-12-28",
                "start_time": "",
                "end_time": "18:00",
                "timezone": "Asia/Shanghai",
            },
        ])
        cal = Calendar.from_ical(ics_bytes)
        by_uid = {str(ev["UID"]): ev for ev in cal.walk("VEVENT")}

        # 单日 23:59 BJT -> 15:29Z ~ 15:59Z
        ev1 = by_uid["ddl1@inbox-agent.daily-actions"]
        self.assertEqual(ev1["DTSTART"].dt, datetime(2026, 12, 28, 15, 29, tzinfo=UTC))
        self.assertEqual(ev1["DTEND"].dt, datetime(2026, 12, 28, 15, 59, tzinfo=UTC))

        # 跨天 12-25 00:00 BJT (12-24 16:00Z) ~ 12-28 18:00 BJT (12-28 10:00Z)
        ev2 = by_uid["ddl2@inbox-agent.daily-actions"]
        self.assertEqual(ev2["DTSTART"].dt, datetime(2026, 12, 24, 16, 0, tzinfo=UTC))
        self.assertEqual(ev2["DTEND"].dt, datetime(2026, 12, 28, 10, 0, tzinfo=UTC))

    def test_all_day_single_and_multiday_use_rfc5545_exclusive_dtend(self):
        ics_bytes = build_schedules_ics([
            {
                "schedule_id": "single1",
                "title": "信用卡还款日",
                "start_date": "2026-12-25",
            },
            {
                "schedule_id": "multi1",
                "title": "广东电网面试期",
                "start_date": "2026-12-19",
                "end_date": "2026-12-24",
            },
        ])
        cal = Calendar.from_ical(ics_bytes)
        by_uid = {str(ev["UID"]): ev for ev in cal.walk("VEVENT")}

        single_ev = by_uid["single1@inbox-agent.daily-actions"]
        self.assertEqual(single_ev["DTSTART"].dt, date(2026, 12, 25))
        self.assertEqual(single_ev["DTEND"].dt, date(2026, 12, 26))

        multi_ev = by_uid["multi1@inbox-agent.daily-actions"]
        self.assertEqual(multi_ev["DTSTART"].dt, date(2026, 12, 19))
        self.assertEqual(multi_ev["DTEND"].dt, date(2026, 12, 25))

    def test_deduplicates_by_schedule_id_and_uses_monotonic_revision_sequence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mem = InboxMemory(
                filepath=Path(tmpdir) / "state.enc",
                key=Fernet.generate_key().decode(),
            )
            base = {
                "schedule_id": "dup1",
                "message_id": "<m1@example.com>",
                "title": "项目评审会",
                "start_date": "2026-12-28",
                "start_time": "10:00",
                "end_time": "11:00",
            }
            item0 = mem.add_schedule(base)
            self.assertEqual(item0.revision, 0)

            # 重复写入相同内容，revision 不应递增
            item_same = mem.add_schedule(dict(base))
            self.assertEqual(item_same.revision, 0)

            # 第一次实质修改 -> revision=1
            item1 = mem.add_schedule({**base, "start_time": "11:00", "end_time": "12:00"})
            self.assertEqual(item1.revision, 1)

            # 第二次实质修改 -> revision=2
            item2 = mem.add_schedule({**base, "start_time": "14:00", "end_time": "15:00"})
            self.assertEqual(item2.revision, 2)

            ics_bytes = build_schedules_ics([item1.to_view_dict(), item2.to_view_dict()])
            cal = Calendar.from_ical(ics_bytes)
            events = [comp for comp in cal.walk("VEVENT")]
            self.assertEqual(len(events), 1)
            self.assertEqual(int(events[0]["SEQUENCE"]), 2)
            # 14:00 BJT -> 06:00Z
            self.assertEqual(events[0]["DTSTART"].dt, datetime(2026, 12, 28, 6, 0, tzinfo=UTC))


class TestMailerAttachments(unittest.TestCase):
    @patch("utils.mailer.EmailSender")
    def test_send_email_html_sets_text_calendar_mime_for_ics_and_uses_send_otherwise(self, mock_sender_cls):
        real_builder = EmailSender(host="localhost", port=25)
        mock_sender = MagicMock()
        mock_sender.get_message.side_effect = real_builder.get_message
        mock_sender_cls.return_value = mock_sender

        ics_data = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
        ok = send_email_html(
            subject="测试简报",
            html_content="<p>hello</p>",
            gmail_user="me@example.com",
            gmail_pass="app-pass",
            receivers=["me@example.com"],
            attachments={"inbox_schedules_2026-12-24.ics": ics_data},
        )
        self.assertTrue(ok)
        mock_sender.send_message.assert_called_once()
        sent_msg = mock_sender.send_message.call_args.args[0]
        ics_parts = [p for p in sent_msg.walk() if (p.get_filename() or "").endswith(".ics")]
        self.assertEqual(len(ics_parts), 1)
        self.assertEqual(ics_parts[0].get_content_type(), "text/calendar")
        self.assertEqual(ics_parts[0].get_content_charset(), "utf-8")
        self.assertIsNone(ics_parts[0].get_param("method"))

        # 无附件时走标准 email.send()
        mock_sender.reset_mock()
        send_email_html(
            subject="无附件简报",
            html_content="<p>hello</p>",
            gmail_user="me@example.com",
            gmail_pass="app-pass",
            receivers=["me@example.com"],
        )
        mock_sender.send.assert_called_once()
        self.assertNotIn("attachments", mock_sender.send.call_args.kwargs)


class TestScheduleCompletionRemoval(unittest.TestCase):
    def test_remove_calendar_event_accepts_completion_reason_after_guards(self):
        memory = MagicMock()
        memory.remove_schedule.return_value = True
        ctx = ToolContext(
            connection=MagicMock(),
            repo=MagicMock(),
            label_service=MagicMock(),
            flag_service=MagicMock(),
            draft_service=MagicMock(),
            memory=memory,
            current_code="inbox",
        )
        ctx.calendar_checked = True
        ctx.fully_read_emails[("INBOX", 55)] = "<receipt-55@bank.example.com>"

        res = execute_tool(
            "remove_calendar_event",
            {
                "schedule_id": "bill-123",
                "message_id": "<receipt-55@bank.example.com>",
                "reason": "信用卡已还款成功核销",
            },
            ctx,
        )
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["reason"], "信用卡已还款成功核销")
        self.assertIn("信用卡已还款成功核销", res["message"])
        memory.remove_schedule.assert_called_once_with("bill-123")
        memory.save.assert_called_once()


if __name__ == "__main__":
    unittest.main()
