"""负责派发 GitHub 工作流或执行允许的本地模块任务。"""

import os
import subprocess
import sys
from urllib.parse import quote

import requests

# 覆盖本地任务完整重试预算（如签到 + 兑换各最多 3 次重试）并留出余量。
LOCAL_JOB_TIMEOUT_SECONDS = 180
_SENSITIVE_PARENT_ENV_KEYS = frozenset({"GITHUB_TOKEN"})


class DispatchError(Exception):
    def __init__(self, message: str, *, uncertain: bool):
        super().__init__(message)
        self.uncertain = uncertain


def dispatch(repository: str, workflow: str, ref: str, token: str) -> str:
    """单次 POST；不重试可能已经成功的请求。"""
    url = f"https://api.github.com/repos/{repository}/actions/workflows/{quote(workflow, safe='')}/dispatches"
    try:
        response = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2026-03-10",
            },
            json={"ref": ref},
            timeout=(10, 30),
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        # 不输出请求对象、headers 或异常全文，避免凭据进入日志。
        raise DispatchError(f"网络异常（{type(exc).__name__}），结果未知，请先检查 Actions", uncertain=True) from exc
    with response:
        if response.status_code not in {200, 204}:
            raise DispatchError(f"GitHub API 返回 HTTP {response.status_code}", uncertain=response.status_code >= 500)
        fallback = f"https://github.com/{repository}/actions/workflows/{quote(workflow, safe='')}"
        if response.status_code == 204:
            return fallback
        try:
            body = response.json()
        except ValueError:
            return fallback  # 请求已成功，缺少运行链接也不得重发。
        return (body.get("html_url") or fallback) if isinstance(body, dict) else fallback


def run_local_module(module: str, *, timeout: int = LOCAL_JOB_TIMEOUT_SECONDS) -> str:
    """在子进程中执行本地 Python 模块；剥离调度器自身的敏感令牌。"""
    child_env = {k: v for k, v in os.environ.items() if k not in _SENSITIVE_PARENT_ENV_KEYS}
    try:
        completed = subprocess.run(
            [sys.executable, "-m", module],
            env=child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise DispatchError(f"本地任务超时（>{timeout}s），结果未知", uncertain=True) from exc
    except OSError as exc:
        raise DispatchError(f"无法启动本地任务（{type(exc).__name__}）", uncertain=False) from exc

    primary = completed.stdout if completed.returncode == 0 else completed.stderr
    fallback = completed.stderr if completed.returncode == 0 else completed.stdout
    lines = [line.strip() for line in primary.splitlines() if line.strip()]
    if not lines:
        lines = [line.strip() for line in fallback.splitlines() if line.strip()]
    summary = lines[-1][:200] if lines else f"exit={completed.returncode}（无输出）"
    if completed.returncode != 0:
        raise DispatchError(f"本地任务退出码 {completed.returncode}：{summary}", uncertain=False)
    return summary
