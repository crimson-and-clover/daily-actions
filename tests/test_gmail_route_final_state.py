"""Gmail 路由最终状态核验回归测试。"""
import unittest
from unittest.mock import MagicMock

from imapclient.exceptions import IMAPClientError

from inbox_agent.imap.labels import LABEL_SPECS, LabelService, PartialRouteError


class RouteTest(unittest.TestCase):
    def setup_service(self, source="INBOX", labels=None, ignore_remove=False):
        self.labels = set(labels if labels is not None else ["\\Inbox", "归档", "私人标签", "\\Important"])
        self.connection = MagicMock()
        self.connection.current_folder = source
        self.client = self.connection.client
        self.connection.select_folder.side_effect = lambda folder: setattr(self.connection, "current_folder", folder)
        self.client.list_folders.return_value = [( (b"\\All",), "/", "ALL")]
        self.moves = []
        def visible():
            folder = self.connection.current_folder
            if folder == "ALL":
                return not self.labels & {"\\Spam", "\\Trash"}
            spec = next((s for s in LABEL_SPECS.values() if s.folder_name == folder), None)
            return spec is not None and spec.label_name in self.labels
        def fetch(uids, fields):
            if not visible():
                return {}
            omitted = next((s.label_name for s in LABEL_SPECS.values() if s.folder_name == self.connection.current_folder), None)
            return {uid: {b"X-GM-MSGID": 1001, b"X-GM-LABELS": tuple(self.labels - {omitted})} for uid in uids}
        self.client.fetch.side_effect = fetch
        self.client.search.side_effect = lambda criteria: [700 if self.connection.current_folder == "ALL" else 10] if visible() else []
        def add(uids, labels):
            self.moves.append((self.connection.current_folder, list(uids)))
            self.labels.update(labels)
        self.client.add_gmail_labels.side_effect = add
        def remove(uids, labels):
            if not ignore_remove:
                self.labels.difference_update(labels)
        self.client.remove_gmail_labels.side_effect = remove
        def copy(uids, folder):
            self.labels.difference_update({"\\Spam", "\\Trash"})
            self.labels.add(next(s.label_name for s in LABEL_SPECS.values() if s.folder_name == folder))
        self.client.copy.side_effect = copy
        return LabelService(self.connection)

    def test_inbox_routes_using_all_mail_uid_and_restores_folder(self):
        service = self.setup_service()
        service.route_emails([10], "system_notification")
        self.assertEqual(self.labels, {"系统通知", "私人标签", "\\Important"})
        self.assertEqual(self.moves, [("ALL", [700])])
        self.assertEqual(self.connection.current_folder, "INBOX")

    def test_idempotent_route_keeps_non_business_labels(self):
        service = self.setup_service(labels={"\\Inbox", "私人标签"})
        service.route_emails([10], "inbox")
        self.client.add_gmail_labels.assert_not_called()
        self.client.remove_gmail_labels.assert_not_called()

    def test_verification_failure_is_not_success(self):
        service = self.setup_service(ignore_remove=True)
        with self.assertRaisesRegex(RuntimeError, "核验失败"):
            service.route_emails([10], "system_notification")
        self.assertEqual(self.connection.current_folder, "INBOX")

    def test_spam_destination_verifies_in_spam_folder(self):
        service = self.setup_service()
        service.route_emails([10], "spam")
        self.assertEqual(self.labels, {"\\Spam", "私人标签", "\\Important"})

    def test_spam_rescue_copies_then_relocates(self):
        service = self.setup_service(source=LABEL_SPECS["spam"].folder_name, labels={"\\Spam", "私人标签"})
        service.route_emails([10], "inbox")
        self.client.copy.assert_called_once_with([10], "INBOX")
        self.assertEqual(self.labels, {"\\Inbox", "私人标签"})

    def test_spam_rescue_stops_when_target_creation_fails(self):
        spam = LABEL_SPECS["spam"].folder_name
        service = self.setup_service(source=spam, labels={"\\Spam"})
        self.client.folder_exists.return_value = False
        self.client.create_folder.side_effect = IMAPClientError("CREATE denied")
        with self.assertRaisesRegex(IMAPClientError, "CREATE denied"):
            service.route_emails([10], "archive")
        self.client.copy.assert_not_called()
        self.assertEqual(self.labels, {"\\Spam"})
        self.assertEqual(self.connection.current_folder, spam)

    def test_missing_source_identity_blocks_all_writes(self):
        service = self.setup_service()
        self.client.fetch.side_effect = lambda *args: {}
        with self.assertRaisesRegex(RuntimeError, "全局 ID"):
            service.route_emails([10], "archive")
        self.client.add_gmail_labels.assert_not_called()
        self.client.remove_gmail_labels.assert_not_called()

    def test_partial_failure_preserves_verified_source_uid(self):
        service = self.setup_service()
        self.client.fetch.side_effect = [
            {10: {b"X-GM-MSGID": 1001}, 11: {b"X-GM-MSGID": 1002}},
            {700: {b"X-GM-LABELS": (b"\\Inbox",)}},
            {700: {b"X-GM-LABELS": ("归档",)}},
        ]
        self.client.search.side_effect = [[700], [700], []]
        with self.assertRaisesRegex(PartialRouteError, "1002") as caught:
            service.route_emails([10, 11], "archive")
        self.assertEqual(caught.exception.verified_uids, [10])
        self.assertEqual(self.connection.current_folder, "INBOX")


if __name__ == "__main__":
    unittest.main()
