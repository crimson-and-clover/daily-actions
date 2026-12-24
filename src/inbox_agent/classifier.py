"""
Inbox Agent 历史邮件清理决策模块
利用 DeepSeek 大模型对 90 天以上历史积压邮件进行清理、归档与留存研判
"""

import sys
from pathlib import Path

from openai import OpenAI

from inbox_agent.config import DEEPSEEK_MODEL, DEEPSEEK_TIMEOUT
from inbox_agent.imap.models import Email
from utils.json_parser import parse_json_safely
from utils.llm import DEEPSEEK_BASE_URL, LLMConfig, build_chat_completion_kwargs
from utils.prompt_loader import render_prompt_template
from utils.timezone import get_bjt_date_str, get_bjt_weekday_str

PROMPTS_DIR = Path(__file__).resolve().parent / "templates" / "prompts"
MAX_CLASSIFY_RETRIES = 3


def build_historical_system_prompt(current_date: str, current_weekday: str) -> str:
    return render_prompt_template(
        PROMPTS_DIR,
        "history_system.j2",
        current_date=current_date,
        current_weekday=current_weekday,
    )


def classify_history_email(
    email: Email,
    api_key: str = "",
    my_email: str = "",
    *,
    llm_config: LLMConfig | None = None,
) -> dict:
    """
    针对 90 天以上历史邮件的大模型决策：
    判断是否删除、是否归档至指定目录，或者因依然具备信息量/日程有效而保留在收件箱。
    """
    subject = email.subject or "无主题"
    from_addr = email.from_addr or "未知发件人"
    date_str = email.date or ""
    snippet = email.snippet or ""

    cfg = llm_config or LLMConfig(
        provider="deepseek",
        api_key=api_key,
        base_url=DEEPSEEK_BASE_URL,
        model=DEEPSEEK_MODEL,
        timeout=DEEPSEEK_TIMEOUT,
    )

    client = OpenAI(
        api_key=cfg.api_key,
        base_url=cfg.base_url,
        timeout=cfg.timeout,
        max_retries=2,
    )

    current_date = get_bjt_date_str()
    current_weekday = get_bjt_weekday_str()

    sys_prompt = build_historical_system_prompt(current_date, current_weekday)
    user_prompt = render_prompt_template(
        PROMPTS_DIR,
        "history_user.j2",
        current_date=current_date,
        current_weekday=current_weekday,
        from_addr=from_addr,
        date_str=date_str,
        subject=subject,
        snippet=snippet,
    )

    last_content = ""
    for attempt in range(1, MAX_CLASSIFY_RETRIES + 1):
        try:
            req_kwargs = build_chat_completion_kwargs(
                cfg,
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                response_format={"type": "json_object"},
                temperature=0.1,
                max_tokens=20000,
            )
            resp = client.chat.completions.create(**req_kwargs)
            content = resp.choices[0].message.content or ""
            last_content = content
            parsed = parse_json_safely(content)

            if isinstance(parsed, dict) and "action" in parsed:
                act = parsed.get("action")
                if act in ["delete", "archive_notifications", "archive_promotions", "archive_general", "keep_inbox"]:
                    parsed["action"] = act
                    tldr = parsed.get("tldr")
                    parsed["tldr"] = (tldr if isinstance(tldr, str) and tldr.strip() else subject[:30]).replace("\n", " ").strip()
                    action_items = parsed.get("action_items")
                    parsed["action_items"] = action_items if isinstance(action_items, list) else []
                    for key in ("start_date", "end_date", "start_time", "end_time"):
                        val = parsed.get(key)
                        parsed[key] = val.strip() if isinstance(val, str) else ""
                    try:
                        parsed["advance_days"] = max(0, min(int(parsed.get("advance_days", 0)), 30))
                    except Exception:
                        parsed["advance_days"] = 0
                    parsed["reason"] = (parsed.get("reason") or "").strip()
                    return parsed
                else:
                    print(
                        f"[Classifier Warning] 第 {attempt}/{MAX_CLASSIFY_RETRIES} 次历史决策输出未知的动作 '{act}'，准备重试...",
                        file=sys.stderr,
                    )
            else:
                print(
                    f"[Classifier Warning] 第 {attempt}/{MAX_CLASSIFY_RETRIES} 次历史决策未能解析为合法 JSON，准备重试... 原始内容: {content[:200]}",
                    file=sys.stderr,
                )
        except Exception as e:
            print(
                f"[Classifier Warning] 第 {attempt}/{MAX_CLASSIFY_RETRIES} 次历史决策调用或解析异常: {e}，准备重试...",
                file=sys.stderr,
            )

    raise RuntimeError(f"[Classifier Fatal] 大模型返回内容重试 {MAX_CLASSIFY_RETRIES} 次后仍无法解析为合法历史处置决策 JSON: {last_content[:200]}")
