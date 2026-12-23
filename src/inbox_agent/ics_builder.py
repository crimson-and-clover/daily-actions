"""
日历附件生成器 (ICS Builder)
基于 icalendar (RFC 5545) 将结构化待办日程导出为标准 .ics 字节流：
- 使用基于 schedule_id 的稳定 UID，支持重复导入时幂等更新而非产生重复日程；
- 支持带时区的定时日程与全天/跨天日程（遵循 RFC 5545 全天事件 DTEND 排他规范）；
- 自动按 schedule_id 去重并容错非法日期/时区输入。
"""

import hashlib
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from icalendar import Calendar, Event

_DEFAULT_TZ_NAME = "Asia/Shanghai"
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _parse_iso_date(raw: Any) -> date | None:
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if len(cleaned) < 10:
        return None
    try:
        return date.fromisoformat(cleaned[:10])
    except ValueError:
        return None


def _parse_hhmm(raw: Any) -> tuple[int, int] | None:
    if not isinstance(raw, str):
        return None
    match = _TIME_RE.match(raw.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _resolve_timezone(raw: Any) -> tuple[ZoneInfo, str]:
    tz_name = str(raw).strip() if isinstance(raw, str) and raw.strip() else _DEFAULT_TZ_NAME
    try:
        return ZoneInfo(tz_name), tz_name
    except Exception:
        return ZoneInfo(_DEFAULT_TZ_NAME), _DEFAULT_TZ_NAME


def _stable_schedule_id(item: Mapping[str, Any], start_d: date) -> str:
    raw_id = str(item.get("schedule_id") or "").strip()
    if raw_id:
        return raw_id
    seed = f"{item.get('message_id', '')}|{item.get('title', '')}|{start_d.isoformat()}"
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


def _build_description(item: Mapping[str, Any], tz_name: str) -> str:
    lines: list[str] = []
    tldr = str(item.get("tldr") or "").strip()
    if tldr:
        lines.append(tldr)

    action_items = item.get("action_items") or []
    if isinstance(action_items, list):
        clean_actions = [str(a).strip() for a in action_items if str(a).strip()]
        if clean_actions:
            lines.append("")
            lines.append("待办行动项：")
            lines.extend(f"- {act}" for act in clean_actions)

    sender = str(item.get("from") or item.get("from_addr") or "").strip()
    subject = str(item.get("subject") or "").strip()
    message_id = str(item.get("message_id") or "").strip()
    meta_lines: list[str] = []
    if tz_name and tz_name != _DEFAULT_TZ_NAME:
        meta_lines.append(f"原日程时区: {tz_name}")
    if sender:
        meta_lines.append(f"发件人: {sender}")
    if subject:
        meta_lines.append(f"原邮件主题: {subject}")
    if message_id:
        meta_lines.append(f"Message-ID: {message_id}")
    if meta_lines:
        if lines:
            lines.append("")
        lines.extend(meta_lines)

    return "\n".join(lines).strip()


def build_schedules_ics(
    schedules: Sequence[Mapping[str, Any]],
    *,
    prod_id: str = "-//Daily Actions//Inbox Agent//ZH",
) -> bytes | None:
    """将日程列表序列化为标准 RFC 5545 .ics 字节流；无有效日程时返回 None。"""
    if not schedules:
        return None

    # 同批次若存在重复 schedule_id（如先创建后更新），保留最新条目
    deduped: dict[str, tuple[date, Mapping[str, Any]]] = {}
    for item in schedules:
        if not isinstance(item, Mapping):
            continue
        start_d = _parse_iso_date(item.get("start_date"))
        title = str(item.get("title") or "").strip()
        if start_d is None or not title:
            continue
        sid = _stable_schedule_id(item, start_d)
        deduped[sid] = (start_d, item)

    if not deduped:
        return None

    cal = Calendar()
    cal.add("prodid", prod_id)
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("x-wr-calname", "Inbox Agent 日程")

    now_utc = datetime.now(UTC)

    for sid, (start_d, item) in deduped.items():
        end_d = _parse_iso_date(item.get("end_date"))
        if end_d is not None and end_d < start_d:
            end_d = None

        tz, tz_name = _resolve_timezone(item.get("timezone"))
        start_hm = _parse_hhmm(item.get("start_time"))
        end_hm = _parse_hhmm(item.get("end_time"))

        raw_rev = item.get("revision")
        if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) and raw_rev >= 0:
            sequence = raw_rev
        else:
            sequence = 1 if item.get("updated_at") else 0

        event = Event()
        event.add("uid", f"{sid}@inbox-agent.daily-actions")
        event.add("dtstamp", now_utc)
        event.add("summary", str(item.get("title")).strip())
        event.add("status", "CONFIRMED")
        event.add("sequence", sequence)

        priority_label = str(item.get("priority") or "P1").strip()
        if priority_label:
            event.add("categories", [priority_label])

        description = _build_description(item, tz_name)
        if description:
            event.add("description", description)

        if start_hm is not None:
            dt_start = datetime(start_d.year, start_d.month, start_d.day, start_hm[0], start_hm[1], tzinfo=tz)
            if end_hm is not None:
                effective_end_d = end_d or start_d
                dt_end = datetime(
                    effective_end_d.year,
                    effective_end_d.month,
                    effective_end_d.day,
                    end_hm[0],
                    end_hm[1],
                    tzinfo=tz,
                )
                if dt_end <= dt_start:
                    dt_end = dt_start + timedelta(hours=1)
            elif end_d is not None and end_d > start_d:
                dt_end = datetime(end_d.year, end_d.month, end_d.day, start_hm[0], start_hm[1], tzinfo=tz)
            else:
                dt_end = dt_start + timedelta(hours=1)
            # 统一换算为 UTC（RFC 5545 无需额外 VTIMEZONE 定义即可跨客户端精确还原）
            event.add("dtstart", dt_start.astimezone(UTC))
            event.add("dtend", dt_end.astimezone(UTC))
        elif end_hm is not None:
            # 仅有截止时分的事项（如 23:59 前提交）：保留明确截止时刻，避免退化为全天事件
            effective_end_d = end_d or start_d
            dt_end = datetime(
                effective_end_d.year,
                effective_end_d.month,
                effective_end_d.day,
                end_hm[0],
                end_hm[1],
                tzinfo=tz,
            )
            if end_d is not None and end_d > start_d:
                dt_start = datetime(start_d.year, start_d.month, start_d.day, 0, 0, tzinfo=tz)
            else:
                dt_start = dt_end - timedelta(minutes=30)
            event.add("dtstart", dt_start.astimezone(UTC))
            event.add("dtend", dt_end.astimezone(UTC))
        else:
            # RFC 5545：全天事件 DTEND 为排他日期，单日 +1 天，跨天取 end_date + 1 天
            event.add("dtstart", start_d)
            event.add("dtend", (end_d or start_d) + timedelta(days=1))

        cal.add_component(event)

    return cal.to_ical()
