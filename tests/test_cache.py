import os
import tempfile
import unittest

from cache import CacheError, MailCache


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(
            self.tempdir.name, "nested", "cache", "mail.db"
        )
        self.cache = MailCache(self.db_path)

    def tearDown(self):
        self.cache.close()
        self.tempdir.cleanup()

    def _headers(self, uid, **overrides):
        item = {
            "uid": str(uid),
            "sender": "Alice <alice@example.com>",
            "recipient": "Bob <bob@example.com>",
            "subject": "Subject {}".format(uid),
            "date_str": "Wed, 31 Dec 2026 10:00:00 +0500",
            "seen": 0,
        }
        item.update(overrides)
        return item

    def test_creates_parent_directory_and_database(self):
        self.assertTrue(os.path.isfile(self.db_path))
        self.assertEqual(self.cache.get_headers("INBOX", 10), [])
        # Nested directory was created under the temp directory.
        self.assertTrue(
            os.path.isdir(os.path.dirname(self.db_path))
        )

    def test_get_headers_orders_numerically_and_respects_limit(self):
        self.cache.upsert_headers(
            "INBOX",
            [self._headers(uid) for uid in ("2", "10", "9", "1")],
        )
        self.assertEqual(
            [row["uid"] for row in self.cache.get_headers("INBOX", 10)],
            ["10", "9", "2", "1"],
        )
        self.assertEqual(
            [row["uid"] for row in self.cache.get_headers("INBOX", 2)],
            ["10", "9"],
        )
        self.assertEqual(self.cache.get_headers("INBOX", 0), [])

    def test_mailboxes_are_isolated(self):
        self.cache.upsert_headers("INBOX", [self._headers(5)])
        self.cache.upsert_headers("Archive", [self._headers(9)])
        self.assertEqual(
            [row["uid"] for row in self.cache.get_headers("INBOX", 10)],
            ["5"],
        )
        self.assertEqual(
            [row["uid"] for row in self.cache.get_headers("Archive", 10)],
            ["9"],
        )
        self.assertIsNone(self.cache.get_body("Archive", "5"))

    def test_header_upsert_preserves_body_attachments_and_fetched_at(self):
        self.cache.upsert_headers("INBOX", [self._headers(5)])
        self.cache.save_body("INBOX", "5", "Cached body", 1)
        before = self.cache.get_headers("INBOX", 1)[0]
        self.assertEqual(before["has_attachments"], 1)
        self.assertIsNotNone(before["fetched_at"])
        self.assertNotIn("body_text", before)

        self.cache.upsert_headers(
            "INBOX",
            [
                {
                    "uid": "5",
                    "subject": "Updated subject",
                    "seen": 1,
                }
            ],
        )
        after = self.cache.get_headers("INBOX", 1)[0]
        self.assertEqual(after["subject"], "Updated subject")
        self.assertEqual(after["sender"], "Alice <alice@example.com>")
        self.assertEqual(after["recipient"], "Bob <bob@example.com>")
        self.assertEqual(after["seen"], 1)
        self.assertEqual(after["has_attachments"], 1)
        self.assertEqual(after["fetched_at"], before["fetched_at"])
        self.assertEqual(self.cache.get_body("INBOX", "5"), "Cached body")

    def test_save_body_updates_flags_and_timestamp(self):
        self.cache.upsert_headers("INBOX", [self._headers(7)])
        self.assertIsNone(self.cache.get_body("INBOX", "7"))
        self.cache.save_body("INBOX", "7", "Hello", False)
        row = self.cache.get_headers("INBOX", 1)[0]
        self.assertEqual(self.cache.get_body("INBOX", "7"), "Hello")
        self.assertEqual(row["has_attachments"], 0)
        self.assertIsInstance(row["fetched_at"], int)

        # Repeated saves with unchanged content must still succeed (and not
        # fall through to a primary-key conflict on the insert path).
        self.cache.save_body("INBOX", "7", "Hello", False)
        self.cache.save_body("INBOX", "7", "Replaced", True)
        self.assertEqual(self.cache.get_body("INBOX", "7"), "Replaced")
        self.assertEqual(
            self.cache.get_headers("INBOX", 1)[0]["has_attachments"], 1
        )

    def test_save_body_without_existing_header_creates_row(self):
        self.cache.save_body("INBOX", "42", "Body without headers", True)
        self.assertEqual(
            self.cache.get_body("INBOX", "42"), "Body without headers"
        )
        rows = self.cache.get_headers("INBOX", 5)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["uid"], "42")
        self.assertEqual(rows[0]["has_attachments"], 1)

    def test_mark_seen(self):
        self.cache.upsert_headers("INBOX", [self._headers(3)])
        self.assertEqual(self.cache.get_headers("INBOX", 1)[0]["seen"], 0)
        self.cache.mark_seen("INBOX", "3", 1)
        self.assertEqual(self.cache.get_headers("INBOX", 1)[0]["seen"], 1)
        self.cache.mark_seen("INBOX", "3", 0)
        self.assertEqual(self.cache.get_headers("INBOX", 1)[0]["seen"], 0)
        # Missing rows are ignored rather than raising.
        self.cache.mark_seen("INBOX", "999", 1)

    def test_seen_values_are_coerced_to_zero_or_one(self):
        self.cache.upsert_headers(
            "INBOX",
            [
                self._headers(1, seen=True),
                self._headers(2, seen="true"),
                self._headers(3, seen="0"),
            ],
        )
        seen = {
            row["uid"]: row["seen"]
            for row in self.cache.get_headers("INBOX", 10)
        }
        self.assertEqual(seen, {"1": 1, "2": 1, "3": 0})

    def test_upsert_skips_malformed_items(self):
        self.cache.upsert_headers(
            "INBOX",
            [
                None,
                {},
                {"sender": "no uid"},
                self._headers(8),
                "not-a-dict",
            ],
        )
        self.assertEqual(
            [row["uid"] for row in self.cache.get_headers("INBOX", 10)],
            ["8"],
        )

    def test_persistence_after_reopen_and_close_is_idempotent(self):
        self.cache.upsert_headers("INBOX", [self._headers(11)])
        self.cache.save_body("INBOX", "11", "Persistent body", True)
        self.cache.close()
        self.cache.close()

        reopened = MailCache(self.db_path)
        try:
            self.assertEqual(
                reopened.get_headers("INBOX", 1)[0]["subject"], "Subject 11"
            )
            self.assertEqual(
                reopened.get_body("INBOX", "11"), "Persistent body"
            )
        finally:
            reopened.close()

        with self.assertRaises(CacheError):
            self.cache.get_headers("INBOX", 1)

    def test_none_body_and_unicode_roundtrip(self):
        self.cache.upsert_headers(
            "INBOX",
            [
                self._headers(
                    12,
                    subject="Привет, мир",
                    sender="Иван <ivan@example.com>",
                )
            ],
        )
        self.cache.save_body("INBOX", "12", "Тело письма\n😀", False)
        row = self.cache.get_headers("INBOX", 1)[0]
        self.assertEqual(row["subject"], "Привет, мир")
        self.assertEqual(self.cache.get_body("INBOX", "12"), "Тело письма\n😀")


if __name__ == "__main__":
    unittest.main()
