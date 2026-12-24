"""测试统一 LLM 路由与 Kimi K3 协议适配（temperature、reasoning_effort、reasoning_content 与 inbox_agent 集成）。"""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from inbox_agent.classifier import classify_history_email
from inbox_agent.config import get_inbox_llm_config, validate_config
from inbox_agent.engine import AgentEngine
from inbox_agent.imap.models import Email
from inbox_agent.tools import ToolContext
from utils.llm import (
    DEFAULT_KIMI_MODEL,
    KIMI_BASE_URL,
    KIMI_MIN_TIMEOUT,
    LLMConfig,
    build_assistant_message,
    build_chat_completion_kwargs,
    resolve_llm_config,
)


class TestLLMUtilsAndKimiIntegration(unittest.TestCase):
    def test_resolve_llm_config_priority_and_kimi_defaults(self):
        with patch.dict(
            os.environ,
            {
                "LLM_PROVIDER": "deepseek",
                "INBOX_LLM_PROVIDER": "kimi",
                "KIMI_API_KEY": "sk-kimi-test",
            },
            clear=True,
        ):
            cfg = resolve_llm_config(provider_env="INBOX_LLM_PROVIDER", timeout=30.0)
            self.assertEqual(cfg.provider, "kimi")
            self.assertEqual(cfg.api_key, "sk-kimi-test")
            self.assertEqual(cfg.base_url, KIMI_BASE_URL)
            self.assertEqual(cfg.model, DEFAULT_KIMI_MODEL)
            self.assertEqual(cfg.reasoning_effort, "low")
            self.assertEqual(cfg.timeout, KIMI_MIN_TIMEOUT)

        # 未设 KIMI_API_KEY 时兼容 MOONSHOT_API_KEY
        with patch.dict(
            os.environ,
            {"LLM_PROVIDER": "kimi", "MOONSHOT_API_KEY": "sk-moonshot", "KIMI_REASONING_EFFORT": "high"},
            clear=True,
        ):
            cfg = resolve_llm_config(timeout=120.0)
            self.assertEqual(cfg.api_key, "sk-moonshot")
            self.assertEqual(cfg.reasoning_effort, "high")
            self.assertEqual(cfg.timeout, 120.0)

        # 显式参数优先于环境变量
        with patch.dict(
            os.environ,
            {"LLM_PROVIDER": "kimi", "KIMI_API_KEY": "sk-kimi", "KIMI_MODEL": "kimi-k3", "KIMI_REASONING_EFFORT": "low"},
            clear=True,
        ):
            cfg = resolve_llm_config(kimi_model="kimi-k3.1-pro", kimi_reasoning_effort="high")
            self.assertEqual(cfg.model, "kimi-k3.1-pro")
            self.assertEqual(cfg.reasoning_effort, "high")

    def test_resolve_llm_config_rejects_invalid_provider_and_effort(self):
        with patch.dict(os.environ, {"LLM_PROVIDER": "unknown"}, clear=True):
            with self.assertRaises(ValueError):
                resolve_llm_config()

        with patch.dict(os.environ, {"LLM_PROVIDER": "kimi", "KIMI_REASONING_EFFORT": "medium"}, clear=True):
            with self.assertRaises(ValueError):
                resolve_llm_config()

    def test_build_chat_completion_kwargs_adapts_kimi_and_deepseek(self):
        kimi_cfg = LLMConfig(
            provider="kimi",
            api_key="sk-kimi",
            base_url=KIMI_BASE_URL,
            model="kimi-k3.1-pro",
            timeout=90.0,
            reasoning_effort="low",
        )
        kimi_kwargs = build_chat_completion_kwargs(kimi_cfg, messages=[{"role": "user", "content": "hi"}], temperature=0.1)
        self.assertNotIn("temperature", kimi_kwargs)
        self.assertEqual(kimi_kwargs["model"], "kimi-k3.1-pro")
        self.assertEqual(kimi_kwargs["reasoning_effort"], "low")

        ds_cfg = LLMConfig(
            provider="deepseek",
            api_key="sk-ds",
            base_url="https://api.deepseek.com",
            model="deepseek-flash",
            timeout=30.0,
        )
        ds_kwargs = build_chat_completion_kwargs(ds_cfg, messages=[{"role": "user", "content": "hi"}], temperature=0.1)
        self.assertEqual(ds_kwargs["temperature"], 0.1)
        self.assertNotIn("reasoning_effort", ds_kwargs)

    def test_build_assistant_message_preserves_reasoning_content(self):
        tc = SimpleNamespace(id="call_1", function=SimpleNamespace(name="route_emails", arguments="{}"))
        msg_with_rc = SimpleNamespace(content="", reasoning_content="先思考再分流", tool_calls=[tc])
        out_kimi = build_assistant_message(msg_with_rc, include_reasoning=True)
        self.assertEqual(out_kimi["role"], "assistant")
        self.assertEqual(out_kimi["reasoning_content"], "先思考再分流")
        self.assertNotIn("content", out_kimi)
        self.assertEqual(len(out_kimi["tool_calls"]), 1)

        out_default = build_assistant_message(msg_with_rc)
        self.assertNotIn("reasoning_content", out_default)

        msg_plain = SimpleNamespace(content="完成", tool_calls=None)
        out_plain = build_assistant_message(msg_plain, include_reasoning=True)
        self.assertEqual(out_plain, {"role": "assistant", "content": "完成"})

    def test_inbox_engine_kimi_omits_temperature_and_passes_reasoning_content_across_turns(self):
        kimi_cfg = LLMConfig(
            provider="kimi",
            api_key="sk-kimi-mock",
            base_url=KIMI_BASE_URL,
            model="kimi-k3.1-pro",
            timeout=90.0,
            reasoning_effort="low",
        )
        captured_calls: list[dict] = []

        tc = SimpleNamespace(id="tc_1", function=SimpleNamespace(name="list_calendar_events", arguments="{}"))
        resp1 = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="", reasoning_content="检查日程", tool_calls=[tc]))])
        resp2 = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="批次处理完成", reasoning_content="总结", tool_calls=[]))])

        def fake_create(**kwargs):
            # 深拷贝 messages 快照以便断言每轮发送内容
            snapshot = {**kwargs, "messages": [dict(m) for m in kwargs["messages"]]}
            captured_calls.append(snapshot)
            return resp1 if len(captured_calls) == 1 else resp2

        mock_client = MagicMock()
        mock_client.chat.completions.create.side_effect = fake_create

        email = Email(
            uid=1,
            message_id="<msg-1@example.com>",
            subject="测试邮件",
            from_addr="alice@example.com",
            to_addr="me@example.com",
            date="2026-12-25",
            snippet="hello",
            body="hello",
        )
        memory = MagicMock()
        memory.get_active_schedules.return_value = []
        context = ToolContext(
            connection=None,
            repo=MagicMock(),
            label_service=MagicMock(),
            flag_service=MagicMock(),
            draft_service=MagicMock(),
            memory=memory,
            current_code="inbox",
        )

        with patch("inbox_agent.engine.create_llm_client", return_value=mock_client):
            engine = AgentEngine(llm_config=kimi_cfg)
            summary = engine.run_batch_triage([email], batch_num=1, total_batches=1, context=context)

        self.assertEqual(summary, "批次处理完成")
        self.assertGreaterEqual(len(captured_calls), 2)
        for call in captured_calls:
            self.assertNotIn("temperature", call)
            self.assertEqual(call["model"], "kimi-k3.1-pro")
            self.assertEqual(call["reasoning_effort"], "low")
        # 第 2 轮发出的历史消息中必须包含第 1 轮 assistant 的 reasoning_content
        turn2_assistant_msgs = [m for m in captured_calls[1]["messages"] if m.get("role") == "assistant"]
        self.assertEqual(len(turn2_assistant_msgs), 1)
        self.assertEqual(turn2_assistant_msgs[0].get("reasoning_content"), "检查日程")

    def test_classify_history_email_supports_kimi_config(self):
        kimi_cfg = LLMConfig(
            provider="kimi",
            api_key="sk-kimi-mock",
            base_url=KIMI_BASE_URL,
            model="kimi-k3.1-pro",
            timeout=90.0,
            reasoning_effort="low",
        )
        mock_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"action": "archive_notifications", "tldr": "账单", "reason": "凭证"}'))])
        email = Email(
            uid=1,
            message_id="<h1@example.com>",
            subject="账单",
            from_addr="bill@example.com",
            to_addr="me@example.com",
            date="2025-01-01",
            snippet="invoice",
            body="invoice",
        )
        with patch("inbox_agent.classifier.OpenAI") as mock_openai_cls:
            mock_openai_cls.return_value.chat.completions.create.return_value = mock_resp
            result = classify_history_email(email, llm_config=kimi_cfg)

        self.assertEqual(result["action"], "archive_notifications")
        mock_openai_cls.assert_called_once_with(api_key="sk-kimi-mock", base_url=KIMI_BASE_URL, timeout=90.0, max_retries=2)
        create_kwargs = mock_openai_cls.return_value.chat.completions.create.call_args.kwargs
        self.assertNotIn("temperature", create_kwargs)
        self.assertEqual(create_kwargs["reasoning_effort"], "low")

    def test_inbox_validate_config_checks_kimi_key_when_kimi_selected(self):
        with (
            patch.dict(os.environ, {"INBOX_LLM_PROVIDER": "kimi", "KIMI_API_KEY": ""}, clear=True),
            patch("inbox_agent.config.GMAIL_USER", "u@gmail.com"),
            patch("inbox_agent.config.GMAIL_APP_PASS", "pass"),
            patch("inbox_agent.config.INBOX_STATE_KEY", "k"),
        ):
            self.assertEqual(get_inbox_llm_config().provider, "kimi")
            with self.assertRaises(SystemExit):
                validate_config(require_deepseek=True)


if __name__ == "__main__":
    unittest.main()
