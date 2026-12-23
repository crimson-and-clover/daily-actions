"""
邮件内容解析与提取工具函数 (Parser)
利用现代 Python email (policy.default)、BeautifulSoup、html2text 与 pypdf
自动处理 RFC 2047 解码、正文提取、HTML 链接保留与按需附件文本解析
"""

import email
import io
import os
import re
from email import policy
from typing import Any

import html2text
from bs4 import BeautifulSoup
from pypdf import PdfReader

from utils.timezone import get_now_bjt, parse_bjt_datetime

_MAX_SUPPLEMENTAL_HTML_LINKS = 15
_MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
_TEXT_ATTACHMENT_TYPES = {"application/json", "application/xml"}
_TEXT_ATTACHMENT_EXTS = {".txt", ".csv", ".ics", ".md", ".json", ".xml", ".log", ".html", ".htm"}


def _html_to_markdown(raw_html: str) -> str:
    """将 HTML 转为紧凑 Markdown，保留正文、超链接及图片按钮 alt 文本，剔除图片与多余排版噪音。"""
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    for anchor in soup.find_all("a", href=True):
        if not anchor.get_text(strip=True):
            replaced = False
            for img in anchor.find_all("img", alt=True):
                alt_text = " ".join(str(img["alt"]).split())
                if alt_text:
                    img.replace_with(alt_text)
                    replaced = True
                    break
            if not replaced:
                anchor.decompose()

    converter = html2text.HTML2Text()
    converter.ignore_images = True
    converter.ignore_emphasis = True
    converter.body_width = 0
    converter.protect_links = True
    converter.unicode_snob = True
    converter.skip_internal_links = True

    markdown = converter.handle(str(soup))
    lines = [line.rstrip() for line in markdown.splitlines()]
    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
    return collapsed.strip()


def _extract_html_links(raw_html: str) -> list[tuple[str, str]]:
    """提取 HTML 中有效的 http(s) 超链接（去重保序），用于补齐 text/plain 遗漏的按钮或会议链接。"""
    soup = BeautifulSoup(raw_html, "html.parser")
    links: list[tuple[str, str]] = []
    seen: set[str] = set()

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not re.match(r"^https?://", href, flags=re.IGNORECASE):
            continue
        if href in seen:
            continue

        label = " ".join(anchor.get_text(" ", strip=True).split())
        if not label:
            img = anchor.find("img", alt=True)
            if img is not None:
                label = " ".join(str(img["alt"]).split())
        if not label:
            continue

        seen.add(href)
        links.append((label, href))

    return links


def extract_unsubscribe_link(msg: email.message.EmailMessage, raw_html: str = "") -> str:
    """提取邮件中的一键退订链接 (支持 RFC 2369 List-Unsubscribe 头部以及正文 HTML 链接)"""
    list_unsub = str(msg.get("List-Unsubscribe", ""))
    if list_unsub:
        urls = re.findall(r"<https?://[^>]+>", list_unsub)
        if urls:
            return urls[0].strip("<>")

    if raw_html:
        soup = BeautifulSoup(raw_html, "html.parser")
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            text = a.get_text().lower()
            href_lower = href.lower()
            if any(
                kw in text or kw in href_lower
                for kw in ["退订", "unsubscribe", "opt-out", "optout", "取消订阅"]
            ):
                return href

        direct_urls = re.findall(
            r'https?://[^\s"\'<>]+(?:unsubscribe|unsub|optout)[^\s"\'<>]*',
            raw_html,
            flags=re.IGNORECASE,
        )
        if direct_urls:
            return direct_urls[0]

    return ""


def parse_email_message(
    raw_bytes: bytes,
    internal_date: Any | None = None,
) -> dict[str, Any]:
    """基于 modern email policy 与 BeautifulSoup 解析原始邮件报文，返回结构化字典

    收件时间确认策略（官方标准规范，完全不依赖发件人可篡改的 Date 标头）：
    1. 优先采用 IMAP RFC 3501 原生 INTERNALDATE（由 imapclient 自动解析为 datetime）
    2. 报文层采用 RFC 5322 最顶层 Received: 标头（最终收件网关盖戳时间戳）
    3. 极端情况下降级尝试发件人 Date: 标头
    4. 全部缺失时降级为当前北京时间，并显式标记 date_parsed = False
    """
    msg = email.message_from_bytes(raw_bytes, policy=policy.default)

    subject = str(msg["Subject"] or "无主题")
    from_addr = str(msg["From"] or "未知发件人")
    to_addr = str(msg["To"] or "")

    date_val = None
    date_parsed = False
    raw_date_str = ""

    # 1. 优先使用 IMAP 原生 INTERNALDATE
    if internal_date is not None:
        try:
            date_val = parse_bjt_datetime(internal_date)
            date_parsed = True
            raw_date_str = str(internal_date)
        except Exception:
            date_val = None

    # 2. 报文层使用最顶层 Received: 标头末尾的接收时间戳 (RFC 5322)
    if date_val is None:
        received_headers = msg.get_all("Received") or []
        for recv_h in received_headers:
            recv_str = str(recv_h).strip()
            if ";" in recv_str:
                time_part = recv_str.split(";")[-1].strip()
                try:
                    date_val = parse_bjt_datetime(time_part)
                    date_parsed = True
                    raw_date_str = time_part
                    break
                except Exception:
                    continue

    # 3. 降级使用发件人 Date: 标头
    if date_val is None:
        raw_date = msg.get("Date")
        raw_date_str = str(raw_date or "").strip()
        if raw_date_str:
            try:
                date_val = parse_bjt_datetime(raw_date_str)
                date_parsed = True
            except Exception:
                date_val = None

    # 4. 全部失败，安全兜底为当前时间并标记未成功解析
    if date_val is None:
        date_val = get_now_bjt()
        date_parsed = False
    message_id = str(msg["Message-ID"] or "").strip()

    body_text = ""
    raw_html = ""

    body_part = msg.get_body(preferencelist=("plain",))
    if body_part:
        try:
            body_text = body_part.get_content()
        except Exception:
            body_text = ""

    html_part = msg.get_body(preferencelist=("html",))
    if html_part:
        try:
            raw_html = html_part.get_content()
        except Exception:
            raw_html = ""

    # 单体非 multipart 邮件降级兼容
    if not body_text and not raw_html:
        main_type = msg.get_content_type()
        try:
            content = msg.get_content()
            if main_type == "text/html":
                raw_html = content
            elif main_type == "text/plain":
                body_text = content
        except Exception:
            pass

    if not body_text.strip() and raw_html:
        body_text = _html_to_markdown(raw_html)
    elif body_text.strip() and raw_html:
        missing_links = [
            (label, href)
            for label, href in _extract_html_links(raw_html)
            if href not in body_text
        ][:_MAX_SUPPLEMENTAL_HTML_LINKS]
        if missing_links:
            link_lines = [
                f"- [{label}]({href})" if label and label != href else f"- {href}"
                for label, href in missing_links
            ]
            body_text = body_text.rstrip() + "\n\n[HTML 补充链接]\n" + "\n".join(link_lines)

    attachments: list[dict[str, Any]] = []
    for idx, att in enumerate(msg.iter_attachments()):
        fname = att.get_filename() or "untitled"
        payload = att.get_payload(decode=True) or b""
        attachments.append({
            "index": idx,
            "filename": fname,
            "content_type": att.get_content_type(),
            "size_bytes": len(payload),
        })

    unsub_link = extract_unsubscribe_link(msg, raw_html)

    return {
        "subject": subject,
        "from_addr": from_addr,
        "to_addr": to_addr,
        "date": date_val,
        "raw_date": raw_date_str,
        "date_parsed": date_parsed,
        "message_id": message_id,
        "body": body_text,
        "raw_html": raw_html,
        "attachments": attachments,
        "unsubscribe_link": unsub_link,
    }


def _decode_text_bytes(payload: bytes, preferred_charset: str | None = None) -> str:
    """按声明编码、UTF-8、GB18030 依次解码纯文本附件，最终回退为替换非法字节。"""
    candidates: list[str] = []
    if preferred_charset:
        candidates.append(preferred_charset)
    for enc in ("utf-8", "gb18030"):
        if enc not in candidates:
            candidates.append(enc)

    for enc in candidates:
        try:
            return payload.decode(enc)
        except Exception:
            continue
    return payload.decode("utf-8", errors="replace")


def extract_attachment_text(
    raw_bytes: bytes,
    filename: str,
    max_length: int = 4000,
    max_bytes: int = _MAX_ATTACHMENT_BYTES,
    attachment_index: int | None = None,
) -> dict[str, Any]:
    """从原始 RFC822 邮件报文中按需提取指定 PDF 或文本类附件的正文内容。

    说明：max_bytes 用于限制解析阶段的内存与 CPU 开销（发生在整封邮件 BODY.PEEK[] 下载与附件解码之后），
    PDF 解析会在累计文本超过 max_length 时提前终止后续页面提取。
    """
    target = (filename or "").strip()
    if not target:
        return {"status": "error", "filename": filename, "message": "附件文件名不能为空"}

    msg = email.message_from_bytes(raw_bytes, policy=policy.default)
    message_id = str(msg["Message-ID"] or "").strip()
    available: list[tuple[int, str, Any]] = []
    for idx, att in enumerate(msg.iter_attachments()):
        fname = att.get_filename() or "untitled"
        available.append((idx, fname, att))

    matched_idx: int | None = None
    matched_name: str | None = None
    matched_att: Any = None

    if attachment_index is not None:
        if 0 <= attachment_index < len(available):
            idx, fname, att = available[attachment_index]
            if fname.lower() == target.lower():
                matched_idx, matched_name, matched_att = idx, fname, att
            else:
                return {
                    "status": "not_found",
                    "filename": target,
                    "attachment_index": attachment_index,
                    "message_id": message_id,
                    "available_attachments": [{"index": i, "filename": fn} for i, fn, _ in available],
                    "message": f"索引 {attachment_index} 对应的附件为 '{fname}'，与请求文件名 '{target}' 不一致",
                }
        else:
            return {
                "status": "not_found",
                "filename": target,
                "attachment_index": attachment_index,
                "message_id": message_id,
                "available_attachments": [{"index": i, "filename": fn} for i, fn, _ in available],
                "message": f"附件索引 {attachment_index} 越界（共 {len(available)} 个附件）",
            }
    else:
        matches = [(i, fn, att) for i, fn, att in available if fn == target]
        if not matches:
            target_lower = target.lower()
            matches = [(i, fn, att) for i, fn, att in available if fn.lower() == target_lower]

        if len(matches) > 1:
            return {
                "status": "ambiguous",
                "filename": target,
                "message_id": message_id,
                "matches": [
                    {
                        "index": i,
                        "filename": fn,
                        "content_type": (att.get_content_type() or "").lower(),
                        "size_bytes": len(att.get_payload(decode=True) or b""),
                    }
                    for i, fn, att in matches
                ],
                "message": f"存在 {len(matches)} 个同名附件 '{target}'，请传入 attachment_index 指定具体附件",
            }
        if len(matches) == 1:
            matched_idx, matched_name, matched_att = matches[0]

    if matched_att is None or matched_name is None or matched_idx is None:
        return {
            "status": "not_found",
            "filename": target,
            "message_id": message_id,
            "available_attachments": [{"index": i, "filename": fn} for i, fn, _ in available],
            "message": f"未找到名为 '{target}' 的附件",
        }

    payload = matched_att.get_payload(decode=True) or b""
    content_type = (matched_att.get_content_type() or "").lower()
    size_bytes = len(payload)

    if size_bytes > max_bytes:
        return {
            "status": "error",
            "code": "attachment_too_large",
            "filename": matched_name,
            "attachment_index": matched_idx,
            "message_id": message_id,
            "content_type": content_type,
            "size_bytes": size_bytes,
            "message": f"附件大小 {size_bytes} 字节超过安全上限 {max_bytes} 字节，已拒绝解析",
        }

    limit = max_length if max_length > 0 else 4000
    ext = os.path.splitext(matched_name)[1].lower()
    page_count: int | None = None
    extracted_pages: int | None = None
    stopped_early = False
    note = ""

    if content_type == "application/pdf" or ext == ".pdf":
        try:
            reader = PdfReader(io.BytesIO(payload))
            if reader.is_encrypted:
                try:
                    decrypt_result = reader.decrypt("")
                except Exception:
                    decrypt_result = 0
                if not decrypt_result:
                    return {
                        "status": "error",
                        "code": "pdf_encrypted",
                        "filename": matched_name,
                        "attachment_index": matched_idx,
                        "message_id": message_id,
                        "content_type": content_type,
                        "size_bytes": size_bytes,
                        "message": "PDF 附件已加密，无法提取文本",
                    }
            page_count = len(reader.pages)
            extracted_pages = 0
            pages_text: list[str] = []
            accumulated_len = 0
            for idx, page in enumerate(reader.pages, start=1):
                page_txt = (page.extract_text() or "").strip()
                extracted_pages = idx
                if page_txt:
                    chunk = f"[第 {idx} 页]\n{page_txt}"
                    pages_text.append(chunk)
                    accumulated_len += len(chunk) + (2 if len(pages_text) > 1 else 0)
                    if accumulated_len > limit:
                        stopped_early = idx < page_count
                        break
            extracted = "\n\n".join(pages_text)
            if not extracted:
                note = "PDF 未提取到可选中文本，可能为纯图片扫描件"
        except Exception as exc:
            return {
                "status": "error",
                "code": "pdf_parse_error",
                "filename": matched_name,
                "attachment_index": matched_idx,
                "message_id": message_id,
                "content_type": content_type,
                "size_bytes": size_bytes,
                "message": f"PDF 解析失败: {exc}",
            }
    elif content_type.startswith("text/") or content_type in _TEXT_ATTACHMENT_TYPES or ext in _TEXT_ATTACHMENT_EXTS:
        decoded = _decode_text_bytes(payload, matched_att.get_content_charset())
        extracted = _html_to_markdown(decoded) if (content_type == "text/html" or ext in {".html", ".htm"}) else decoded.strip()
    else:
        return {
            "status": "unsupported",
            "filename": matched_name,
            "attachment_index": matched_idx,
            "message_id": message_id,
            "content_type": content_type,
            "size_bytes": size_bytes,
            "message": f"暂不支持解析此类型附件 ({content_type})，仅支持 PDF 与纯文本类附件",
        }

    total_length = len(extracted)
    truncated = total_length > limit or stopped_early
    if truncated:
        if stopped_early and page_count is not None and extracted_pages is not None:
            suffix = f"\n\n[附件正文已截断：已解析前 {extracted_pages}/{page_count} 页，可增大 max_length 继续读取]"
        else:
            suffix = f"\n\n[附件正文已截断，总长度 {total_length} 字符]"
        content = extracted[:limit] + suffix
    else:
        content = extracted

    result: dict[str, Any] = {
        "status": "success",
        "filename": matched_name,
        "attachment_index": matched_idx,
        "message_id": message_id,
        "content_type": content_type,
        "size_bytes": size_bytes,
        "content": content,
        "total_length": total_length,
        "total_length_is_exact": not stopped_early,
        "truncated": truncated,
    }
    if page_count is not None:
        result["page_count"] = page_count
    if extracted_pages is not None:
        result["extracted_pages"] = extracted_pages
    if note:
        result["note"] = note
    return result
