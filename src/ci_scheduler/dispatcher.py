"""负责派发 GitHub 工作流或执行允许的本地模块任务。"""

import os
import subprocess
import sys
from urllib.parse import quote

import requests

# 覆盖本地任务完整重试预算（如签到 + 兑换各最多 3 次重试）并留出余量。
LOCAL_JOB_TIMEOUT_SECONDS = 180
GITHUB_API_VERSION = "2026-03-10"
FAILURE_ISSUE_LABEL = "scheduler-alert"
_SENSITIVE_PARENT_ENV_KEYS = frozenset({"GITHUB_TOKEN"})


class DispatchError(Exception):
    def __init__(self, message: str, *, uncertain: bool):
        super().__init__(message)
        self.uncertain = uncertain


def _github_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
    }


def dispatch(repository: str, workflow: str, ref: str, token: str) -> str:
    """单次 POST；不重试可能已经成功的请求。"""
    url = f"https://api.github.com/repos/{repository}/actions/workflows/{quote(workflow, safe='')}/dispatches"
    try:
        response = requests.post(
            url,
            headers=_github_headers(token),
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


def report_failure_issue(
    repository: str,
    target: str,
    scheduled_at: str,
    status: str,
    detail: str,
    token: str,
) -> str:
    """在目标仓库新建或复用同任务的 Open Issue 记录失败告警。"""
    headers = _github_headers(token)
    issues_url = f"https://api.github.com/repos/{repository}/issues"
    title = f"[Scheduler Alert] {target}"
    safe_detail = " ".join(detail.splitlines())
    if token:
        safe_detail = safe_detail.replace(token, "***")
    safe_detail = safe_detail.replace("`", "'")[:500]
    fallback = f"https://github.com/{repository}/issues"

    try:
        list_resp = requests.get(
            issues_url,
            headers=headers,
            params={"state": "open", "labels": FAILURE_ISSUE_LABEL, "per_page": 100},
            timeout=(10, 30),
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise DispatchError(f"查询告警 Issue 网络异常（{type(exc).__name__}）", uncertain=True) from exc

    existing_number: int | None = None
    existing_url = fallback
    with list_resp:
        if list_resp.status_code != 200:
            raise DispatchError(
                f"查询告警 Issue 返回 HTTP {list_resp.status_code}",
                uncertain=list_resp.status_code >= 500,
            )
        try:
            items = list_resp.json()
        except ValueError as exc:
            raise DispatchError("查询告警 Issue 响应非合法 JSON", uncertain=True) from exc
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and "pull_request" not in item and item.get("title") == title and isinstance(item.get("number"), int):
                    existing_number = item["number"]
                    if isinstance(item.get("html_url"), str) and item["html_url"]:
                        existing_url = item["html_url"]
                    break

    summary_lines = [
        f"- **任务**：`{target}`",
        f"- **计划时间**：`{scheduled_at}`",
        f"- **状态**：`{status}`",
        f"- **摘要**：`{safe_detail}`",
    ]
    if existing_number is not None:
        comment_body = "### 再次执行失败\n\n" + "\n".join(summary_lines)
        post_url = f"{issues_url}/{existing_number}/comments"
        payload: dict[str, object] = {"body": comment_body}
        action_label = "追加告警评论"
    else:
        issue_body = "VPS 调度器执行任务失败，详情如下：\n\n" + "\n".join(summary_lines) + "\n\n修复后可关闭此 Issue；未关闭前再次失败将在此 Issue 下追加评论。"
        post_url = issues_url
        payload = {"title": title, "body": issue_body, "labels": [FAILURE_ISSUE_LABEL]}
        action_label = "创建告警 Issue"

    try:
        post_resp = requests.post(
            post_url,
            headers=headers,
            json=payload,
            timeout=(10, 30),
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise DispatchError(f"{action_label}网络异常（{type(exc).__name__}）", uncertain=True) from exc

    with post_resp:
        if post_resp.status_code != 201:
            raise DispatchError(
                f"{action_label}返回 HTTP {post_resp.status_code}",
                uncertain=post_resp.status_code >= 500,
            )
        try:
            created = post_resp.json()
        except ValueError:
            return existing_url
        if isinstance(created, dict) and isinstance(created.get("html_url"), str) and created["html_url"]:
            return created["html_url"]
        return existing_url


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
