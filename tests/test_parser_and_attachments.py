import io
import json
import unittest
from email.message import EmailMessage
from unittest.mock import MagicMock, patch

from pypdf import PdfWriter

from inbox_agent.classifier import classify_history_email
from inbox_agent.imap.models import Email
from inbox_agent.imap.parser import extract_attachment_text, parse_email_message
from inbox_agent.imap.repo import MessageRepo
from inbox_agent.tools import AGENT_TOOLS, ToolContext, execute_tool


def _make_minimal_pdf_bytes(text: str, pages: list[str] | None = None) -> bytes:
    """构造仅包含纯 ASCII 文本流的最小合法单页或多页 PDF 1.4 字节串，供 pypdf 真实解析测试。"""
    page_texts = pages if pages is not None else [text]
    page_count = len(page_texts)

    # 对象编号：1=Catalog, 2=Pages, 3=Font, 然后每页占用 (PageObj, StreamObj) 两个对象
    kids_refs = " ".join(f"{4 + i * 2} 0 R" for i in range(page_count))
    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        f"2 0 obj\n<< /Type /Pages /Kids [{kids_refs}] /Count {page_count} >>\nendobj\n".encode("ascii"),
        b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    for i, ptxt in enumerate(page_texts):
        page_obj_id = 4 + i * 2
        stream_obj_id = 5 + i * 2
        escaped = ptxt.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("ascii")
        objects.append(
            (
                f"{page_obj_id} 0 obj\n"
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {stream_obj_id} 0 R >>\n"
                f"endobj\n"
            ).encode("ascii")
        )
        objects.append(
            f"{stream_obj_id} 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream\nendobj\n"
        )

    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(buf.tell())
        buf.write(obj)

    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return buf.getvalue()


def _make_encrypted_pdf_bytes() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt("secret-password")
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_email_with_attachments(
    *,
    subject: str = "行程单通知",
    body_text: str = "详见附件行程单。",
    attachments: list[tuple[str, str, str, bytes]] | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = "airline@example.com"
    msg["To"] = "user@example.com"
    msg["Message-ID"] = "<att-test-1@example.com>"
    msg["Date"] = "Wed, 24 Dec 2026 09:00:00 +0800"
    msg.set_content(body_text)
    for maintype, subtype, filename, data in attachments or []:
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    return msg.as_bytes()


class TestHtmlLinkPreservation(unittest.TestCase):
    def test_pure_html_email_preserves_links_and_strips_script_style(self):
        msg = EmailMessage()
        msg["Subject"] = "线上笔试邀请"
        msg["From"] = "hr@example.com"
        msg["To"] = "user@example.com"
        msg["Message-ID"] = "<html-only@example.com>"
        msg["Date"] = "Wed, 24 Dec 2026 09:00:00 +0800"
        msg.set_content(
            """
            <html>
              <head><style>.hidden{display:none}</style><script>alert(1)</script></head>
              <body>
                <p>请点击下方按钮进入笔试：</p>
                <p><a href="https://exam.example.com/start?id=42">进入在线测评</a></p>
                <p><a href="https://confirm.example.com/ok"><img alt="确认参加" src="https://cdn.example.com/btn.png" /></a></p>
                <p><a href="https://track.example.com/pixel"><img width="1" height="1" src="https://cdn.example.com/p.gif" /></a></p>
                <img src="https://cdn.example.com/banner.png" alt="banner" />
              </body>
            </html>
            """,
            subtype="html",
        )

        parsed = parse_email_message(msg.as_bytes())
        self.assertIn("进入在线测评", parsed["body"])
        self.assertIn("https://exam.example.com/start?id=42", parsed["body"])
        self.assertIn("确认参加", parsed["body"])
        self.assertIn("https://confirm.example.com/ok", parsed["body"])
        self.assertNotIn("track.example.com", parsed["body"])
        self.assertNotIn("alert(1)", parsed["body"])
        self.assertNotIn("banner.png", parsed["body"])

    def test_multipart_appends_only_missing_html_links(self):
        msg = EmailMessage()
        msg["Subject"] = "视频面试确认"
        msg["From"] = "hr@example.com"
        msg["To"] = "user@example.com"
        msg["Message-ID"] = "<multipart-links@example.com>"
        msg["Date"] = "Wed, 24 Dec 2026 09:00:00 +0800"
        msg.set_content("请查看官网 https://corp.example.com 并准时参会。")
        msg.add_alternative(
            """
            <html><body>
              <p>请查看<a href="https://corp.example.com">官网</a></p>
              <p><a href="https://meeting.example.com/room/888">加入腾讯会议</a></p>
              <p><a href="https://meeting.example.com/room/888">重复链接</a></p>
              <p><a href="https://confirm.example.com/ok"><img alt="确认参加" src="btn.png"/></a></p>
              <p><a href="https://track.example.com/pixel"><img width="1" height="1" src="p.gif"/></a></p>
              <p><a href="mailto:hr@example.com">联系HR</a></p>
            </body></html>
            """,
            subtype="html",
        )

        parsed = parse_email_message(msg.as_bytes())
        body = parsed["body"]
        self.assertIn("[HTML 补充链接]", body)
        self.assertIn("[加入腾讯会议](https://meeting.example.com/room/888)", body)
        self.assertIn("[确认参加](https://confirm.example.com/ok)", body)
        # 已有链接、纯追踪空链接、mailto 均不重复追加
        self.assertEqual(body.count("https://corp.example.com"), 1)
        self.assertEqual(body.count("https://meeting.example.com/room/888"), 1)
        self.assertNotIn("track.example.com", body)
        self.assertNotIn("mailto:hr@example.com", body)

    def test_whitespace_only_plain_part_falls_back_to_html_markdown(self):
        msg = EmailMessage()
        msg["Subject"] = "空白纯文本回退测试"
        msg["From"] = "notify@example.com"
        msg["To"] = "user@example.com"
        msg["Message-ID"] = "<blank-plain@example.com>"
        msg.set_content("   \n\t  ")
        msg.add_alternative(
            '<p>重要通知：<a href="https://portal.example.com/task">立即办理</a></p>',
            subtype="html",
        )

        parsed = parse_email_message(msg.as_bytes())
        self.assertIn("立即办理", parsed["body"])
        self.assertIn("https://portal.example.com/task", parsed["body"])


class TestAttachmentExtraction(unittest.TestCase):
    def test_extract_pdf_attachment_and_truncation(self):
        pdf_bytes = _make_minimal_pdf_bytes("Flight CX101 HKG to SYD 2026-12-25 21:30")
        raw = _make_email_with_attachments(
            attachments=[("application", "pdf", "itinerary.pdf", pdf_bytes)]
        )

        res = extract_attachment_text(raw, "itinerary.pdf", max_length=4000)
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["page_count"], 1)
        self.assertFalse(res["truncated"])
        self.assertIn("Flight CX101", res["content"])

        # 截断边界测试 + 大小写不敏感匹配
        short_res = extract_attachment_text(raw, "ITINERARY.PDF", max_length=20)
        self.assertEqual(short_res["status"], "success")
        self.assertTrue(short_res["truncated"])
        self.assertIn("附件正文已截断", short_res["content"])

    def test_extract_encrypted_and_corrupted_pdf_return_graceful_error(self):
        enc_raw = _make_email_with_attachments(
            attachments=[("application", "pdf", "locked.pdf", _make_encrypted_pdf_bytes())]
        )
        enc_res = extract_attachment_text(enc_raw, "locked.pdf")
        self.assertEqual(enc_res["status"], "error")
        self.assertEqual(enc_res["error_code"], "pdf_encrypted")

        bad_raw = _make_email_with_attachments(
            attachments=[("application", "pdf", "broken.pdf", b"%PDF-1.4 corrupted garbage")]
        )
        bad_res = extract_attachment_text(bad_raw, "broken.pdf")
        self.assertEqual(bad_res["status"], "error")
        self.assertEqual(bad_res["error_code"], "pdf_parse_error")

    def test_extract_text_ics_unsupported_not_found_and_oversized(self):
        ics_bytes = "BEGIN:VCALENDAR\nSUMMARY:面试复试\nDTSTART:20261226T093000\nEND:VCALENDAR".encode()
        gbk_bytes = "通知：请携带身份证原件。".encode("gb18030")
        raw = _make_email_with_attachments(
            attachments=[
                ("text", "calendar", "invite.ics", ics_bytes),
                ("text", "plain", "notice.txt", gbk_bytes),
                ("image", "png", "qrcode.png", b"\x89PNG\r\n\x1a\nfake"),
            ]
        )

        ics_res = extract_attachment_text(raw, "invite.ics")
        self.assertEqual(ics_res["status"], "success")
        self.assertIn("面试复试", ics_res["content"])

        gbk_res = extract_attachment_text(raw, "notice.txt")
        self.assertEqual(gbk_res["status"], "success")
        self.assertIn("身份证原件", gbk_res["content"])

        img_res = extract_attachment_text(raw, "qrcode.png")
        self.assertEqual(img_res["status"], "unsupported")

        missing_res = extract_attachment_text(raw, "nonexistent.pdf")
        self.assertEqual(missing_res["status"], "not_found")
        self.assertEqual(missing_res["message_id"], "<att-test-1@example.com>")
        self.assertTrue(any(item["filename"] == "invite.ics" for item in missing_res["available_attachments"]))

        oversized_res = extract_attachment_text(raw, "invite.ics", max_bytes=10)
        self.assertEqual(oversized_res["status"], "error")
        self.assertEqual(oversized_res["error_code"], "attachment_too_large")

    def test_duplicate_attachment_filenames_require_index_disambiguation(self):
        raw = _make_email_with_attachments(
            attachments=[
                ("text", "plain", "notice.txt", "第一份附件内容".encode()),
                ("text", "plain", "notice.txt", "第二份附件内容".encode()),
            ]
        )
        parsed = parse_email_message(raw)
        self.assertEqual([a["index"] for a in parsed["attachments"]], [0, 1])

        ambiguous_res = extract_attachment_text(raw, "notice.txt")
        self.assertEqual(ambiguous_res["status"], "ambiguous")
        self.assertEqual(ambiguous_res["message_id"], "<att-test-1@example.com>")
        self.assertEqual([m["index"] for m in ambiguous_res["matches"]], [0, 1])

        second_res = extract_attachment_text(raw, "notice.txt", attachment_index=1)
        self.assertEqual(second_res["status"], "success")
        self.assertEqual(second_res["attachment_index"], 1)
        self.assertEqual(second_res["content"], "第二份附件内容")

        mismatch_res = extract_attachment_text(raw, "other.txt", attachment_index=1)
        self.assertEqual(mismatch_res["status"], "not_found")

    def test_multipage_pdf_stops_early_once_max_length_exceeded(self):
        pdf_bytes = _make_minimal_pdf_bytes(
            "",
            pages=[
                "Page One Flight CX101 HKG to SYD 2026-12-25",
                "Page Two Hotel Check-in Sydney 2026-12-26",
                "Page Three Return Flight CX102 2027-01-03",
            ],
        )
        raw = _make_email_with_attachments(
            attachments=[("application", "pdf", "multi.pdf", pdf_bytes)]
        )
        res = extract_attachment_text(raw, "multi.pdf", max_length=25)
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["page_count"], 3)
        self.assertEqual(res["extracted_pages"], 1)
        self.assertFalse(res["total_length_is_exact"])
        self.assertTrue(res["truncated"])
        self.assertIn("已解析前 1/3 页", res["content"])
        self.assertNotIn("Page Two", res["content"])


class TestRepoAndToolAttachmentReading(unittest.TestCase):
    def test_repo_read_email_attachment_uses_body_peek(self):
        pdf_bytes = _make_minimal_pdf_bytes("Invoice Total 999 USD Due 2026-12-30")
        raw = _make_email_with_attachments(
            attachments=[("application", "pdf", "invoice.pdf", pdf_bytes)]
        )

        mock_client = MagicMock()
        mock_client.fetch.return_value = {42: {b"BODY[]": raw}}
        mock_conn = MagicMock()
        mock_conn.client = mock_client
        mock_conn.is_connected.return_value = True
        mock_conn.folder_uidvalidity = {"INBOX": 100}

        repo = MessageRepo(mock_conn)
        result = repo.read_email_attachment(email_uid=42, filename="invoice.pdf", code="inbox")

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["uid"], 42)
        self.assertEqual(result["code"], "inbox")
        self.assertEqual(result["folder"], "INBOX")
        self.assertEqual(result["message_id"], "<att-test-1@example.com>")
        self.assertIn("Invoice Total 999 USD", result["content"])
        mock_client.fetch.assert_called_once_with([42], [b"BODY.PEEK[]"])

    def test_repo_read_email_attachment_error_preserves_folder_code(self):
        raw = _make_email_with_attachments(
            attachments=[("application", "pdf", "locked.pdf", _make_encrypted_pdf_bytes())]
        )
        mock_client = MagicMock()
        mock_client.fetch.return_value = {77: {b"BODY[]": raw}}
        mock_conn = MagicMock()
        mock_conn.client = mock_client
        mock_conn.is_connected.return_value = True
        mock_conn.folder_uidvalidity = {"INBOX": 100}

        repo = MessageRepo(mock_conn)
        result = repo.read_email_attachment(email_uid=77, filename="locked.pdf", code="inbox")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["code"], "inbox")
        self.assertEqual(result["error_code"], "pdf_encrypted")

    def test_tool_read_email_attachment_registered_and_does_not_unlock_full_read(self):
        tool_names = [t["function"]["name"] for t in AGENT_TOOLS]
        self.assertIn("read_email_attachment", tool_names)

        email_obj = Email(
            uid=10,
            message_id="<m10@example.com>",
            subject="行程单",
            from_addr="airline@example.com",
            to_addr="me@example.com",
            date="2026-12-24T09:00:00+08:00",
            snippet="详见附件行程单。",
            body="详见附件行程单。",
        )
        repo = MagicMock()
        repo.read_email_attachment.return_value = {
            "status": "success",
            "uid": 10,
            "code": "inbox",
            "folder": "INBOX",
            "filename": "ticket.pdf",
            "content": "Flight CX101",
            "total_length": 12,
            "truncated": False,
        }
        ctx = ToolContext(
            connection=MagicMock(),
            repo=repo,
            label_service=MagicMock(),
            flag_service=MagicMock(),
            draft_service=MagicMock(),
            memory=MagicMock(),
            current_code="inbox",
            current_emails=[email_obj],
        )

        att_res = execute_tool(
            "read_email_attachment",
            {"email_uid": 10, "filename": "ticket.pdf"},
            ctx,
        )
        self.assertEqual(att_res["status"], "success")
        self.assertEqual(ctx.fully_read_emails, {})

        # 仅读附件不等于已完整阅读邮件正文，分流仍应被前置门禁拦截
        route_res = execute_tool(
            "route_emails",
            {"emails": [{"email_uid": 10, "tldr": "行程通知"}], "destination": "inbox"},
            ctx,
        )
        self.assertEqual(route_res["status"], "error")
        self.assertEqual(route_res["code"], "email_read_required")


class TestClassifierNonStringDateNormalization(unittest.TestCase):
    @patch("inbox_agent.classifier.OpenAI")
    def test_boolean_and_int_date_fields_normalized_to_empty_string(self, mock_openai_cls):
        fake_resp = MagicMock()
        fake_resp.choices = [
            MagicMock(
                message=MagicMock(
                    content=json.dumps(
                        {
                            "action": "archive_general",
                            "tldr": "普通历史通知",
                            "start_date": False,
                            "end_date": 20261224,
                            "start_time": None,
                            "end_time": " 14:30 ",
                            "advance_days": 0,
                            "action_items": [],
                            "reason": "已过期",
                        },
                        ensure_ascii=False,
                    )
                )
            )
        ]
        mock_client = MagicMock()
        mock_client.chat.completions.create.return_value = fake_resp
        mock_openai_cls.return_value = mock_client

        email_obj = Email(
            uid=99,
            message_id="<hist-99@example.com>",
            subject="测试主题",
            from_addr="sender@example.com",
            to_addr="me@example.com",
            date="2026-12-20T09:00:00+08:00",
            snippet="正文内容",
            body="正文内容",
        )
        result = classify_history_email(email=email_obj, api_key="test-key")
        self.assertEqual(result["start_date"], "")
        self.assertEqual(result["end_date"], "")
        self.assertEqual(result["start_time"], "")
        self.assertEqual(result["end_time"], "14:30")


if __name__ == "__main__":
    unittest.main()
