"""MessageRepo IMAP 正确性与批量拉取性能回归测试。"""

import unittest
from email.message import EmailMessage
from unittest.mock import MagicMock, patch

from inbox_agent.imap.connection import ImapConnection
from inbox_agent.imap.repo import MessageRepo
from utils.timezone import parse_bjt_datetime


def _raw_email(subject: str, message_id: str, body: str = "测试正文内容", sender: str = "alice@example.com") -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "me@example.com"
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    msg.set_content(body)
    return msg.as_bytes()


class TestMessageRepoImapCorrectnessAndBatching(unittest.TestCase):
    def setUp(self):
        self.mock_conn = MagicMock(spec=ImapConnection)
        self.mock_client = MagicMock()
        self.mock_conn.client = self.mock_client
        self.repo = MessageRepo(connection=self.mock_conn)

    def test_fetch_emails_uses_body_peek_and_batches_requests(self):
        """验证 fetch_emails 批量预检 Message-ID、批量 BODY.PEEK[] 拉正文，不触发 N+1 且不传 RFC822"""
        self.mock_client.search.return_value = [101, 102, 103]
        dt = parse_bjt_datetime("2026-12-23 10:00:00")

        def fake_fetch(uids, fields):
            # 严禁使用会触发自动标已读的 b"RFC822"
            self.assertNotIn(b"RFC822", fields)
            if fields == [b"BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"]:
                return {
                    103: {b"BODY[HEADER.FIELDS (MESSAGE-ID)]": b"Message-ID: <m-103>\r\n\r\n"},
                    102: {b"BODY[HEADER.FIELDS (MESSAGE-ID)]": b"Message-ID: <m-102>\r\n\r\n"},
                    101: {b"BODY[HEADER.FIELDS (MESSAGE-ID)]": b"Message-ID: <m-101>\r\n\r\n"},
                }
            self.assertIn(b"BODY.PEEK[]", fields)
            return {
                103: {
                    b"BODY[]": _raw_email("新邮件103", "<m-103>", body="103正文"),
                    b"INTERNALDATE": dt,
                    b"X-GM-LABELS": (b"\\Inbox",),
                },
                101: {
                    b"BODY[]": _raw_email("新邮件101", "<m-101>", body="101正文"),
                    b"INTERNALDATE": dt,
                    b"X-GM-LABELS": (b"\\Inbox",),
                },
            }

        self.mock_client.fetch.side_effect = fake_fetch

        emails = self.repo.fetch_emails(
            code="inbox",
            criteria=["ALL"],
            limit=10,
            is_processed_func=lambda mid: mid == "<m-102>",
        )

        # 仅发生 2 次 fetch：1 次批量 Header 预检 + 1 次批量正文拉取
        self.assertEqual(self.mock_client.fetch.call_count, 2)
        self.assertEqual([e.uid for e in emails], [103, 101])
        self.assertEqual([e.message_id for e in emails], ["<m-103>", "<m-101>"])

    def test_read_email_content_hits_folder_scoped_cache_and_isolates_other_folders(self):
        """验证同目录同 UID 命中内存缓存并保留截断语义，跨目录同 UID 走 BODY.PEEK[] 不串台"""
        dt = parse_bjt_datetime("2026-12-23 10:00:00")
        long_body = "A" * 5000
        self.mock_client.search.return_value = [101]
        self.mock_client.fetch.return_value = {
            101: {
                b"BODY[]": _raw_email("收件箱邮件", "<inbox-101>", body=long_body),
                b"INTERNALDATE": dt,
                b"X-GM-LABELS": (b"\\Inbox",),
            }
        }

        fetched = self.repo.fetch_emails(code="inbox", criteria=["ALL"], limit=5)
        self.assertEqual(len(fetched), 1)
        self.mock_client.fetch.reset_mock()

        # 1. 同目录命中缓存：零网络请求，截断逻辑正常
        short_res = self.repo.read_email_content(email_uid=101, code="inbox", max_length=100)
        self.mock_client.fetch.assert_not_called()
        self.assertTrue(short_res["truncated"])
        self.assertEqual(short_res["message_id"], "<inbox-101>")

        full_res = self.repo.read_email_content(email_uid=101, code="inbox", max_length=10000)
        self.mock_client.fetch.assert_not_called()
        self.assertFalse(full_res["truncated"])
        self.assertEqual(full_res["body"].strip(), long_body)

        # 2. 跨目录相同 UID 绝不命中 inbox 缓存，必须通过 BODY.PEEK[] 实时拉取
        self.mock_client.fetch.return_value = {
            101: {
                b"BODY[]": _raw_email("垃圾箱邮件", "<spam-101>", body="垃圾箱正文"),
                b"INTERNALDATE": dt,
            }
        }
        spam_res = self.repo.read_email_content(email_uid=101, code="spam", max_length=4000)
        self.mock_client.fetch.assert_called_once_with([101], [b"BODY.PEEK[]", b"INTERNALDATE"])
        self.assertEqual(spam_res["message_id"], "<spam-101>")
        self.assertIn("垃圾箱正文", spam_res["body"])

    def test_search_emails_combines_query_unread_and_sender_in_gmail_search(self):
        """验证 search_emails 在有 query 时同样把 unread_only 和 sender 合并进 gmail_search，且批量 BODY.PEEK[]"""
        dt = parse_bjt_datetime("2026-12-23 11:00:00")
        self.mock_client.gmail_search.return_value = [201, 202]
        self.mock_client.fetch.return_value = {
            202: {
                b"BODY[]": _raw_email("面试安排", "<m-202>", body="周三下午面试"),
                b"INTERNALDATE": dt,
                b"X-GM-LABELS": (b"\\Inbox",),
            },
            201: {
                b"BODY[]": _raw_email("面试确认", "<m-201>", body="确认参加"),
                b"INTERNALDATE": dt,
                b"X-GM-LABELS": (b"\\Inbox",),
            },
        }

        results = self.repo.search_emails(
            query="面试",
            code="inbox",
            unread_only=True,
            sender="hr@company.com",
            limit=5,
        )

        self.mock_client.gmail_search.assert_called_once_with("is:unread from:hr@company.com (面试)")
        self.mock_client.search.assert_not_called()
        self.mock_client.fetch.assert_called_once_with([202, 201], [b"BODY.PEEK[]", b"INTERNALDATE", b"X-GM-LABELS"])
        self.assertEqual([e.uid for e in results], [202, 201])

    def test_search_emails_groups_complex_or_query_with_filters(self):
        """验证含 OR 的复杂 query 在与 unread_only/sender 组合时被括号包裹，避免优先级逃逸"""
        self.mock_client.gmail_search.return_value = []
        self.repo.search_emails(
            query="offer OR interview",
            unread_only=True,
            sender="hr@company.com",
        )
        self.mock_client.gmail_search.assert_called_once_with(
            "is:unread from:hr@company.com (offer OR interview)"
        )

    def test_search_emails_does_not_fallback_when_gmail_search_returns_empty(self):
        """验证 gmail_search 正常返回空列表时不错误回退到宽泛标准搜索"""
        self.mock_client.gmail_search.return_value = []
        results = self.repo.search_emails(query="不存在关键词", unread_only=True, sender="a@b.com")
        self.assertEqual(results, [])
        self.mock_client.gmail_search.assert_called_once_with("is:unread from:a@b.com (不存在关键词)")
        self.mock_client.search.assert_not_called()

    def test_search_emails_fallbacks_to_imap_search_when_gmail_search_raises(self):
        """验证非 Gmail 服务端不支持 gmail_search 时正确回退标准 IMAP 组合条件"""
        self.mock_client.gmail_search.side_effect = RuntimeError("X-GM-RAW unsupported")
        self.mock_client.search.return_value = []

        results = self.repo.search_emails(query="invoice", unread_only=True, sender="billing@cloud.com")
        self.assertEqual(results, [])
        self.mock_client.search.assert_called_once_with([
            b"UNSEEN",
            b"FROM",
            b"billing@cloud.com",
            b"TEXT",
            b"invoice",
        ])

    def test_cache_invalidation_on_moved_uid_uidvalidity_and_reconnect(self):
        """验证移出 2 号邮件仅失效 2 号缓存（1/3 仍命中），UIDVALIDITY 变化与重连自动清空缓存"""
        dt = parse_bjt_datetime("2026-12-23 10:00:00")
        self.mock_conn.folder_uidvalidity = {"INBOX": 1001}
        self.mock_client.search.return_value = [1, 2, 3]
        self.mock_client.fetch.return_value = {
            uid: {
                b"BODY[]": _raw_email(f"邮件{uid}", f"<m-{uid}>", body=f"正文{uid}"),
                b"INTERNALDATE": dt,
                b"X-GM-LABELS": (b"\\Inbox",),
            }
            for uid in (1, 2, 3)
        }

        self.repo.fetch_emails(code="inbox", criteria=["ALL"], limit=10)
        self.mock_client.fetch.reset_mock()

        # 1. 仅失效 2 号 UID：1 和 3 仍走缓存，2 重新走 IMAP 且未找到时抛 KeyError
        self.repo.invalidate_cache(folder="INBOX", uids=[2])
        self.assertEqual(self.repo.read_email_content(1, code="inbox")["message_id"], "<m-1>")
        self.assertEqual(self.repo.read_email_content(3, code="inbox")["message_id"], "<m-3>")
        self.mock_client.fetch.assert_not_called()

        self.mock_client.fetch.return_value = {}
        with self.assertRaises(KeyError):
            self.repo.read_email_content(2, code="inbox")
        self.mock_client.fetch.assert_called_once_with([2], [b"BODY.PEEK[]", b"INTERNALDATE"])
        self.mock_client.fetch.reset_mock()

        # 2. UIDVALIDITY 变化：自动清空该目录缓存
        self.mock_conn.folder_uidvalidity["INBOX"] = 2002
        self.mock_client.fetch.return_value = {
            1: {b"BODY[]": _raw_email("新邮件1", "<new-1>", body="新正文"), b"INTERNALDATE": dt}
        }
        res = self.repo.read_email_content(1, code="inbox")
        self.mock_client.fetch.assert_called_once_with([1], [b"BODY.PEEK[]", b"INTERNALDATE"])
        self.assertEqual(res["message_id"], "<new-1>")

        # 3. 底层连接 client 对象重建：自动清空全量缓存
        self.repo._email_cache[("INBOX", 3)] = self.repo._email_cache.get(("INBOX", 3)) or MagicMock()
        new_client = MagicMock()
        new_client.fetch.return_value = {
            3: {b"BODY[]": _raw_email("重连邮件3", "<reconn-3>", body="重连正文"), b"INTERNALDATE": dt}
        }
        self.mock_conn.client = new_client
        res_reconn = self.repo.read_email_content(3, code="inbox")
        new_client.fetch.assert_called_once_with([3], [b"BODY.PEEK[]", b"INTERNALDATE"])
        self.assertEqual(res_reconn["message_id"], "<reconn-3>")

    def test_fetch_emails_respects_header_and_body_chunk_boundaries(self):
        """验证跨多块 Header 预检、跨多块正文拉取以及达到 limit 后提前截断"""
        dt = parse_bjt_datetime("2026-12-23 12:00:00")
        self.mock_client.search.return_value = [1, 2, 3, 4, 5]
        header_chunks = []
        body_chunks = []

        def fake_fetch(uids, fields):
            if fields == [b"BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"]:
                header_chunks.append(list(uids))
                return {
                    uid: {b"BODY[HEADER.FIELDS (MESSAGE-ID)]": f"Message-ID: <m-{uid}>\r\n\r\n".encode()}
                    for uid in uids
                }
            body_chunks.append(list(uids))
            return {
                uid: {
                    b"BODY[]": _raw_email(f"主题{uid}", f"<m-{uid}>", body=f"正文{uid}"),
                    b"INTERNALDATE": dt,
                    b"X-GM-LABELS": (b"\\Inbox",),
                }
                for uid in uids
            }

        self.mock_client.fetch.side_effect = fake_fetch

        with (
            patch("inbox_agent.imap.repo._HEADER_FETCH_CHUNK_SIZE", 2),
            patch("inbox_agent.imap.repo._BODY_FETCH_CHUNK_SIZE", 2),
        ):
            # 倒序为 [5, 4, 3, 2, 1]，跳过 <m-4>，limit=3 -> 应选中 [5, 3, 2] 且不拉取 [1]
            emails = self.repo.fetch_emails(
                code="inbox",
                criteria=["ALL"],
                limit=3,
                is_processed_func=lambda mid: mid == "<m-4>",
            )

        self.assertEqual(header_chunks, [[5, 4], [3, 2]])
        self.assertEqual(body_chunks, [[5, 3], [2]])
        self.assertEqual([e.uid for e in emails], [5, 3, 2])


if __name__ == "__main__":
    unittest.main()
