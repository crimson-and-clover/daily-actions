"""
Inbox Agent 工具系统 (Tools Definition & Modular Dispatcher)
基于单一去向处置 (route_emails) 与独立的日历、草稿、检索工具，全部工具由 Pydantic 自动导出
"""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

import openai
from pydantic import BaseModel, ConfigDict, Field, field_validator

from inbox_agent.imap import (
    LABEL_SPECS,
    DraftService,
    Email,
    FlagService,
    ImapConnection,
    LabelService,
    MessageRepo,
)
from inbox_agent.imap.labels import PartialRouteError
from inbox_agent.memory import InboxMemory
from utils.timezone import get_now_bjt, parse_bjt_datetime

# ==============================================================================
# 1. Pydantic 工具入参模型 (用于自动导出标准 OpenAI Tool Docs)
# ==============================================================================


class EmailRouteItem(BaseModel):
    """单封邮件与其独立的处置理由，不得混入其他邮件的事项。"""

    model_config = ConfigDict(extra="forbid")

    email_uid: int = Field(description="当前批次中这封邮件的 UID")
    tldr: str = Field(min_length=1, description="仅针对这封邮件的内容摘要及处置依据，不得包含其他邮件的事项或批次总结")

    @field_validator("tldr")
    @classmethod
    def validate_tldr(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("每封邮件必须提供非空的独立处置理由")
        return value


class RouteEmailsArgs(BaseModel):
    """完整正文返回后为当前批次邮件选择唯一去向；跨目录搜索结果仅供参考，禁止 Trash"""

    model_config = ConfigDict(extra="forbid")

    emails: list[EmailRouteItem] = Field(min_length=1, description="待分流邮件，每项必须包含 email_uid 和仅属于该邮件的 tldr；相同去向可合批")
    destination: Literal["inbox", "archive", "system_notification", "promotions", "verification_code", "finance_banking", "spam"] = Field(
        description="唯一最终去向：inbox 留存收件箱，或选择 archive/system_notification/promotions/verification_code/finance_banking/spam；其他去向会被移除，禁止 trash。",
    )
    code: str | None = Field(default=None, description="UID 所属目录的标签代码，默认沿用当前运行模式目录")

    @field_validator("emails")
    @classmethod
    def validate_unique_uids(cls, values: list[EmailRouteItem]) -> list[EmailRouteItem]:
        if len({item.email_uid for item in values}) != len(values):
            raise ValueError("同一次分流调用中 email_uid 不得重复")
        return values

    @property
    def email_uids(self) -> list[int]:
        """执行定位和现有批次/全文阅读校验共用的 UID 视图，不作为工具参数导出。"""
        return [item.email_uid for item in self.emails]


class MarkFlagsArgs(BaseModel):
    """仅调整当前批次邮件的已读/未读或星标；须先完整阅读并等待结果"""

    email_uids: list[int] = Field(description="邮件 UID 列表 (int)")
    is_read: bool | None = Field(default=None, description="是否标记已读 (True=已读, False=未读)")
    is_starred: bool | None = Field(default=None, description="是否标记星标 (True=标星, False=取消星标)")
    code: str | None = Field(default=None, description="邮件所在目录对应的标签代码，默认沿用当前运行模式目录")


class ReadEmailContentArgs(BaseModel):
    """读取单封邮件的完整正文和附件信息 (正文较长时将自动截断)"""

    email_uid: int = Field(description="邮件 UID (int)")
    code: str | None = Field(default=None, description="邮件所在目录对应的标签代码，默认沿用当前运行模式目录")
    max_length: int = Field(default=4000, description="读取最大字符长度，默认 4000")


class ReadEmailAttachmentArgs(BaseModel):
    """按需读取邮件中指定 PDF 或纯文本附件的正文内容（仅当邮件正文提及关键行程/账单/通知在附件中时调用）"""

    email_uid: int = Field(description="邮件 UID (int)")
    filename: str = Field(min_length=1, description="附件文件名（须与 read_email_content 返回的 attachments 中的 filename 一致）")
    code: str | None = Field(default=None, description="邮件所在目录对应的标签代码，默认沿用当前运行模式目录")
    max_length: int = Field(default=4000, gt=0, le=50000, description="读取最大字符长度，默认 4000")
    attachment_index: int | None = Field(default=None, ge=0, description="同名附件消歧索引（对应 attachments 中的 index，无重名时可省略）")


class SearchEmailsArgs(BaseModel):
    """按关键词、发件人或未读状态检索邮件元数据"""

    query: str = Field(default="", description="搜索关键词或 Gmail 语法 (如 from:example.com)")
    code: str | None = Field(default=None, description="检索目标目录代码，默认沿用当前运行模式目录")
    unread_only: bool = Field(default=False, description="是否仅检索未读邮件")
    sender: str = Field(default="", description="限定发件人邮箱或名称")
    limit: int = Field(default=10, description="最大返回数量")


class CreateCalendarEventArgs(BaseModel):
    """仅保存本人已确认参与、被明确安排或必须办理的日程；普通活动邀请不创建。须先读完整邮件并调用 list_calendar_events 核对已有日程"""

    title: str = Field(description="日程标题 (如：季度战略复盘会、信用卡还款日、酒店入住)")
    start_date: str = Field(description="日程开始日期 (格式严格为 YYYY-MM-DD；单日事项或 DDL 填该日期)", pattern=r"^\d{4}-\d{2}-\d{2}$")
    end_date: str = Field(
        default="",
        description="日程结束日期 (可选，格式严格为 YYYY-MM-DD；跨天航班/酒店/会议/多日面试期必须填写，单日事项可留空或填与 start_date 相同)",
        pattern=r"^$|^\d{4}-\d{2}-\d{2}$",
    )
    message_id: str = Field(description="关联邮件的全局唯一 Message-ID (RFC 822)")
    start_time: str = Field(default="", description="日程开始具体时间 (如 '09:30' 或 '14:00'，格式为 HH:mm；全天日程留空)")
    end_time: str = Field(default="", description="日程结束具体时间 (如 '11:30' 或 '16:00'，格式为 HH:mm；邮件明确提及结束/抵达时间时必须填写)")
    timezone: str = Field(default="Asia/Shanghai", description="日程时区，默认 'Asia/Shanghai'")
    advance_days: int = Field(default=3, description="提前几天开始在简报中预警提醒 (默认 3 天)")
    action_items: list[str] = Field(default_factory=list, description="提取的具体行动项列表")
    priority: str = Field(default="P1", description="优先级 (P0=紧急重要, P1=重要待办, P2=常规提醒)")
    tldr: str = Field(default="", description="日程背景一句话说明")


class ListCalendarEventsArgs(BaseModel):
    """查询当前所有活跃日程；本批次首次创建或删除日程前必须先查询并核对结果"""


class RemoveCalendarEventArgs(BaseModel):
    """完整阅读取消、改期或完成回执通知并查询已有日程后，移除对应事项；须传入该通知的 message_id"""

    schedule_id: str = Field(description="要删除或核销的日程唯一 ID (schedule_id)")
    message_id: str = Field(description="本次取消、改期或完成回执邮件的 Message-ID，须先完整读取该通知，不是原日程的关联邮件 ID")
    reason: str = Field(default="", description="移除原因（如：已取消、改期替换、已还款/已提交/已办结核销）")


class CreateDraftArgs(BaseModel):
    """先完整阅读来源邮件再创建草稿；新信用 source_message_id，回复用 in_reply_to 关联"""

    to_addr: str = Field(description="收件人邮箱地址")
    subject: str = Field(description="草稿主题")
    body: str = Field(description="草稿正文内容")
    in_reply_to: str = Field(default="", description="关联回复的原邮件 Message-ID (可选)")
    source_message_id: str = Field(default="", description="新建草稿时必填：已完整阅读的来源邮件 Message-ID；回复草稿也可用 in_reply_to 关联")


# ==============================================================================
# 2. 工具执行上下文 (Tool Context)
# ==============================================================================


@dataclass
class ToolContext:
    """贯穿 Agent 工具调用的执行上下文，包含当前批次的日程查询状态"""

    connection: ImapConnection
    repo: MessageRepo
    label_service: LabelService
    flag_service: FlagService
    draft_service: DraftService
    memory: InboxMemory
    current_code: str = "inbox"
    current_emails: list[Email] = field(default_factory=list)
    calendar_checked: bool = field(default=False, init=False)
    # 真实目录名 + UID -> Message-ID，避免不同目录的 UID 碰撞。
    fully_read_emails: dict[tuple[str, int], str] = field(default_factory=dict, init=False)
    # 批次开始时快照的目录 UIDVALIDITY，防止目录重建后用旧 UID 执行写操作。
    batch_uidvalidity: dict[str, int] = field(default_factory=dict, init=False)


# ==============================================================================
# 3. 模块化工具处理器实现 (Modular Tool Handlers)
# ==============================================================================


def _check_uidvalidity_unchanged(folder: str, ctx: ToolContext) -> dict[str, Any] | None:
    """在写操作 SELECT 目录后校验 UIDVALIDITY，若目录已重建则立即清空缓存并拒绝旧批次写入。"""
    expected = ctx.batch_uidvalidity.get(folder)
    if expected is None:
        return None
    uidvalidity_map = getattr(ctx.connection, "folder_uidvalidity", None)
    if not isinstance(uidvalidity_map, Mapping):
        return None
    actual = uidvalidity_map.get(folder)
    if isinstance(actual, int) and actual != expected:
        ctx.repo.invalidate_cache(folder=folder)
        return {
            "status": "error",
            "code": "uidvalidity_changed",
            "message": f"目录 {folder} 的 UIDVALIDITY 已变化（{expected} -> {actual}），当前批次 UID 已失效，已拒绝写入。",
        }
    return None


def _handle_route_emails(args: RouteEmailsArgs, ctx: ToolContext) -> dict[str, Any]:
    uids = args.email_uids
    destination = args.destination
    reasons = {item.email_uid: item.tldr for item in args.emails}

    # 切换至 UID 所属的目标目录上下文
    code = args.code or ctx.current_code
    folder = LABEL_SPECS[code].folder_name if code in LABEL_SPECS else code
    ctx.connection.select_folder(folder)

    uidvalidity_error = _check_uidvalidity_unchanged(folder, ctx)
    if uidvalidity_error:
        return uidvalidity_error

    result: dict[str, Any] = {
        "status": "success",
        "source_code": ctx.current_code,
        "source_folder": folder,
        "destination": destination,
    }
    attempted_ids = [item["message_id"] for item in _batch_email_identities(uids, ctx) if item.get("message_id")]

    try:
        ctx.label_service.route_emails(uids=uids, destination=destination)
    except PartialRouteError as exc:
        verified_uids = exc.verified_uids
        verified_set = set(verified_uids)
        unverified_uids = [uid for uid in dict.fromkeys(uids) if uid not in verified_set]
        result.update(
            status="partial_success" if unverified_uids else "success",
            unverified_uids=unverified_uids,
            message=f"已核验 {len(verified_uids)} 封邮件分流至 {destination}，未核验 {len(unverified_uids)} 封。分流中断原因：{exc}",
        )
    else:
        verified_uids = list(dict.fromkeys(uids))
        result["message"] = f"成功将 {len(verified_uids)} 封邮件分流至唯一去向 {destination}"
    finally:
        # 无论完全成功、部分失败还是异常，均失效全部尝试分流的 UID 及跨目录同 Message-ID 缓存（同目录留存也可能移除其他业务标签）
        if uids:
            ctx.repo.invalidate_cache(folder=folder, uids=uids, message_ids=attempted_ids)

    return {
        **result,
        "affected_uids": verified_uids,
        "affected_emails": [{**item, "tldr": reasons[item["uid"]]} for item in _batch_email_identities(verified_uids, ctx)],
    }


def _handle_mark_flags(args: MarkFlagsArgs, ctx: ToolContext) -> dict[str, Any]:
    uids = args.email_uids
    if not uids:
        return {"status": "error", "message": "email_uids 不能为空"}

    code = args.code or ctx.current_code
    folder = LABEL_SPECS[code].folder_name if code in LABEL_SPECS else code
    ctx.connection.select_folder(folder)
    uidvalidity_error = _check_uidvalidity_unchanged(folder, ctx)
    if uidvalidity_error:
        return uidvalidity_error

    ctx.flag_service.mark_flags(email_uids=uids, is_read=args.is_read, is_starred=args.is_starred, code=code)
    return {
        "status": "success",
        "affected_uids": uids,
        "is_read": args.is_read,
        "is_starred": args.is_starred,
        "code": code,
        "source_code": ctx.current_code,
        "source_folder": folder,
        "affected_emails": _batch_email_identities(uids, ctx),
        "message": f"已成功更新 {len(uids)} 封邮件的标志状态",
    }


def _handle_read_email_content(args: ReadEmailContentArgs, ctx: ToolContext) -> dict[str, Any]:
    code = args.code or ctx.current_code
    result = ctx.repo.read_email_content(email_uid=args.email_uid, code=code, max_length=args.max_length)
    if result.get("status") == "success" and result.get("truncated") is False:
        folder = LABEL_SPECS[code].folder_name if code in LABEL_SPECS else code
        ctx.fully_read_emails[(folder, args.email_uid)] = (result.get("message_id") or "").strip()
    return result


def _handle_read_email_attachment(args: ReadEmailAttachmentArgs, ctx: ToolContext) -> dict[str, Any]:
    code = args.code or ctx.current_code
    return ctx.repo.read_email_attachment(
        email_uid=args.email_uid,
        filename=args.filename,
        code=code,
        max_length=args.max_length,
        attachment_index=args.attachment_index,
    )


def _handle_search_emails(args: SearchEmailsArgs, ctx: ToolContext) -> dict[str, Any]:
    code = args.code or ctx.current_code
    emails = ctx.repo.search_emails(
        query=args.query,
        code=code,
        unread_only=args.unread_only,
        sender=args.sender,
        limit=args.limit,
    )
    # 统一返回完整的 Email 对象字典 (包含全部 13 个字段)，不再丢失正文与附件
    results = [e.to_dict() for e in emails]
    return {"status": "success", "count": len(results), "results": results}


def _handle_create_calendar_event(args: CreateCalendarEventArgs, ctx: ToolContext) -> dict[str, Any]:
    if not ctx.calendar_checked:
        return {
            "status": "error",
            "code": "calendar_check_required",
            "message": "本批次尚未成功查询日程，请先调用 list_calendar_events，读取并核对已有日程后再创建日程。",
        }

    title = args.title.strip()
    start_date = args.start_date.strip()
    end_date = args.end_date.strip()
    m_id = (args.message_id or "").strip()

    if not title or not start_date:
        return {"status": "error", "message": "title 和 start_date 不能为空"}
    if not m_id:
        return {
            "status": "error",
            "message": "message_id 不能为空，日程必须绑定具体邮件的全局 Message-ID",
        }

    # 严格真实日历日期校验
    try:
        start_dt = parse_bjt_datetime(start_date).start_of("day")
    except Exception:
        return {
            "status": "error",
            "message": f"start_date '{start_date}' 不是合法的日历日期 (格式须为 YYYY-MM-DD 且日期真实存在)",
        }

    end_dt = None
    if end_date:
        try:
            end_dt = parse_bjt_datetime(end_date).start_of("day")
        except Exception:
            return {
                "status": "error",
                "message": f"end_date '{end_date}' 不是合法的日历日期 (格式须为 YYYY-MM-DD 且日期真实存在)",
            }
        if end_dt.date() < start_dt.date():
            return {
                "status": "error",
                "message": f"end_date '{end_date}' 不能早于 start_date '{start_date}'",
            }

    # 强类型基准日校验：按结束日期（无 end_date 则按 start_date）判断，已过期失效则拦截
    now_bjt = get_now_bjt().start_of("day")
    effective_end_dt = end_dt if end_dt is not None else start_dt
    if effective_end_dt.date() < now_bjt.date():
        return {
            "status": "ignored",
            "message": f"日程结束日期 {effective_end_dt.format('YYYY-MM-DD')} 早于今日基准日 {now_bjt.format('YYYY-MM-DD')}，已过期失效，无需加入日程池",
        }

    start_t = args.start_time.strip()
    end_t = args.end_time.strip()

    email_info: dict[str, Any] = {}

    # 1. 优先从当前批次传入的邮件列表快速匹配
    for item in ctx.current_emails:
        if item.message_id == m_id:
            email_info = item.to_dict()
            break

    # 2. 本地历史已处理记录查验
    if not email_info and ctx.memory.is_processed(m_id):
        email_info = {"message_id": m_id}

    # 3. 若本地未命中且 IMAP 在线，调用双引擎检索真实性并补齐元数据
    if not email_info and ctx.connection.is_connected():
        try:
            fetched_email = ctx.repo.get_email_by_message_id(m_id, code=ctx.current_code)
            if fetched_email:
                email_info = fetched_email
        except Exception:
            pass

    # 4. 如果所有查验均判定不存在，直接拒绝防模型幻觉
    if not email_info and ctx.connection.is_connected():
        return {
            "status": "error",
            "message": f"Message-ID '{m_id}' 在当前上下文或邮箱中未检索到真实邮件，请确认 Message-ID 是否正确",
        }

    # 日程全局唯一 ID 仅跟随 Message-ID + 标题 + 开始日期派生
    seed = f"{m_id}|{title}|{start_dt.format('YYYY-MM-DD')}"
    derived_schedule_id = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]

    schedule_payload = {
        "schedule_id": derived_schedule_id,
        "message_id": m_id,
        "subject": email_info.get("subject", title),
        "from_addr": email_info.get("from_addr", ""),
        "title": title,
        "start_date": start_dt,
        "end_date": end_dt,
        "start_time": start_t,
        "end_time": end_t,
        "timezone": args.timezone.strip() or "Asia/Shanghai",
        "advance_days": args.advance_days,
        "action_items": args.action_items,
        "priority": args.priority,
        "tldr": args.tldr or email_info.get("subject", title),
        "raw_body": email_info.get("body", ""),
    }

    item = ctx.memory.add_schedule(schedule_payload)
    # 即时落盘保存状态，防止进程中断导致日程丢失
    ctx.memory.save()
    # 强制 mode="json" 导出，确保 DateTime 对象序列化为字符串，防止 engine.py json.dumps 崩溃
    if item is not None:
        item_dict = item.to_view_dict()
    else:
        item_dict = {
            **schedule_payload,
            "from": schedule_payload["from_addr"],
            "start_date": start_dt.format("YYYY-MM-DD"),
            "end_date": end_dt.format("YYYY-MM-DD") if end_dt is not None else "",
        }

    date_desc = f"{start_date} ~ {end_date}" if end_date and end_date != start_date else start_date
    return {
        "status": "success",
        "message": f"成功创建日程: {title} ({date_desc})",
        "schedule": item_dict,
    }


def _handle_list_calendar_events(_args: ListCalendarEventsArgs, ctx: ToolContext) -> dict[str, Any]:
    events = ctx.memory.get_active_schedules()
    ctx.calendar_checked = True
    return {"status": "success", "count": len(events), "events": events}


def _handle_remove_calendar_event(args: RemoveCalendarEventArgs, ctx: ToolContext) -> dict[str, Any]:
    if not ctx.calendar_checked:
        return {
            "status": "error",
            "code": "calendar_check_required",
            "message": "本批次尚未成功查询日程，请先调用 list_calendar_events，读取并核对已有日程后再删除日程。",
        }

    reason = args.reason.strip()
    success = ctx.memory.remove_schedule(args.schedule_id)
    if success:
        ctx.memory.save()
    return {
        "status": "success" if success else "not_found",
        "schedule_id": args.schedule_id,
        "reason": reason,
        "message": (
            f"日程已成功移除（原因：{reason}）" if reason else "日程已成功移除"
        ) if success else f"未找到 schedule_id 为 '{args.schedule_id}' 的日程",
    }


def _handle_create_email_draft(args: CreateDraftArgs, ctx: ToolContext) -> dict[str, Any]:
    ctx.draft_service.create_draft(
        to=args.to_addr,
        subject=args.subject,
        body=args.body,
        in_reply_to=args.in_reply_to,
    )
    draft_info = {
        "to_addr": args.to_addr,
        "subject": args.subject,
        "body": args.body,
        "in_reply_to": args.in_reply_to,
    }
    return {"status": "success", "draft": draft_info, "message": f"成功为 {args.to_addr} 创建草稿"}


# ==============================================================================
# 4. 工具注册表与分发器 (Tool Registry, AGENT_TOOLS & Dispatcher)
# ==============================================================================

TOOL_REGISTRY: dict[str, tuple[type[BaseModel], Any]] = {
    "route_emails": (RouteEmailsArgs, _handle_route_emails),
    "mark_email_flags": (MarkFlagsArgs, _handle_mark_flags),
    "read_email_content": (ReadEmailContentArgs, _handle_read_email_content),
    "read_email_attachment": (ReadEmailAttachmentArgs, _handle_read_email_attachment),
    "search_emails": (SearchEmailsArgs, _handle_search_emails),
    "create_calendar_event": (CreateCalendarEventArgs, _handle_create_calendar_event),
    "list_calendar_events": (ListCalendarEventsArgs, _handle_list_calendar_events),
    "remove_calendar_event": (RemoveCalendarEventArgs, _handle_remove_calendar_event),
    "create_email_draft": (CreateDraftArgs, _handle_create_email_draft),
}

TOOL_HANDLERS = {name: handler for name, (_, handler) in TOOL_REGISTRY.items()}

AGENT_TOOLS: list[dict[str, Any]] = [
    openai.pydantic_function_tool(model_cls, name=name)
    for name, (model_cls, _) in TOOL_REGISTRY.items()
]


def _batch_email_identities(uids: list[int], context: ToolContext) -> list[dict[str, Any]]:
    """仅在批次范围校验通过后，将执行定位转换为稳定邮件身份。"""
    emails = {email.uid: email for email in context.current_emails}
    return [{"uid": uid, "message_id": emails[uid].message_id} for uid in dict.fromkeys(uids)]


def _check_batch_scope(args: BaseModel, context: ToolContext) -> dict[str, Any] | None:
    if not isinstance(args, (RouteEmailsArgs, MarkFlagsArgs)):
        return None
    code = args.code or context.current_code
    folder = LABEL_SPECS[code].folder_name if code in LABEL_SPECS else code
    current = context.current_code
    current_folder = LABEL_SPECS[current].folder_name if current in LABEL_SPECS else current
    emails = {email.uid: email for email in context.current_emails if email.message_id}
    if folder != current_folder or any(uid not in emails for uid in args.email_uids):
        return {
            "status": "error",
            "code": "email_out_of_batch",
            "message": "分流和旗标修改仅允许操作当前批次所属目录及 UID；跨目录或批次外搜索结果仅供阅读参考。",
        }
    return None


def _check_full_read(
    args: BaseModel,
    context: ToolContext,
    receipts: Mapping[tuple[str, int], str],
) -> dict[str, Any] | None:
    """邮件写操作须绑定已完整读取的来源；引擎传入上一轮可见的读取记录。"""
    if isinstance(args, (RouteEmailsArgs, MarkFlagsArgs)):
        code = args.code or context.current_code
        folder = LABEL_SPECS[code].folder_name if code in LABEL_SPECS else code
        identities = {email.uid: email.message_id.strip() for email in context.current_emails}
        missing = [uid for uid in args.email_uids if receipts.get((folder, uid)) != identities.get(uid)]
        if not missing:
            return None
        detail = f"目录 {folder} 中的 UID {missing}"
    elif isinstance(args, (CreateCalendarEventArgs, RemoveCalendarEventArgs, CreateDraftArgs)):
        if isinstance(args, CreateDraftArgs):
            message_ids = {value.strip() for value in (args.in_reply_to, args.source_message_id) if value.strip()}
        else:
            message_ids = {args.message_id.strip()} if args.message_id.strip() else set()
        if message_ids and message_ids <= set(receipts.values()):
            return None
        detail = "操作关联的来源邮件（新建草稿须提供 source_message_id，日程操作须提供通知邮件的 message_id）"
    else:
        return None
    return {
        "status": "error",
        "code": "email_read_required",
        "message": f"尚未收到{detail}的完整正文。请先调用 read_email_content；truncated=true 时增大 max_length 重读，等待完整结果返回后再操作。",
    }


def execute_tool(
    fn_name: str,
    args: dict[str, Any] | BaseModel,
    context: ToolContext,
    *,
    read_snapshot: Mapping[tuple[str, int], str] | None = None,
) -> dict[str, Any]:
    """统一分发并执行大模型发起的工具调用，入参经 Pydantic 模型严格校验后传入对应 Handler"""
    if fn_name not in TOOL_REGISTRY:
        return {"status": "error", "message": f"未知的工具名称: '{fn_name}'"}
    model_cls, handler = TOOL_REGISTRY[fn_name]
    try:
        validated_args = args if isinstance(args, model_cls) else model_cls.model_validate(args)
    except Exception as e:
        return {"status": "error", "message": f"参数校验失败: {e}"}
    try:
        scope_error = _check_batch_scope(validated_args, context)
        if scope_error:
            return scope_error
        read_error = _check_full_read(validated_args, context, context.fully_read_emails if read_snapshot is None else read_snapshot)
        if read_error:
            return read_error
        return handler(validated_args, context)
    except Exception as e:
        return {"status": "error", "message": f"执行工具 '{fn_name}' 异常: {e}"}
