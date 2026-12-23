import json
import unittest
from unittest.mock import MagicMock

from inbox_agent.engine import (
    AgentEngine,
    build_batch_user_prompt,
    build_system_prompt,
)
from inbox_agent.imap.connection import ImapConnection
from inbox_agent.imap.flags import FlagService
from inbox_agent.imap.labels import LabelService
from inbox_agent.imap.models import Email
from inbox_agent.imap.repo import MessageRepo
from inbox_agent.memory import InboxMemory, ScheduleItem
from inbox_agent.tools import ToolContext, execute_tool


def make_test_email(
    uid: int = 1,
    message_id: str = "<test@domain.com>",
    subject: str = "测试主题",
    from_addr: str = "sender@domain.com",
    body: str = "测试正文内容",
    snippet: str = "测试摘要",
) -> Email:
    return Email(
        uid=uid,
        message_id=message_id,
        subject=subject,
        from_addr=from_addr,
        to_addr="me@domain.com",
        date="2026-10-20",
        snippet=snippet,
        body=body,
    )


class TestAgentEnginePrompts(unittest.TestCase):
    """测试 Jinja2 Prompt 渲染逻辑"""

    def test_build_system_prompt(self):
        prompt = build_system_prompt(user_email="test@domain.com", current_code="inbox")
        self.assertIn("test@domain.com", prompt)
        self.assertIn("INBOX", prompt)
        self.assertIn("create_calendar_event", prompt)

    def test_build_batch_user_prompt(self):
        long_body = ("A" * 2000) + ("B" * 500)
        batch_emails = [
            make_test_email(
                uid=101,
                message_id="<meeting-101@domain.com>",
                subject="周度规划会议",
                body=long_body,
            )
        ]
        prompt = build_batch_user_prompt(
            batch_emails,
            batch_num=1,
            total_batches=3,
            current_code="inbox",
        )
        self.assertIn("[UID: 101]", prompt)
        self.assertIn("Message-ID: <meeting-101@domain.com>", prompt)
        self.assertIn("周度规划会议", prompt)
        self.assertIn("[批次 1/3]", prompt)
        # 精确验证正文摘要保留前 2000 字符并截断超出部分
        self.assertIn("A" * 2000, prompt)
        self.assertNotIn("B" * 10, prompt)


class TestAgentEngineExecution(unittest.TestCase):
    """测试 AgentEngine ReAct 多轮循环与批次处理逻辑 (Email 强类型)"""

    def setUp(self):
        self.mock_conn = MagicMock(spec=ImapConnection)
        self.mock_conn.is_connected.return_value = True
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
        )

    def test_offline_mode_triage(self):
        """测试无 API Key 离线模式纯净跳过，不标记状态"""
        engine = AgentEngine(api_key="")
        emails = [
            make_test_email(uid=1, message_id="<m-1>", subject="普通邮件 1"),
            make_test_email(uid=2, message_id="<m-2>", subject="普通邮件 2"),
        ]
        res = engine.run_batch_triage(
            batch_emails=emails,
            batch_num=1,
            total_batches=1,
            context=self.context,
        )
        self.assertIn("离线模式", res)
        # 核心断言：离线模式下不得写入已处理状态
        self.mock_memory.mark_processed.assert_not_called()

    def test_calendar_check_does_not_carry_over_between_batches(self):
        """同一个上下文用于下一批次时，旧查询状态必须失效。"""
        engine = AgentEngine(api_key="")
        self.mock_memory.get_active_schedules.return_value = []
        for batch_num in (1, 2):
            mail = make_test_email(uid=batch_num)
            execute_tool("list_calendar_events", {}, self.context)
            engine.run_batch_triage(
                batch_emails=[mail],
                batch_num=batch_num,
                total_batches=2,
                context=self.context,
            )
            self.context.fully_read_emails[("INBOX", batch_num)] = mail.message_id
            blocked = execute_tool(
                "remove_calendar_event",
                {"schedule_id": "s-1", "message_id": mail.message_id},
                self.context,
            )
            self.assertEqual(blocked["code"], "calendar_check_required")
        self.mock_memory.remove_schedule.assert_not_called()

    def test_calendar_writes_wait_for_query_results_from_previous_turn(self):
        """首次查询同轮的创建/删除被拦截，下一轮可复用查询连续操作。"""
        engine = AgentEngine(api_key="")
        engine.client = MagicMock()
        self.mock_memory.get_active_schedules.return_value = [{"schedule_id": "old-event", "title": "旧日程"}]
        self.mock_memory.add_schedule.side_effect = lambda payload: ScheduleItem.model_validate(payload)
        self.mock_memory.remove_schedule.return_value = True
        self.mock_repo.read_email_content.return_value = {
            "status": "success",
            "uid": 1,
            "message_id": "<test@domain.com>",
            "body": "完整正文",
            "truncated": False,
        }

        def tool(call_id, name, args):
            tc = MagicMock()
            tc.id = call_id
            tc.function.name = name
            tc.function.arguments = json.dumps(args)
            return tc

        create_args = {"title": "会议", "start_date": "2099-01-01", "message_id": "<test@domain.com>"}
        remove_args = {"schedule_id": "old-event", "message_id": "<test@domain.com>"}
        calls = [
            [tool("read", "read_email_content", {"email_uid": 1})],
            [tool("list", "list_calendar_events", {}),
             tool("early-create", "create_calendar_event", create_args),
             tool("early-remove", "remove_calendar_event", remove_args)],
            [tool("create", "create_calendar_event", create_args),
             tool("remove", "remove_calendar_event", remove_args)],
        ]
        engine.client.chat.completions.create.side_effect = [
            MagicMock(choices=[MagicMock(message=MagicMock(content="", tool_calls=batch))])
            for batch in calls
        ]
        engine.run_batch_triage([make_test_email()], 1, 1, self.context, max_turns=3)
        messages = engine.client.chat.completions.create.call_args.kwargs["messages"]
        results = {msg["tool_call_id"]: json.loads(msg["content"]) for msg in messages if msg["role"] == "tool"}
        self.assertEqual(results["early-create"]["code"], "calendar_check_required")
        self.assertEqual(results["early-remove"]["code"], "calendar_check_required")
        self.assertEqual(results["create"]["status"], "success")
        self.assertEqual(results["remove"]["status"], "success")
        self.mock_memory.get_active_schedules.assert_called_once()
        self.mock_memory.add_schedule.assert_called_once()
        self.mock_memory.remove_schedule.assert_called_once_with("old-event")

    def test_failed_calendar_query_does_not_unlock_next_turn(self):
        """首次查询失败后，下一轮也不能修改日程。"""
        engine = AgentEngine(api_key="")
        engine.client = MagicMock()
        self.mock_memory.get_active_schedules.side_effect = RuntimeError("读取日程失败")
        query = MagicMock(id="list")
        query.function.name = "list_calendar_events"
        query.function.arguments = "{}"
        remove = MagicMock(id="remove")
        remove.function.name = "remove_calendar_event"
        remove.function.arguments = '{"schedule_id": "old-event"}'
        engine.client.chat.completions.create.side_effect = [
            MagicMock(choices=[MagicMock(message=MagicMock(content="", tool_calls=[call]))])
            for call in (query, remove)
        ]
        engine.run_batch_triage([make_test_email()], 1, 1, self.context, max_turns=2)
        self.mock_memory.remove_schedule.assert_not_called()
        self.assertFalse(self.context.calendar_checked)

    def test_tool_failure_does_not_mark_processed(self):
        """测试工具调用失败后模型仅回复说明文本时，绝不误标已处理"""
        engine = AgentEngine(api_key="mock_key")
        mock_client = MagicMock()
        engine.client = mock_client

        # 第一轮：模型发起了非法标签的 route_emails 调用，执行返回 error
        tc = MagicMock()
        tc.id = "call_err"
        tc.function.name = "route_emails"
        tc.function.arguments = '{"email_uids": [101], "destination": "invalid_label_code"}'

        resp_turn1 = MagicMock()
        resp_turn1.choices = [MagicMock(message=MagicMock(content="尝试分类", tool_calls=[tc]))]

        # 第二轮：模型无工具调用，回复“抱歉，参数错误”，触发系统对账催促
        resp_turn2 = MagicMock()
        resp_turn2.choices = [MagicMock(message=MagicMock(content="抱歉，该标签非法无法处置。", tool_calls=[]))]

        # 第三轮：催促后模型仍确认无法处置，给出最终结论
        resp_turn3 = MagicMock()
        resp_turn3.choices = [MagicMock(message=MagicMock(content="抱歉，经确认仍无法处置该邮件。", tool_calls=[]))]

        mock_client.chat.completions.create.side_effect = [resp_turn1, resp_turn2, resp_turn3]

        emails = [make_test_email(uid=101, message_id="<m-101>", subject="失败测试")]
        summary = engine.run_batch_triage(
            batch_emails=emails,
            batch_num=1,
            total_batches=1,
            context=self.context,
        )
        self.assertIn("抱歉", summary)
        # 核心断言：未成功处置的邮件绝不标记已处理！
        self.mock_memory.mark_processed.assert_not_called()

    def test_flag_only_does_not_mark_processed(self):
        """测试纯 mark_email_flags 调整未确定去向时，不标记为完成处置"""
        engine = AgentEngine(api_key="mock_key")
        mock_client = MagicMock()
        engine.client = mock_client
        self.mock_repo.read_email_content.return_value = {
            "status": "success",
            "uid": 102,
            "message_id": "<m-102>",
            "body": "完整正文",
            "truncated": False,
        }

        tr = MagicMock(id="call_read")
        tr.function.name = "read_email_content"
        tr.function.arguments = '{"email_uid": 102}'
        resp_turn0 = MagicMock()
        resp_turn0.choices = [MagicMock(message=MagicMock(content="先读全文", tool_calls=[tr]))]

        tc = MagicMock()
        tc.id = "call_flag"
        tc.function.name = "mark_email_flags"
        tc.function.arguments = '{"email_uids": [102], "is_read": true}'

        resp_turn1 = MagicMock()
        resp_turn1.choices = [MagicMock(message=MagicMock(content="仅标已读", tool_calls=[tc]))]
        resp_turn2 = MagicMock()
        resp_turn2.choices = [MagicMock(message=MagicMock(content="已标已读。", tool_calls=[]))]
        resp_turn3 = MagicMock()
        resp_turn3.choices = [MagicMock(message=MagicMock(content="已确认仅标已读，无需打标。", tool_calls=[]))]
        mock_client.chat.completions.create.side_effect = [resp_turn0, resp_turn1, resp_turn2, resp_turn3]

        emails = [make_test_email(uid=102, message_id="<m-102>", subject="仅改旗标")]
        engine.run_batch_triage(
            batch_emails=emails,
            batch_num=1,
            total_batches=1,
            context=self.context,
        )
        # 核心断言：旗标修改确实执行成功，但未确定去向时不标记已处理！
        self.mock_flags.mark_flags.assert_called_once_with(
            email_uids=[102], is_read=True, is_starred=None, code="inbox"
        )
        self.mock_memory.mark_processed.assert_not_called()

    def test_active_reconciliation_prompts_model_to_finish_unhandled_emails(self):
        """测试对账拦截机制：模型提前退出时催促其补齐未处理邮件"""
        engine = AgentEngine(api_key="mock_key")
        mock_client = MagicMock()
        engine.client = mock_client
        self.mock_repo.read_email_content.side_effect = lambda **args: {
            "status": "success",
            "uid": args["email_uid"],
            "message_id": f"<m-{args['email_uid']}>",
            "body": "完整正文",
            "truncated": False,
        }

        # 第一轮：完整阅读两封邮件
        tr1 = MagicMock(id="read_101")
        tr1.function.name = "read_email_content"
        tr1.function.arguments = '{"email_uid": 101}'
        tr2 = MagicMock(id="read_102")
        tr2.function.name = "read_email_content"
        tr2.function.arguments = '{"email_uid": 102}'
        resp_turn0 = MagicMock()
        resp_turn0.choices = [MagicMock(message=MagicMock(content="先阅读全文", tool_calls=[tr1, tr2]))]

        # 第二轮：模型只处理了 101
        tc1 = MagicMock()
        tc1.id = "call_1"
        tc1.function.name = "route_emails"
        tc1.function.arguments = json.dumps({"emails": [{"email_uid": 101, "tldr": "商业推广邮件"}], "destination": "promotions"})
        resp_turn1 = MagicMock()
        resp_turn1.choices = [MagicMock(message=MagicMock(content="处理101", tool_calls=[tc1]))]

        # 第三轮：模型试图结束对话总结（漏掉了 102）
        resp_turn2 = MagicMock()
        resp_turn2.choices = [MagicMock(message=MagicMock(content="我处理完了。", tool_calls=[]))]

        # 第四轮：系统拦截追加催促提示后，模型发起对 102 的留存确认
        tc2 = MagicMock()
        tc2.id = "call_2"
        tc2.function.name = "route_emails"
        tc2.function.arguments = json.dumps({"emails": [{"email_uid": 102, "tldr": "工作邮件留存"}], "destination": "inbox"})
        resp_turn3 = MagicMock()
        resp_turn3.choices = [MagicMock(message=MagicMock(content="补充处理102", tool_calls=[tc2]))]

        # 第五轮：全部处置完成，输出最终总结
        resp_turn4 = MagicMock()
        resp_turn4.choices = [MagicMock(message=MagicMock(content="全批次全部处置完毕！", tool_calls=[]))]

        mock_client.chat.completions.create.side_effect = [resp_turn0, resp_turn1, resp_turn2, resp_turn3, resp_turn4]

        emails = [
            make_test_email(uid=101, message_id="<m-101>", subject="推广打折"),
            make_test_email(uid=102, message_id="<m-102>", subject="项目进度汇报"),
        ]

        summary = engine.run_batch_triage(
            batch_emails=emails,
            batch_num=1,
            total_batches=1,
            context=self.context,
        )

        self.assertIn("全批次全部处置完毕", summary)
        # 验证 101 与 102 的 Message-ID 均成功入库
        self.mock_memory.mark_processed.assert_any_call("<m-101>", is_spam=False)
        self.mock_memory.mark_processed.assert_any_call("<m-102>", is_spam=False)
        # 验证显式加密落盘保存
        self.mock_memory.save.assert_called_once()

    def test_react_loop_with_tool_calls(self):
        """测试 ReAct 交互：阅读全文 -> 分流 -> 输出总结"""
        engine = AgentEngine(api_key="mock_key")
        mock_client = MagicMock()
        engine.client = mock_client
        self.mock_repo.read_email_content.return_value = {
            "status": "success",
            "uid": 101,
            "message_id": "<promo-101@store.com>",
            "body": "完整正文",
            "truncated": False,
        }

        tr = MagicMock(id="read_1")
        tr.function.name = "read_email_content"
        tr.function.arguments = '{"email_uid": 101}'
        resp_turn0 = MagicMock()
        resp_turn0.choices = [MagicMock(message=MagicMock(content="先读取全文", tool_calls=[tr]))]

        # 第二轮：模型发起工具调用 route_emails
        tc1 = MagicMock()
        tc1.id = "call_1"
        tc1.function.name = "route_emails"
        tc1.function.arguments = json.dumps({"emails": [{"email_uid": 101, "tldr": "双十一促销广告"}], "destination": "promotions"})

        resp_turn1 = MagicMock()
        resp_turn1.choices = [
            MagicMock(message=MagicMock(content="已分析，正在处理推广邮件", tool_calls=[tc1]))
        ]

        # 第三轮：模型无工具调用，给出最终总结
        resp_turn2 = MagicMock()
        resp_turn2.choices = [
            MagicMock(message=MagicMock(content="本批次 1 封推广邮件已成功归类至促销。", tool_calls=[]))
        ]

        mock_client.chat.completions.create.side_effect = [resp_turn0, resp_turn1, resp_turn2]

        emails = [
            make_test_email(
                uid=101,
                message_id="<promo-101@store.com>",
                subject="双十一特惠活动",
                from_addr="service@store.com",
            )
        ]

        summary = engine.run_batch_triage(
            batch_emails=emails,
            batch_num=1,
            total_batches=1,
            context=self.context,
        )

        self.assertIn("本批次 1 封推广邮件已成功归类至促销", summary)
        # 验证底层 label_service 正确被调用
        self.mock_labels.route_emails.assert_called_once_with(uids=[101], destination="promotions")
        self.mock_memory.mark_processed.assert_called_with("<promo-101@store.com>", is_spam=False)

    def test_react_loop_api_error_does_not_mark_unprocessed(self):
        """测试 API 调用异常退出时，未被处置的邮件绝不标记为已处理，防止漏邮件"""
        engine = AgentEngine(api_key="mock_key")
        mock_client = MagicMock()
        engine.client = mock_client
        mock_client.chat.completions.create.side_effect = RuntimeError("DeepSeek API connection lost")

        emails = [make_test_email(uid=201, message_id="<err-201>", subject="异常测试")]
        summary = engine.run_batch_triage(
            batch_emails=emails,
            batch_num=1,
            total_batches=1,
            context=self.context,
        )
        self.assertIn("本批次邮件处置完成", summary)
        # 核心断言：未处置成功的邮件绝不能标记已处理！
        self.mock_memory.mark_processed.assert_not_called()

    def test_spam_rescue_and_spam_marking(self):
        """测试垃圾箱解救 is_spam=False 与移入垃圾箱 is_spam=True"""
        engine = AgentEngine(api_key="mock_key")
        mock_client = MagicMock()
        engine.client = mock_client
        msg_map = {301: "<rescued-301>", 302: "<confirmed-spam-302>"}
        self.mock_repo.read_email_content.side_effect = lambda **args: {
            "status": "success",
            "uid": args["email_uid"],
            "message_id": msg_map[args["email_uid"]],
            "body": "完整正文",
            "truncated": False,
        }

        tr1 = MagicMock(id="read_301")
        tr1.function.name = "read_email_content"
        tr1.function.arguments = '{"email_uid": 301}'
        tr2 = MagicMock(id="read_302")
        tr2.function.name = "read_email_content"
        tr2.function.arguments = '{"email_uid": 302}'
        resp_turn0 = MagicMock()
        resp_turn0.choices = [MagicMock(message=MagicMock(content="先阅读全文", tool_calls=[tr1, tr2]))]

        # 第二轮：解救邮件 uid=301，移入 spam uid=302
        tc1 = MagicMock()
        tc1.id = "call_rescue"
        tc1.function.name = "route_emails"
        tc1.function.arguments = json.dumps({"emails": [{"email_uid": 301, "tldr": "重要账单误判解救"}], "destination": "inbox"})

        tc2 = MagicMock()
        tc2.id = "call_spam"
        tc2.function.name = "route_emails"
        tc2.function.arguments = json.dumps({"emails": [{"email_uid": 302, "tldr": "明确博彩诈骗垃圾"}], "destination": "spam"})

        resp_turn1 = MagicMock()
        resp_turn1.choices = [
            MagicMock(message=MagicMock(content="执行解救与垃圾判定", tool_calls=[tc1, tc2]))
        ]

        resp_turn2 = MagicMock()
        resp_turn2.choices = [
            MagicMock(message=MagicMock(content="处置完毕。", tool_calls=[]))
        ]

        mock_client.chat.completions.create.side_effect = [resp_turn0, resp_turn1, resp_turn2]

        # 模拟在 spam 目录运行
        self.context.current_code = "spam"
        emails = [
            make_test_email(uid=301, message_id="<rescued-301>", subject="误判重要账单"),
            make_test_email(uid=302, message_id="<confirmed-spam-302>", subject="博彩中奖"),
        ]

        engine.run_batch_triage(
            batch_emails=emails,
            batch_num=1,
            total_batches=1,
            context=self.context,
        )

        # 验证解救邮件标记为 is_spam=False
        self.mock_memory.mark_processed.assert_any_call("<rescued-301>", is_spam=False)
        # 验证确认垃圾邮件标记为 is_spam=True
        self.mock_memory.mark_processed.assert_any_call("<confirmed-spam-302>", is_spam=True)

    def test_argument_as_list_defense(self):
        """测试模型返回参数为数组形式时不崩溃"""
        engine = AgentEngine(api_key="mock_key")
        mock_client = MagicMock()
        engine.client = mock_client

        tc = MagicMock()
        tc.id = "call_list"
        tc.function.name = "route_emails"
        tc.function.arguments = '[{"invalid": "list"}]'

        resp_turn1 = MagicMock()
        resp_turn1.choices = [MagicMock(message=MagicMock(content="错误入参", tool_calls=[tc]))]
        resp_turn2 = MagicMock()
        resp_turn2.choices = [MagicMock(message=MagicMock(content="参数异常。", tool_calls=[]))]
        resp_turn3 = MagicMock()
        resp_turn3.choices = [MagicMock(message=MagicMock(content="最终总结：无法处理。", tool_calls=[]))]
        mock_client.chat.completions.create.side_effect = [resp_turn1, resp_turn2, resp_turn3]

        emails = [make_test_email(uid=401, message_id="<m-401>", subject="测试")]
        summary = engine.run_batch_triage(
            batch_emails=emails,
            batch_num=1,
            total_batches=1,
            context=self.context,
        )
        self.assertIn("总结", summary)


if __name__ == "__main__":
    unittest.main()
