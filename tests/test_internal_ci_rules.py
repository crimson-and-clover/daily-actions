"""
测试内部 CI 规则配置加载、前缀匹配逻辑、发件人安全防伪造、前置过滤与报表降噪
"""

import tempfile
import unittest
from pathlib import Path

from inbox_agent.imap.models import Email
from inbox_agent.rules import InternalCIRules, is_internal_ci, load_internal_ci_rules
from inbox_agent.tracker import BatchTracker


class TestInternalCIRules(unittest.TestCase):
    def test_load_default_rules(self):
        """测试加载默认存在的 internal_ci_rules.json"""
        rules = load_internal_ci_rules()
        self.assertIsInstance(rules, InternalCIRules)
        self.assertTrue(len(rules.subject_prefixes) > 0)
        self.assertIn("[Paper Agent]", rules.subject_prefixes)
        self.assertIn("[Reviewer Radar]", rules.subject_prefixes)

    def test_load_fallback_on_missing_or_corrupted(self):
        """测试文件缺失或内容损坏时的安全兜底回退机制"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            non_exist = Path(tmp_dir) / "not_found.json"
            rules_missing = load_internal_ci_rules(non_exist)
            self.assertIsInstance(rules_missing, InternalCIRules)
            self.assertIn("[Paper Agent]", rules_missing.subject_prefixes)

            bad_json = Path(tmp_dir) / "bad.json"
            bad_json.write_text("{corrupted json", encoding="utf-8")
            rules_bad = load_internal_ci_rules(bad_json)
            self.assertIsInstance(rules_bad, InternalCIRules)
            self.assertIn("[Paper Agent]", rules_bad.subject_prefixes)

    def test_is_internal_ci_prefix_matching(self):
        """测试邮件是否精准命中系统固定前缀"""
        # 1. 命中已知模块的主题开头前缀
        self.assertTrue(is_internal_ci(subject="[Paper Agent] 2026-10-29 AI前沿精读早报"))
        self.assertTrue(is_internal_ci(subject="[paper agent] 全部小写前缀测试"))
        self.assertTrue(is_internal_ci(subject="  [Reviewer Radar] 顶会截期提醒（带前置空格）"))
        self.assertTrue(is_internal_ci(subject="[Market FX] 2026-10-29 全球宏观早报"))
        self.assertTrue(is_internal_ci(subject="[World News] 2026-10-29 国际要闻快讯"))
        self.assertTrue(is_internal_ci(subject="[Inbox Agent] 2026-10-29 智能整理简报"))

        # 2. 正常工作或讨论邮件绝对不应误判（即使主题包含 agent）
        self.assertFalse(is_internal_ci(subject="关于下周 AI Agent 项目技术评审的讨论"))
        self.assertFalse(is_internal_ci(subject="Re: Customer support agent feedback"))
        self.assertFalse(is_internal_ci(subject="银行信用卡10月对账单"))
        self.assertFalse(is_internal_ci(subject=""))

    def test_sender_security_spoofing_defense(self):
        """测试安全防伪造：外部恶意发件人伪造系统前缀应被严密拦截"""
        # 1. 发件人是配置的自身账号，且命中前缀 -> 正常认定为内部 CI
        self.assertTrue(
            is_internal_ci(
                subject="[Paper Agent] 2026-10-29 学术研报",
                sender="My Name <me@gmail.com>",
                my_email="me@gmail.com",
            )
        )
        # 2. 外部恶意发件人伪造前缀 -> 坚决拒绝，绝不能静默吞噬
        self.assertFalse(
            is_internal_ci(
                subject="[Paper Agent] 给你转账 100 万元确认",
                sender="Hacker <attacker@evil.com>",
                my_email="me@gmail.com",
            )
        )

    def test_email_subject_matching(self):
        """测试对 Email 对象的 subject 进行判定"""
        ci_email = Email(
            uid=101,
            message_id="msg-ci-1",
            subject="[Inbox Agent] 智能邮件整理简报 (2026-10-29 20:00 BJT)",
            from_addr="myaccount@gmail.com",
            to_addr="myaccount@gmail.com",
            date="2026-10-29",
            snippet="今日邮件整理完毕",
            body="正文内容",
        )
        self.assertTrue(is_internal_ci(ci_email.subject, sender=ci_email.from_addr, my_email="myaccount@gmail.com"))

        normal_email = Email(
            uid=102,
            message_id="msg-normal-1",
            subject="周五团建安排确认与 Agent 团队分工",
            from_addr="hr@company.com",
            to_addr="myaccount@gmail.com",
            date="2026-10-29",
            snippet="团建报名",
            body="请在周四前确认",
        )
        self.assertFalse(is_internal_ci(normal_email.subject, sender=normal_email.from_addr, my_email="myaccount@gmail.com"))

    def test_tracker_systems_filtering_and_count_consistency(self):
        """测试 BatchTracker 在生成 systems 列表与 systems_moved_count 时口径完全一致"""
        tracker = BatchTracker(user_email="myaccount@gmail.com")
        ci_email = Email(
            uid=201,
            message_id="msg-ci-2",
            subject="[World News] 2026-10-29 国际要闻快讯",
            from_addr="myaccount@gmail.com",
            to_addr="myaccount@gmail.com",
            date="2026-10-29",
            snippet="要闻速览",
            body="正文",
        )
        normal_system_email = Email(
            uid=202,
            message_id="msg-sys-2",
            subject="GitHub Security Alert: Dependabot updates",
            from_addr="notifications@github.com",
            to_addr="myaccount@gmail.com",
            date="2026-10-29",
            snippet="安全漏洞更新",
            body="正文",
        )
        # 外部恶意仿冒内部 CI 前缀的钓鱼邮件
        spoofed_email = Email(
            uid=203,
            message_id="msg-spoofed-3",
            subject="[Paper Agent] 仿冒学术研报钓鱼邮件",
            from_addr="attacker@evil.com",
            to_addr="myaccount@gmail.com",
            date="2026-10-29",
            snippet="点击假冒链接",
            body="正文",
        )
        tracker.register_batch_emails([ci_email, normal_system_email, spoofed_email])
        # 内部 CI 邮件在阶段 2.5 标记 is_internal_ci=True
        tracker.record_route(
            email_reasons={"msg-ci-2": "内部CI通知"},
            destination="system_notification",
            is_internal_ci=True,
        )
        # 普通通知与被模型误判为通知的仿冒邮件
        tracker.record_route(
            email_reasons={
                "msg-sys-2": "系统通知类归档",
                "msg-spoofed-3": "系统通知类归档",
            },
            destination="system_notification",
        )

        systems = tracker.systems
        # 内部 CI 邮件 201 被过滤，普通通知 202 与仿冒邮件 203 均保留（坚决不让仿冒邮件在日报中隐身）
        self.assertEqual(len(systems), 2)
        system_uids = [s["uid"] for s in systems]
        self.assertNotIn(201, system_uids)
        self.assertIn(202, system_uids)
        self.assertIn(203, system_uids)
        # 核心校验：计数属性与列表条数严格一致 (均为 2)
        self.assertEqual(tracker.systems_moved_count, 2)


if __name__ == "__main__":
    unittest.main()
