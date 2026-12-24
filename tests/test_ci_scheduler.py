"""测试 VPS 调度器的 TOML 校验、本地模块执行（含密钥剥离）及 SQLite 防重发状态机。"""

import os
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from ci_scheduler.__main__ import Job, Schedule, load_schedule, run_job
from ci_scheduler.dispatcher import DispatchError, run_local_module


class TestCiScheduler(unittest.TestCase):
    def test_load_repo_schedules_toml(self):
        schedule = load_schedule(Path("deploy/scheduler/schedules.toml"))
        targets = {job.target for job in schedule.jobs}
        self.assertIn("local:glados_checkin.checkin", targets)
        self.assertIn("market-fx.yml", targets)

    def test_load_schedule_rejects_invalid_target_combinations(self):
        cases = [
            # 同时配置 workflow 与 module
            'workflow = "a.yml"\nmodule = "pkg.mod"\ncron = "0 8 * * *"',
            # 两者都缺
            'cron = "0 8 * * *"',
            # 非法模块名（无点号或含非法字符）
            'module = "single"\ncron = "0 8 * * *"',
            'module = "pkg.mod;rm"\ncron = "0 8 * * *"',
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


if __name__ == "__main__":
    unittest.main()
