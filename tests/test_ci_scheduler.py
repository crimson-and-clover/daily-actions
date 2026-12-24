"""测试 VPS 调度器的 TOML 校验、本地模块执行（含密钥剥离）及 SQLite 防重发状态机。"""

import os
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import requests
from apscheduler.triggers.cron import CronTrigger

from ci_scheduler.__main__ import Job, Schedule, latest_due, load_schedule, main, run_job
from ci_scheduler.dispatcher import FAILURE_ISSUE_LABEL, DispatchError, dispatch, report_failure_issue, run_local_module


class TestCiScheduler(unittest.TestCase):
    def test_load_repo_schedules_toml(self):
        schedule = load_schedule(Path("deploy/scheduler/schedules.toml"))
        jobs_by_target = {job.target: job for job in schedule.jobs}
        self.assertIn("local:glados_checkin.checkin", jobs_by_target)
        self.assertIn("market-fx.yml", jobs_by_target)
        self.assertTrue(jobs_by_target["local:glados_checkin.checkin"].alert_on_failure)
        for target, job in jobs_by_target.items():
            if target != "local:glados_checkin.checkin":
                self.assertFalse(job.alert_on_failure)

    def test_load_schedule_rejects_invalid_target_combinations(self):
        cases = [
            # 同时配置 workflow 与 module
            'workflow = "a.yml"\nmodule = "pkg.mod"\ncron = "0 8 * * *"',
            # 两者都缺
            'cron = "0 8 * * *"',
            # 非法模块名（无点号或含非法字符）
            'module = "single"\ncron = "0 8 * * *"',
            'module = "pkg.mod;rm"\ncron = "0 8 * * *"',
            # alert_on_failure 非布尔值
            'module = "pkg.mod"\ncron = "0 8 * * *"\nalert_on_failure = "yes"',
        ]
        for body in cases:
            with self.subTest(body=body), tempfile.TemporaryDirectory() as tmp:
                cfg = Path(tmp) / "schedules.toml"
                cfg.write_text(
                    f'repository = "owner/repo"\ntimezone = "Asia/Shanghai"\n\n[[jobs]]\n{body}\n',
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    load_schedule(cfg)

    def test_run_local_module_strips_github_token_and_returns_summary(self):
        captured_env = {}

        def fake_run(cmd, *, env, capture_output, text, encoding, errors, timeout, check):
            captured_env.update(env)
            self.assertEqual(encoding, "utf-8")
            self.assertEqual(errors, "replace")
            return subprocess.CompletedProcess(cmd, 0, stdout="line1\n✅ 签到成功\n", stderr="Retrying...\n")

        with patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_secret", "COOKIES_GLADOS": "abc"}, clear=False):
            with patch("ci_scheduler.dispatcher.subprocess.run", side_effect=fake_run):
                summary = run_local_module("glados_checkin.checkin")

        self.assertEqual(summary, "✅ 签到成功")
        self.assertNotIn("GITHUB_TOKEN", captured_env)
        self.assertEqual(captured_env.get("COOKIES_GLADOS"), "abc")

    def test_run_local_module_handles_nonzero_and_timeout(self):
        with patch(
            "ci_scheduler.dispatcher.subprocess.run",
            return_value=subprocess.CompletedProcess(["python"], 1, stdout="", stderr="❌ 签到失败"),
        ):
            with self.assertRaises(DispatchError) as ctx:
                run_local_module("glados_checkin.checkin")
            self.assertFalse(ctx.exception.uncertain)
            self.assertIn("退出码 1", str(ctx.exception))

        with patch(
            "ci_scheduler.dispatcher.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["python"], timeout=5),
        ):
            with self.assertRaises(DispatchError) as ctx:
                run_local_module("glados_checkin.checkin", timeout=5)
            self.assertTrue(ctx.exception.uncertain)

    def test_run_job_local_module_records_completed_and_deduplicates(self):
        schedule = Schedule(
            repository="owner/repo",
            ref="master",
            timezone=ZoneInfo("Asia/Shanghai"),
            grace_seconds=300,
            jobs=(Job(cron="* * * * *", module="glados_checkin.checkin"),),
        )
        job = schedule.jobs[0]
        fixed_now = datetime(2026, 12, 24, 0, 20, 10, tzinfo=UTC)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "dispatches.sqlite3"
            with patch("ci_scheduler.__main__.run_local_module", return_value="✅ 签到成功") as mock_local:
                with patch("ci_scheduler.__main__.datetime") as mock_dt:
                    mock_dt.now.return_value = fixed_now
                    run_job(schedule, job, state_path, token="")
                    # 同一计划时间重复触发应被 SQLite 去重跳过
                    run_job(schedule, job, state_path, token="")

            self.assertEqual(mock_local.call_count, 1)
            conn = sqlite3.connect(state_path)
            try:
                rows = conn.execute("SELECT workflow, status, detail FROM dispatches").fetchall()
            finally:
                conn.close()
            self.assertEqual(rows, [("local:glados_checkin.checkin", "completed", "✅ 签到成功")])

    def test_report_failure_issue_creates_new_issue_and_ignores_prs(self):
        list_resp = MagicMock()
        list_resp.__enter__.return_value = list_resp
        list_resp.status_code = 200
        list_resp.json.return_value = [
            {
                "number": 99,
                "title": "[Scheduler Alert] local:glados_checkin.checkin",
                "pull_request": {"url": "https://api.github.com/repos/owner/repo/pulls/99"},
            }
        ]
        post_resp = MagicMock()
        post_resp.__enter__.return_value = post_resp
        post_resp.status_code = 201
        post_resp.json.return_value = {"html_url": "https://github.com/owner/repo/issues/101"}

        with (
            patch("ci_scheduler.dispatcher.requests.get", return_value=list_resp) as mock_get,
            patch("ci_scheduler.dispatcher.requests.post", return_value=post_resp) as mock_post,
        ):
            url = report_failure_issue(
                "owner/repo",
                "local:glados_checkin.checkin",
                "2026-12-25T08:20:00+08:00",
                "failed",
                "出错含 token=ghp_secret 和 `反引号`",
                "ghp_secret",
            )

        self.assertEqual(url, "https://github.com/owner/repo/issues/101")
        mock_get.assert_called_once()
        mock_post.assert_called_once()
        post_url = mock_post.call_args.args[0]
        post_payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(post_url, "https://api.github.com/repos/owner/repo/issues")
        self.assertEqual(post_payload["title"], "[Scheduler Alert] local:glados_checkin.checkin")
        self.assertEqual(post_payload["labels"], [FAILURE_ISSUE_LABEL])
        self.assertNotIn("ghp_secret", post_payload["body"])
        self.assertIn("token=***", post_payload["body"])
        self.assertIn("'反引号'", post_payload["body"])

    def test_report_failure_issue_comments_on_existing_open_issue(self):
        list_resp = MagicMock()
        list_resp.__enter__.return_value = list_resp
        list_resp.status_code = 200
        list_resp.json.return_value = [
            {
                "number": 42,
                "title": "[Scheduler Alert] local:glados_checkin.checkin",
                "html_url": "https://github.com/owner/repo/issues/42",
            }
        ]
        post_resp = MagicMock()
        post_resp.__enter__.return_value = post_resp
        post_resp.status_code = 201
        post_resp.json.return_value = {"html_url": "https://github.com/owner/repo/issues/42#issuecomment-7"}

        with (
            patch("ci_scheduler.dispatcher.requests.get", return_value=list_resp),
            patch("ci_scheduler.dispatcher.requests.post", return_value=post_resp) as mock_post,
        ):
            url = report_failure_issue(
                "owner/repo",
                "local:glados_checkin.checkin",
                "2026-12-26T08:20:00+08:00",
                "unknown",
                "本地任务超时（>180s），结果未知",
                "ghp_secret",
            )

        self.assertEqual(url, "https://github.com/owner/repo/issues/42#issuecomment-7")
        self.assertEqual(mock_post.call_args.args[0], "https://api.github.com/repos/owner/repo/issues/42/comments")
        self.assertIn("再次执行失败", mock_post.call_args.kwargs["json"]["body"])

    def test_report_failure_issue_raises_dispatch_error_on_api_or_network_error(self):
        with patch("ci_scheduler.dispatcher.requests.get", side_effect=requests.ConnectionError("ghp_secret")):
            with self.assertRaises(DispatchError) as ctx:
                report_failure_issue("owner/repo", "local:a.b", "2026-12-25T08:20:00+08:00", "failed", "err", "ghp_secret")
            self.assertTrue(ctx.exception.uncertain)
            self.assertNotIn("ghp_secret", str(ctx.exception))

        err_resp = MagicMock()
        err_resp.__enter__.return_value = err_resp
        err_resp.status_code = 403
        with patch("ci_scheduler.dispatcher.requests.get", return_value=err_resp):
            with self.assertRaises(DispatchError) as ctx:
                report_failure_issue("owner/repo", "local:a.b", "2026-12-25T08:20:00+08:00", "failed", "err", "ghp_secret")
            self.assertFalse(ctx.exception.uncertain)
            self.assertIn("HTTP 403", str(ctx.exception))

    def test_run_job_failure_alert_honors_flag_and_swallows_alert_error(self):
        fixed_now = datetime(2026, 12, 24, 0, 20, 10, tzinfo=UTC)

        # 开启 alert_on_failure：失败时上报，且上报异常不影响状态落库
        job_alert = Job(cron="* * * * *", module="glados_checkin.checkin", alert_on_failure=True)
        schedule_alert = Schedule("owner/repo", "master", ZoneInfo("Asia/Shanghai"), 300, (job_alert,))
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "dispatches.sqlite3"
            with (
                patch("ci_scheduler.__main__.run_local_module", side_effect=DispatchError("Cookie 失效", uncertain=False)),
                patch("ci_scheduler.__main__.report_failure_issue", side_effect=DispatchError("HTTP 403", uncertain=False)) as mock_report,
                patch("ci_scheduler.__main__.datetime") as mock_dt,
            ):
                mock_dt.now.return_value = fixed_now
                run_job(schedule_alert, job_alert, state_path, token="ghp_test")

            mock_report.assert_called_once_with(
                "owner/repo",
                "local:glados_checkin.checkin",
                "2026-12-24T08:20:00+08:00",
                "failed",
                "Cookie 失效",
                "ghp_test",
            )
            conn = sqlite3.connect(state_path)
            try:
                rows = conn.execute("SELECT workflow, status, detail FROM dispatches").fetchall()
            finally:
                conn.close()
            self.assertEqual(rows, [("local:glados_checkin.checkin", "failed", "Cookie 失效")])

        # 未开启 alert_on_failure：失败时不触发告警
        job_silent = Job(cron="* * * * *", module="glados_checkin.checkin", alert_on_failure=False)
        schedule_silent = Schedule("owner/repo", "master", ZoneInfo("Asia/Shanghai"), 300, (job_silent,))
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "dispatches.sqlite3"
            with (
                patch("ci_scheduler.__main__.run_local_module", side_effect=DispatchError("boom", uncertain=False)),
                patch("ci_scheduler.__main__.report_failure_issue") as mock_report,
                patch("ci_scheduler.__main__.datetime") as mock_dt,
            ):
                mock_dt.now.return_value = fixed_now
                run_job(schedule_silent, job_silent, state_path, token="ghp_test")
            mock_report.assert_not_called()

    def test_load_schedule_rejects_invalid_top_level_and_job_fields(self):
        cases = [
            'repository = "invalid"\ntimezone = "Asia/Shanghai"\n[[jobs]]\nworkflow = "a.yml"\ncron = "0 8 * * *"\n',
            'repository = "owner/repo"\nref = "  "\ntimezone = "Asia/Shanghai"\n[[jobs]]\nworkflow = "a.yml"\ncron = "0 8 * * *"\n',
            'repository = "owner/repo"\ngrace_seconds = 0\ntimezone = "Asia/Shanghai"\n[[jobs]]\nworkflow = "a.yml"\ncron = "0 8 * * *"\n',
            'repository = "owner/repo"\ngrace_seconds = true\ntimezone = "Asia/Shanghai"\n[[jobs]]\nworkflow = "a.yml"\ncron = "0 8 * * *"\n',
            'repository = "owner/repo"\ntimezone = "Asia/Shanghai"\n[[jobs]]\nworkflow = "../evil.yml"\ncron = "0 8 * * *"\n',
            'repository = "owner/repo"\ntimezone = "Asia/Shanghai"\n[[jobs]]\nworkflow = "a.yml"\ncron = "0 8 * *"\n',
            'repository = "owner/repo"\ntimezone = "Asia/Shanghai"\n[[jobs]]\nworkflow = "a.yml"\ncron = "0 8 * * *"\nenabled = "true"\n',
            'repository = "owner/repo"\ntimezone = "Asia/Shanghai"\n[[jobs]]\nworkflow = "a.yml"\ncron = "0 8 * * *"\n[[jobs]]\nworkflow = "a.yml"\ncron = "0 9 * * *"\n',
            'repository = "owner/repo"\ntimezone = "Asia/Shanghai"\njobs = []\n',
        ]
        for content in cases:
            with self.subTest(content=content), tempfile.TemporaryDirectory() as tmp:
                cfg = Path(tmp) / "schedules.toml"
                cfg.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_schedule(cfg)

    def test_dispatch_handles_200_204_invalid_json_and_errors(self):
        resp_200 = MagicMock()
        resp_200.__enter__.return_value = resp_200
        resp_200.status_code = 200
        resp_200.json.return_value = {"html_url": "https://github.com/owner/repo/actions/runs/123"}
        with patch("ci_scheduler.dispatcher.requests.post", return_value=resp_200):
            self.assertEqual(
                dispatch("owner/repo", "daily.yml", "master", "ghp_secret"),
                "https://github.com/owner/repo/actions/runs/123",
            )

        resp_204 = MagicMock()
        resp_204.__enter__.return_value = resp_204
        resp_204.status_code = 204
        with patch("ci_scheduler.dispatcher.requests.post", return_value=resp_204):
            self.assertEqual(
                dispatch("owner/repo", "daily.yml", "master", "ghp_secret"),
                "https://github.com/owner/repo/actions/workflows/daily.yml",
            )

        resp_bad_json = MagicMock()
        resp_bad_json.__enter__.return_value = resp_bad_json
        resp_bad_json.status_code = 200
        resp_bad_json.json.side_effect = ValueError("not json")
        with patch("ci_scheduler.dispatcher.requests.post", return_value=resp_bad_json):
            self.assertEqual(
                dispatch("owner/repo", "daily.yml", "master", "ghp_secret"),
                "https://github.com/owner/repo/actions/workflows/daily.yml",
            )

        for status_code, expected_uncertain in ((422, False), (502, True)):
            resp_err = MagicMock()
            resp_err.__enter__.return_value = resp_err
            resp_err.status_code = status_code
            with patch("ci_scheduler.dispatcher.requests.post", return_value=resp_err):
                with self.assertRaises(DispatchError) as ctx:
                    dispatch("owner/repo", "daily.yml", "master", "ghp_secret")
                self.assertEqual(ctx.exception.uncertain, expected_uncertain)

        with patch("ci_scheduler.dispatcher.requests.post", side_effect=requests.Timeout("ghp_secret")):
            with self.assertRaises(DispatchError) as ctx:
                dispatch("owner/repo", "daily.yml", "master", "ghp_secret")
            self.assertTrue(ctx.exception.uncertain)
            self.assertNotIn("ghp_secret", str(ctx.exception))

    def test_latest_due_coalesces_within_grace_and_skips_outside_window(self):
        tz = ZoneInfo("Asia/Shanghai")
        trigger = CronTrigger.from_crontab("*/5 * * * *", timezone=tz)

        # 08:11:30 BJT，宽限 300s（08:06:30 ~ 08:11:30）内命中 08:10 BJT（00:10 UTC）
        now_in_window = datetime(2026, 12, 24, 0, 11, 30, tzinfo=UTC)
        self.assertEqual(latest_due(trigger, now_in_window, 300), datetime(2026, 12, 24, 0, 10, 0, tzinfo=UTC))

        # 宽限 600s 覆盖 08:05 与 08:10 两次触发，应合并返回最近的 08:10 BJT
        self.assertEqual(latest_due(trigger, now_in_window, 600), datetime(2026, 12, 24, 0, 10, 0, tzinfo=UTC))

        # 宽限 60s（08:10:30 ~ 08:11:30）内无触发，应返回 None
        self.assertIsNone(latest_due(trigger, now_in_window, 60))

    def test_run_job_workflow_submitted_and_skips_when_outside_grace(self):
        job = Job(cron="20 8 * * *", workflow="daily.yml")
        schedule = Schedule("owner/repo", "master", ZoneInfo("Asia/Shanghai"), 300, (job,))

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "dispatches.sqlite3"
            # 08:22 BJT 在 300s 宽限内，应正常派发并写 submitted
            with (
                patch("ci_scheduler.__main__.dispatch", return_value="https://github.com/owner/repo/actions/runs/9") as mock_dispatch,
                patch("ci_scheduler.__main__.datetime") as mock_dt,
            ):
                mock_dt.now.return_value = datetime(2026, 12, 24, 0, 22, 0, tzinfo=UTC)
                run_job(schedule, job, state_path, token="ghp_test")

            mock_dispatch.assert_called_once_with("owner/repo", "daily.yml", "master", "ghp_test")
            conn = sqlite3.connect(state_path)
            try:
                rows = conn.execute("SELECT workflow, status, detail FROM dispatches").fetchall()
            finally:
                conn.close()
            self.assertEqual(rows, [("daily.yml", "submitted", "https://github.com/owner/repo/actions/runs/9")])

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "dispatches.sqlite3"
            # 09:00 BJT 超出 08:20 的 300s 宽限窗口，应直接跳过且不建表写记录
            with (
                patch("ci_scheduler.__main__.dispatch") as mock_dispatch,
                patch("ci_scheduler.__main__.datetime") as mock_dt,
            ):
                mock_dt.now.return_value = datetime(2026, 12, 24, 1, 0, 0, tzinfo=UTC)
                run_job(schedule, job, state_path, token="ghp_test")
            mock_dispatch.assert_not_called()
            self.assertFalse(state_path.exists())

    def test_run_job_unknown_status_triggers_alert_and_skips_when_token_missing(self):
        job = Job(cron="* * * * *", module="glados_checkin.checkin", alert_on_failure=True)
        schedule = Schedule("owner/repo", "master", ZoneInfo("Asia/Shanghai"), 300, (job,))
        fixed_now = datetime(2026, 12, 24, 0, 20, 10, tzinfo=UTC)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "dispatches.sqlite3"
            with (
                patch("ci_scheduler.__main__.run_local_module", side_effect=DispatchError("超时", uncertain=True)),
                patch("ci_scheduler.__main__.report_failure_issue", return_value="https://github.com/owner/repo/issues/1") as mock_report,
                patch("ci_scheduler.__main__.datetime") as mock_dt,
            ):
                mock_dt.now.return_value = fixed_now
                run_job(schedule, job, state_path, token="ghp_test")
            mock_report.assert_called_once()
            self.assertEqual(mock_report.call_args.args[3], "unknown")

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "dispatches.sqlite3"
            with (
                patch("ci_scheduler.__main__.run_local_module", side_effect=DispatchError("超时", uncertain=True)),
                patch("ci_scheduler.__main__.report_failure_issue") as mock_report,
                patch("ci_scheduler.__main__.datetime") as mock_dt,
            ):
                mock_dt.now.return_value = fixed_now
                run_job(schedule, job, state_path, token="")
            mock_report.assert_not_called()

    def test_main_requires_github_token_when_alert_on_failure_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "schedules.toml"
            cfg.write_text(
                'repository = "owner/repo"\ntimezone = "Asia/Shanghai"\n\n[[jobs]]\nmodule = "glados_checkin.checkin"\ncron = "20 8 * * *"\nalert_on_failure = true\n',
                encoding="utf-8",
            )
            state_path = Path(tmp) / "state.sqlite3"
            with (
                patch.dict(os.environ, {"GITHUB_TOKEN": ""}, clear=False),
                patch("ci_scheduler.__main__.logging.basicConfig"),
                patch("sys.argv", ["ci_scheduler", "--config", str(cfg), "--state", str(state_path)]),
            ):
                with self.assertRaises(ValueError):
                    main()


if __name__ == "__main__":
    unittest.main()
