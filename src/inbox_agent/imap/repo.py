"""
邮件数据仓储层 (MessageRepo)
负责邮件的统一抓取、全文检索与正文/附件结构化解析 (UID 统一为原生 int，Fail-Fast)
"""

import email
from collections.abc import Callable, Mapping, Sequence
from email import policy
from typing import Any

from imapclient.imap_utf7 import decode as utf7_decode

from inbox_agent.imap.connection import ImapConnection
from inbox_agent.imap.labels import LABEL_SPECS, labels_to_codes
from inbox_agent.imap.models import Email, EmailContentResult
from inbox_agent.imap.parser import extract_attachment_text, parse_email_message

_HEADER_FETCH_CHUNK_SIZE = 100
_BODY_FETCH_CHUNK_SIZE = 20


def _extract_raw_email_bytes(record: Mapping[bytes, Any]) -> bytes:
    """从 IMAP fetch 记录中提取原始邮件字节，优先读取 BODY.PEEK[] 对应的 BODY[] 键。"""
    raw = record.get(b"BODY[]")
    if raw is None:
        raw = record.get(b"RFC822", b"")
    return raw or b""


def _extract_header_message_id(record: Mapping[bytes, Any]) -> str:
    """从轻量 Header PEEK 响应中提取 Message-ID。"""
    raw_hdr = record.get(b"BODY[HEADER.FIELDS (MESSAGE-ID)]", b"")
    if not raw_hdr:
        return ""
    parsed_hdr = email.message_from_bytes(raw_hdr, policy=policy.default)
    return str(parsed_hdr.get("Message-ID") or "").strip()


def _format_content_result(
    *,
    email_uid: int,
    code: str,
    folder: str,
    subject: str,
    from_addr: str,
    to_addr: str,
    date: Any,
    message_id: str,
    body: str,
    attachments: list[dict[str, Any]],
    unsubscribe_link: str,
    max_length: int,
) -> dict[str, Any]:
    """按 max_length 截断正文并构造标准 EmailContentResult 字典。"""
    body_text = body
    truncated = False
    if len(body_text) > max_length:
        body_text = (
            body_text[:max_length]
            + f"\n\n[正文已截断，总长度 {len(body_text)} 字符]"
        )
        truncated = True

    content_model = EmailContentResult(
        status="success",
        uid=email_uid,
        code=code,
        folder=folder,
        subject=subject,
        from_addr=from_addr,
        to_addr=to_addr,
        date=date,
        message_id=message_id,
        body=body_text,
        attachments=attachments,
        unsubscribe_link=unsubscribe_link,
        truncated=truncated,
    )
    return content_model.model_dump(mode="json")


class MessageRepo:
    """邮件检索与读取仓储实现"""

    def __init__(self, connection: ImapConnection):
        self.connection = connection
        # 会话级只读报文缓存：(folder_name, uid) -> Email，绑定当前连接与目录 UIDVALIDITY
        self._email_cache: dict[tuple[str, int], Email] = {}
        self._cache_client_id: int | None = None
        self._cache_uidvalidity: dict[str, int] = {}
        # 记录每次 fetch_emails 抓取时刻的目录 UIDVALIDITY，供多批次写前校验固定基准（不被中途 SELECT 覆盖）
        self.fetched_uidvalidity: dict[str, int] = {}

    def _current_uidvalidity(self, folder: str) -> int | None:
        mapping = getattr(self.connection, "folder_uidvalidity", None)
        if isinstance(mapping, Mapping):
            val = mapping.get(folder)
            if isinstance(val, int):
                return val
        return None

    def _sync_cache_epoch(self, folder: str) -> None:
        """在连接重建或目录 UIDVALIDITY 变化时自动清理过期缓存。"""
        client_id = id(self.connection.client) if self.connection.is_connected() else None
        if self._cache_client_id is not None and client_id != self._cache_client_id:
            self._email_cache.clear()
            self._cache_uidvalidity.clear()
        self._cache_client_id = client_id

        uidvalidity = self._current_uidvalidity(folder)
        if uidvalidity is not None:
            prev = self._cache_uidvalidity.get(folder)
            if prev is not None and prev != uidvalidity:
                self.invalidate_cache(folder=folder)
            self._cache_uidvalidity[folder] = uidvalidity

    def invalidate_cache(
        self,
        folder: str | None = None,
        uids: Sequence[int] | None = None,
        message_ids: Sequence[str] | None = None,
    ) -> None:
        """精准失效指定目录/UID 及同 Message-ID 的跨目录缓存；省略参数时清理对应目录或全部缓存。"""
        if message_ids:
            target_ids = {mid for mid in message_ids if mid}
            if target_ids:
                self._email_cache = {
                    k: v for k, v in self._email_cache.items() if v.message_id not in target_ids
                }

        if folder is None:
            if message_ids is None:
                self._email_cache.clear()
                self._cache_uidvalidity.clear()
                self._cache_client_id = None
            return
        if uids is None:
            self._email_cache = {k: v for k, v in self._email_cache.items() if k[0] != folder}
            self._cache_uidvalidity.pop(folder, None)
            return
        for uid in uids:
            self._email_cache.pop((folder, uid), None)

    def _build_email_from_fetch(
        self,
        uid: int,
        record: Mapping[bytes, Any],
        code: str,
        fallback_message_id: str = "",
    ) -> Email:
        """从单条 IMAP fetch 响应构建强类型 Email 实体。"""
        raw_email_bytes = _extract_raw_email_bytes(record)
        if not raw_email_bytes:
            raise RuntimeError(f"UID {uid} 的邮件报文内容为空")

        internal_dt = record.get(b"INTERNALDATE")
        parsed = parse_email_message(raw_email_bytes, internal_date=internal_dt)

        raw_labels = record.get(b"X-GM-LABELS", ())
        labels: list[str] = [
            utf7_decode(lbl) if isinstance(lbl, bytes) else str(lbl)
            for lbl in raw_labels
        ]
        current_spec = LABEL_SPECS.get(code)
        if current_spec and current_spec.label_name not in labels:
            labels.insert(0, current_spec.label_name)

        codes = labels_to_codes(labels)
        if current_spec and current_spec.code not in codes:
            codes.insert(0, current_spec.code)

        return Email(
            uid=uid,
            message_id=fallback_message_id or parsed["message_id"],
            subject=parsed["subject"],
            from_addr=parsed["from_addr"],
            to_addr=parsed["to_addr"],
            date=parsed["date"],
            raw_date=parsed.get("raw_date", ""),
            date_parsed=parsed.get("date_parsed", True),
            snippet=parsed["body"][:1000],
            body=parsed["body"],
            raw_html=parsed["raw_html"],
            attachments=parsed["attachments"],
            unsubscribe_link=parsed["unsubscribe_link"],
            labels=labels,
            codes=codes,
        )

    def fetch_emails(
        self,
        code: str = "inbox",
        criteria: Any = "ALL",
        limit: int = 100,
        reverse: bool = True,
        is_processed_func: Callable[[str], bool] | None = None,
    ) -> list[Email]:
        """统一分块批量拉取邮件并封装为 Email 实体列表，使用 BODY.PEEK[] 避免自动标已读 (Fail-Fast)"""
        if limit <= 0:
            return []

        folder = LABEL_SPECS[code].folder_name if code in LABEL_SPECS else code
        self.connection.select_folder(folder)
        self._sync_cache_epoch(folder)
        fetched_uv = self._current_uidvalidity(folder)
        if fetched_uv is not None:
            self.fetched_uidvalidity[folder] = fetched_uv
        else:
            self.fetched_uidvalidity.pop(folder, None)

        client = self.connection.client
        uids: list[int] = client.search(criteria)
        if not uids:
            return []

        selected_uids = list(reversed(uids)) if reverse else list(uids)

        # 1. 批量预检 Header Message-ID，跳过已处理邮件，消除 N+1 网络往返
        pending_targets: list[tuple[int, str]] = []
        if is_processed_func is None:
            pending_targets = [(uid, "") for uid in selected_uids[:limit]]
        else:
            for idx in range(0, len(selected_uids), _HEADER_FETCH_CHUNK_SIZE):
                chunk = selected_uids[idx : idx + _HEADER_FETCH_CHUNK_SIZE]
                header_batch = client.fetch(chunk, [b"BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"]) or {}
                for uid in chunk:
                    record = header_batch.get(uid) or {}
                    message_id = _extract_header_message_id(record)
                    if message_id and is_processed_func(message_id):
                        continue
                    pending_targets.append((uid, message_id))
                    if len(pending_targets) >= limit:
                        break
                if len(pending_targets) >= limit:
                    break

        if not pending_targets:
            return []

        # 2. 分块批量拉取完整报文 (BODY.PEEK[] 不修改 \Seen)、INTERNALDATE 与 Gmail 原生标签
        emails: list[Email] = []
        for idx in range(0, len(pending_targets), _BODY_FETCH_CHUNK_SIZE):
            chunk_targets = pending_targets[idx : idx + _BODY_FETCH_CHUNK_SIZE]
            chunk_uids = [uid for uid, _ in chunk_targets]
            full_batch = client.fetch(chunk_uids, [b"BODY.PEEK[]", b"INTERNALDATE", b"X-GM-LABELS"])
            if not full_batch:
                raise RuntimeError(f"未能批量抓取 UID {chunk_uids} 的完整报文")

            for uid, header_msg_id in chunk_targets:
                if uid not in full_batch:
                    raise RuntimeError(f"未能抓取 UID {uid} 的完整报文")
                email_obj = self._build_email_from_fetch(
                    uid=uid,
                    record=full_batch[uid],
                    code=code,
                    fallback_message_id=header_msg_id,
                )
                self._email_cache[(folder, uid)] = email_obj
                emails.append(email_obj)

        return emails

    def read_email_content(
        self,
        email_uid: int,
        code: str = "inbox",
        max_length: int = 4000,
    ) -> dict[str, Any]:
        """按 UID 读取单封邮件的完整正文及附件信息；优先命中同目录会话缓存，否则通过 BODY.PEEK[] 拉取"""
        folder = LABEL_SPECS[code].folder_name if code in LABEL_SPECS else code
        # 先 SELECT 刷新目录最新 UIDVALIDITY 再同步缓存纪元，命中缓存时仍免去正文下载与重复解析
        self.connection.select_folder(folder)
        self._sync_cache_epoch(folder)

        cached = self._email_cache.get((folder, email_uid))
        if cached is not None:
            return _format_content_result(
                email_uid=email_uid,
                code=code,
                folder=folder,
                subject=cached.subject,
                from_addr=cached.from_addr,
                to_addr=cached.to_addr,
                date=cached.date,
                message_id=cached.message_id,
                body=cached.body,
                attachments=cached.attachments,
                unsubscribe_link=cached.unsubscribe_link,
                max_length=max_length,
            )

        client = self.connection.client
        fetch_data = client.fetch([email_uid], [b"BODY.PEEK[]", b"INTERNALDATE"])
        if not fetch_data or email_uid not in fetch_data:
            raise KeyError(f"在目录 {folder} 中未找到 UID 为 {email_uid} 的邮件")

        record = fetch_data.get(email_uid) or {}
        raw_bytes = _extract_raw_email_bytes(record)
        if not raw_bytes:
            raise ValueError(f"UID 为 {email_uid} 的邮件内容为空")

        internal_dt = record.get(b"INTERNALDATE")
        parsed = parse_email_message(raw_bytes, internal_date=internal_dt)

        return _format_content_result(
            email_uid=email_uid,
            code=code,
            folder=folder,
            subject=parsed["subject"],
            from_addr=parsed["from_addr"],
            to_addr=parsed["to_addr"],
            date=parsed["date"],
            message_id=parsed["message_id"],
            body=parsed["body"],
            attachments=parsed["attachments"],
            unsubscribe_link=parsed["unsubscribe_link"],
            max_length=max_length,
        )

    def read_email_attachment(
        self,
        email_uid: int,
        filename: str,
        code: str = "inbox",
        max_length: int = 4000,
        attachment_index: int | None = None,
    ) -> dict[str, Any]:
        """按需通过 BODY.PEEK[] 读取单封邮件指定 PDF 或纯文本附件的正文内容，不修改 \\Seen 标志。

        说明：当前按完整报文拉取后在解析阶段执行大小与长度限制，返回结果包含实际 Message-ID 供调用方核验身份。
        """
        folder = LABEL_SPECS[code].folder_name if code in LABEL_SPECS else code
        self.connection.select_folder(folder)
        self._sync_cache_epoch(folder)

        client = self.connection.client
        fetch_data = client.fetch([email_uid], [b"BODY.PEEK[]"])
        if not fetch_data or email_uid not in fetch_data:
            raise KeyError(f"在目录 {folder} 中未找到 UID 为 {email_uid} 的邮件")

        record = fetch_data.get(email_uid) or {}
        raw_bytes = _extract_raw_email_bytes(record)
        if not raw_bytes:
            raise ValueError(f"UID 为 {email_uid} 的邮件内容为空")

        result = extract_attachment_text(
            raw_bytes,
            filename=filename,
            max_length=max_length,
            attachment_index=attachment_index,
        )
        return {
            "uid": email_uid,
            "code": code,
            "folder": folder,
            **result,
        }

    def get_email_by_message_id(
        self,
        message_id: str,
        code: str = "inbox",
        max_length: int = 4000,
    ) -> dict[str, Any] | None:
        """根据 RFC 822 Message-ID 查找并读取邮件 (双引擎支持: Gmail 原生语法 + IMAP RFC 3501 标准语法)"""
        clean_id = (message_id or "").strip()
        if not clean_id:
            return None

        folder = LABEL_SPECS[code].folder_name if code in LABEL_SPECS else code
        self.connection.select_folder(folder)
        self._sync_cache_epoch(folder)
        client = self.connection.client

        # 1. 优先尝试 Gmail X-GM-EXT-1 专属扩展语法 (毫秒级全邮箱检索)
        uids: list[int] = []
        try:
            uids = client.gmail_search(f"rfc822msgid:{clean_id.strip('<>')}")
        except Exception:
            pass

        # 2. 回退至标准 IMAP RFC 3501 语法: HEADER Message-ID 检索 (通用各大邮件服务商)
        if not uids:
            try:
                uids = client.search([b"HEADER", b"Message-ID", clean_id.encode("utf-8")])
                if not uids and not clean_id.startswith("<"):
                    wrapped_id = f"<{clean_id}>"
                    uids = client.search([b"HEADER", b"Message-ID", wrapped_id.encode("utf-8")])
            except Exception:
                pass

        if not uids:
            return None

        return self.read_email_content(email_uid=uids[0], code=code, max_length=max_length)

    def search_emails(
        self,
        query: str = "",
        code: str = "inbox",
        unread_only: bool = False,
        sender: str = "",
        limit: int = 10,
    ) -> list[Email]:
        """按关键词、发件人、未读状态检索邮件，使用 BODY.PEEK[] 批量拉取且所有筛选条件均生效"""
        if limit <= 0:
            return []

        folder = LABEL_SPECS[code].folder_name if code in LABEL_SPECS else code
        self.connection.select_folder(folder)
        self._sync_cache_epoch(folder)
        client = self.connection.client

        clean_query = (query or "").strip()
        clean_sender = (sender or "").strip()

        uids: list[int] = []
        gmail_search_succeeded = False
        if clean_query:
            gmail_terms: list[str] = []
            if unread_only:
                gmail_terms.append("is:unread")
            if clean_sender:
                safe_sender = clean_sender.replace('"', "")
                gmail_terms.append(f'from:"{safe_sender}"' if " " in safe_sender else f"from:{safe_sender}")
            # 当存在额外筛选条件时，对原始 query 加括号分组，避免 OR 等表达式改变作用范围
            gmail_terms.append(f"({clean_query})" if gmail_terms else clean_query)
            try:
                uids = client.gmail_search(" ".join(gmail_terms))
                gmail_search_succeeded = True
            except Exception:
                pass

        if not gmail_search_succeeded:
            criteria: list[bytes] = []
            if unread_only:
                criteria.append(b"UNSEEN")
            if clean_sender:
                criteria.extend([b"FROM", clean_sender.encode("utf-8")])
            if clean_query:
                criteria.extend([b"TEXT", clean_query.encode("utf-8")])
            has_non_ascii = any(not ch.isascii() for ch in (clean_sender + clean_query))
            if has_non_ascii:
                uids = client.search(criteria if criteria else [b"ALL"], charset="UTF-8")
            else:
                uids = client.search(criteria if criteria else [b"ALL"])

        if not uids:
            return []

        selected_uids = list(reversed(uids))[:limit]
        emails: list[Email] = []
        for idx in range(0, len(selected_uids), _BODY_FETCH_CHUNK_SIZE):
            chunk = selected_uids[idx : idx + _BODY_FETCH_CHUNK_SIZE]
            fetch_batch = client.fetch(chunk, [b"BODY.PEEK[]", b"INTERNALDATE", b"X-GM-LABELS"]) or {}
            for uid in chunk:
                record = fetch_batch.get(uid)
                if not record or not _extract_raw_email_bytes(record):
                    continue
                email_obj = self._build_email_from_fetch(uid=uid, record=record, code=code)
                self._email_cache[(folder, uid)] = email_obj
                emails.append(email_obj)

        return emails
