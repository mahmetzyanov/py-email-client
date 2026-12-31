import os
import tempfile
import unittest
from datetime import datetime

from cache import MailCache
from imap_client import ImapError
from ui_curses import (
    EMPTY_BODY,
    UNAVAILABLE_BODY,
    MailController,
    build_reader_header_lines,
    fit_text,
    format_date_short,
    format_message_row,
    make_encodable,
    sender_for_list,
    short_error_text,
    wrap_body,
    wrap_header_field,
)


class FakeClient:
    """Network-free stand-in recording every call made by the controller."""

    def __init__(self):
        self.is_connected = True
        self.search_calls = []
        self.header_calls = []
        self.body_calls = []
        self.search_result = []
        self.headers = []
        self.search_error = None
        self.header_error = None
        self.body_error = None
        self.body_result = ("remote body", False)

    def fetch_latest_uids(self, mailbox, limit):
        self.search_calls.append((mailbox, limit))
        if self.search_error is not None:
            raise self.search_error
        return list(self.search_result)

    def fetch_headers(self, uids):
        uids = [str(uid) for uid in uids]
        self.header_calls.append(uids)
        if self.header_error is not None:
            raise self.header_error
        by_uid = {str(item["uid"]): dict(item) for item in self.headers}
        return [by_uid[uid] for uid in uids if uid in by_uid]

    def fetch_message_body(self, uid, mark_seen=False):
        self.body_calls.append((str(uid), bool(mark_seen)))
        if self.body_error is not None:
            raise self.body_error
        return self.body_result


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tempdir.name, "mail.db")
        self.cache = MailCache(self.db_path)

    def tearDown(self):
        self.cache.close()
        self.tempdir.cleanup()

    def _header(self, uid, subject=None, seen=0):
        return {
            "uid": str(uid),
            "sender": "Sender {} <sender{}@example.com>".format(uid, uid),
            "recipient": "me@example.com",
            "subject": subject or "Subject {}".format(uid),
            "date_str": "Wed, 31 Dec 2026 10:00:00 +0500",
            "seen": seen,
        }

    def _add(self, uid, body=None, seen=0, has_attachments=0):
        self.cache.upsert_headers("INBOX", [self._header(uid, seen=seen)])
        if body is not None:
            self.cache.save_body("INBOX", uid, body, has_attachments)

    def _controller(
        self,
        client=None,
        limit=50,
        mark_seen=False,
        offline=False,
        initial_status=None,
    ):
        return MailController(
            cache=self.cache,
            client=client,
            mailbox="INBOX",
            limit=limit,
            mark_seen_on_open=mark_seen,
            offline=offline,
            initial_status=initial_status,
        )

    def _uids(self, controller):
        return [str(message["uid"]) for message in controller.messages]

    # -- startup/refresh ----------------------------------------------
    def test_initial_load_is_limited_and_sorted_by_numeric_uid(self):
        for uid in (1, 10, 2, 9):
            self._add(uid)
        controller = self._controller(limit=3, initial_status="Updated 12:00:00")
        self.assertEqual(self._uids(controller), ["10", "9", "2"])
        self.assertEqual(controller.selected, 0)
        self.assertEqual(controller.view, "list")
        self.assertEqual(controller.status, "Updated 12:00:00")
        self.assertIsNone(controller.reader_message)

    def test_refresh_saves_new_headers_and_tracks_selection_by_uid(self):
        for uid in (10, 20, 30):
            self._add(uid)
        client = FakeClient()
        client.search_result = ["40", "30", "20"]
        client.headers = [
            self._header(40, subject="Newest", seen=0),
            self._header(30, subject="Updated thirty", seen=1),
            self._header(20, subject="Updated twenty", seen=0),
        ]
        controller = self._controller(client=client, limit=3)
        self.assertEqual(self._uids(controller), ["30", "20", "10"])
        controller.selected = 1  # UID 20

        self.assertTrue(controller.refresh())
        self.assertEqual(client.search_calls, [("INBOX", 3)])
        self.assertEqual(client.header_calls, [["40", "30", "20"]])
        self.assertEqual(self._uids(controller), ["40", "30", "20"])
        self.assertEqual(controller.selected, 2)  # still UID 20
        self.assertTrue(controller.status.startswith("Updated "))
        self.assertEqual(controller.messages[0]["subject"], "Newest")
        self.assertEqual(controller.messages[1]["seen"], 1)
        # Fetched state is persisted; the old UID 10 is not among the newest 3.
        self.assertEqual(
            [row["uid"] for row in self.cache.get_headers("INBOX", 10)],
            ["40", "30", "20", "10"],
        )

        # A later refresh that drops the selected UID falls back to a valid
        # index instead of pointing past the end of the list.
        client.search_result = ["50", "40"]
        client.headers = [self._header(50), self._header(40)]
        self.assertTrue(controller.refresh())
        # UID 30 was cached earlier and is still inside the configured limit,
        # so it remains visible; UID 20 (the selected one) is gone and the
        # selection falls back to the same index, which is still valid.
        self.assertEqual(self._uids(controller), ["50", "40", "30"])
        self.assertEqual(controller.selected, 2)
        self.assertEqual(controller.messages[controller.selected]["uid"], "30")

    def test_refresh_failure_keeps_existing_messages_and_cache(self):
        for uid in (1, 2, 3):
            self._add(uid)
        client = FakeClient()
        client.search_error = ImapError("server is down")
        controller = self._controller(client=client)
        controller.selected = 1
        self.assertFalse(controller.refresh())
        self.assertEqual(self._uids(controller), ["3", "2", "1"])
        self.assertEqual(controller.selected, 1)
        self.assertEqual(controller.status, "Refresh failed: server is down")
        self.assertEqual(len(self.cache.get_headers("INBOX", 10)), 3)

    def test_refresh_header_failure_does_not_partially_update(self):
        self._add(1)
        client = FakeClient()
        client.search_result = ["2", "1"]
        client.header_error = ImapError("header fetch failed")
        controller = self._controller(client=client)
        self.assertFalse(controller.refresh())
        self.assertEqual(self._uids(controller), ["1"])
        self.assertEqual(
            controller.status, "Refresh failed: header fetch failed"
        )
        self.assertEqual(
            [row["uid"] for row in self.cache.get_headers("INBOX", 10)],
            ["1"],
        )

    def test_refresh_cache_failure_is_reported(self):
        self._add(1)
        client = FakeClient()
        client.search_result = ["2", "1"]
        client.headers = [self._header(2), self._header(1)]
        controller = self._controller(client=client)
        self.cache.close()
        self.assertFalse(controller.refresh())
        self.assertEqual(self._uids(controller), ["1"])
        self.assertTrue(controller.status.startswith("Refresh failed:"))

    def test_offline_refresh_makes_no_network_call(self):
        self._add(1)
        client = FakeClient()
        controller = self._controller(client=client, offline=True)
        self.assertFalse(controller.refresh())
        self.assertEqual(client.search_calls, [])
        self.assertEqual(client.header_calls, [])
        self.assertEqual(controller.status, "Offline mode: refresh disabled")
        self.assertFalse(controller.is_online)

    def test_online_refresh_without_client_reports_credentials(self):
        controller = self._controller(client=None)
        self.assertFalse(controller.refresh())
        self.assertIn("Cannot refresh", controller.status)
        self.assertFalse(controller.is_online)

    # -- cached reader -------------------------------------------------
    def test_cached_body_opens_without_network_and_marks_seen(self):
        self._add(5, body="cached body", seen=0)
        client = FakeClient()
        controller = self._controller(
            client=client, mark_seen=True
        )
        self.assertTrue(controller.open_index(0))
        self.assertEqual(controller.view, "reader")
        self.assertEqual(controller.reader_message["uid"], "5")
        self.assertEqual(controller.reader_body, "cached body")
        self.assertEqual(controller.selected, 0)
        self.assertEqual(controller.status, "Message 1/1")
        self.assertEqual(client.body_calls, [])
        self.assertEqual(client.search_calls, [])
        self.assertEqual(client.header_calls, [])
        self.assertEqual(
            self.cache.get_headers("INBOX", 1)[0]["seen"], 1
        )
        self.assertEqual(controller.messages[0]["seen"], 1)

        self.assertTrue(controller.return_to_list())
        self.assertTrue(controller.open_index(0))
        self.assertEqual(client.body_calls, [])
        self.assertEqual(controller.reader_body, "cached body")

    def test_cached_body_opens_even_when_client_is_disconnected(self):
        self._add(5, body="cached body", seen=0)
        client = FakeClient()
        client.is_connected = False
        controller = self._controller(client=client)
        self.assertFalse(controller.is_online)
        self.assertTrue(controller.open_index(0))
        self.assertEqual(controller.reader_body, "cached body")
        self.assertEqual(client.body_calls, [])

    def test_cached_body_respects_mark_seen_disabled(self):
        self._add(6, body="cached body", seen=0)
        client = FakeClient()
        controller = self._controller(client=client, mark_seen=False)
        self.assertTrue(controller.open_index(0))
        self.assertEqual(client.body_calls, [])
        self.assertEqual(controller.messages[0]["seen"], 0)
        self.assertEqual(
            self.cache.get_headers("INBOX", 1)[0]["seen"], 0
        )

    def test_cached_body_mark_seen_false_does_not_clear_seen(self):
        self._add(6, body="cached body", seen=1)
        client = FakeClient()
        controller = self._controller(client=client, mark_seen=True)
        self.assertTrue(controller.open_index(0))
        self.assertEqual(controller.messages[0]["seen"], 1)
        self.assertEqual(
            self.cache.get_headers("INBOX", 1)[0]["seen"], 1
        )
        self.assertEqual(client.body_calls, [])

    # -- lazy fetch ----------------------------------------------------
    def test_uncached_body_is_fetched_once_then_served_from_cache(self):
        self._add(7, body=None, seen=0)
        client = FakeClient()
        client.body_result = ("remote body", True)
        controller = self._controller(
            client=client, mark_seen=True
        )
        self.assertTrue(controller.open_index(0))
        self.assertEqual(client.body_calls, [("7", True)])
        self.assertEqual(controller.reader_body, "remote body")
        self.assertEqual(controller.reader_message["has_attachments"], 1)
        self.assertEqual(controller.reader_message["seen"], 1)
        self.assertEqual(controller.status, "Message 1/1")
        self.assertEqual(self.cache.get_body("INBOX", "7"), "remote body")
        row = self.cache.get_headers("INBOX", 1)[0]
        self.assertEqual(row["has_attachments"], 1)
        self.assertEqual(row["seen"], 1)

        controller.return_to_list()
        self.assertTrue(controller.open_index(0))
        self.assertEqual(client.body_calls, [("7", True)])
        self.assertEqual(client.search_calls, [])
        self.assertEqual(controller.reader_body, "remote body")

    def test_uncached_body_uses_peek_policy_when_mark_seen_is_false(self):
        self._add(8, body=None, seen=0)
        client = FakeClient()
        client.body_result = ("remote body", False)
        controller = self._controller(client=client, mark_seen=False)
        self.assertTrue(controller.open_index(0))
        self.assertEqual(client.body_calls, [("8", False)])
        self.assertEqual(controller.reader_body, "remote body")
        self.assertEqual(controller.messages[0]["seen"], 0)
        self.assertEqual(self.cache.get_headers("INBOX", 1)[0]["seen"], 0)
        self.assertEqual(self.cache.get_headers("INBOX", 1)[0]["has_attachments"], 0)

    def test_empty_remote_body_is_replaced_with_placeholder(self):
        self._add(9, body=None, seen=0)
        client = FakeClient()
        client.body_result = ("", False)
        controller = self._controller(client=client)
        self.assertTrue(controller.open_index(0))
        self.assertEqual(controller.reader_body, EMPTY_BODY)

    def test_fetch_failure_preserves_list_state(self):
        self._add(1)
        client = FakeClient()
        client.body_error = ImapError("connection lost")
        controller = self._controller(client=client)
        controller.selected = 0
        self.assertFalse(controller.open_index(0))
        self.assertEqual(controller.view, "list")
        self.assertEqual(controller.selected, 0)
        self.assertIsNone(controller.reader_message)
        self.assertEqual(controller.status, "Open failed: connection lost")
        self.assertIsNone(self.cache.get_body("INBOX", "1"))

    def test_fetch_failure_while_reading_keeps_current_message(self):
        self._add(10, body="first body")
        self._add(2)
        client = FakeClient()
        controller = self._controller(client=client, mark_seen=False)
        self.assertTrue(controller.open_index(0))
        client.body_error = ImapError("network down")
        self.assertFalse(controller.move_reader(1))
        self.assertEqual(controller.view, "reader")
        self.assertEqual(controller.selected, 0)
        self.assertEqual(controller.reader_message["uid"], "10")
        self.assertEqual(controller.reader_body, "first body")
        self.assertEqual(controller.status, "Open failed: network down")

    def test_offline_open_missing_body_makes_no_network_call(self):
        self._add(1, body=None, seen=0)
        client = FakeClient()
        controller = self._controller(client=client, offline=True)
        self.assertFalse(controller.open_index(0))
        self.assertEqual(controller.view, "list")
        self.assertEqual(controller.status, "Offline: message body is not cached")
        self.assertEqual(client.body_calls, [])
        self.assertEqual(client.search_calls, [])
        self.assertEqual(client.header_calls, [])

    def test_offline_open_cached_body_works_without_client(self):
        self._add(1, body="offline body", seen=0)
        controller = self._controller(client=None, offline=True)
        self.assertTrue(controller.open_index(0))
        self.assertEqual(controller.reader_body, "offline body")
        self.assertEqual(controller.reader_message["uid"], "1")

    def test_open_without_client_missing_body_reports_credentials(self):
        self._add(1)
        controller = self._controller(client=None, offline=False)
        self.assertFalse(controller.open_index(0))
        self.assertIn("credentials are not available", controller.status)
        self.assertEqual(controller.view, "list")

    def test_cache_error_during_open_is_reported(self):
        self._add(1, body="body")
        controller = self._controller(client=FakeClient())
        self.cache.close()
        self.assertFalse(controller.open_index(0))
        self.assertEqual(controller.view, "list")
        self.assertTrue(controller.status.startswith("Cache error:"))

    # -- reader navigation --------------------------------------------
    def test_next_previous_and_boundaries(self):
        for uid in (1, 2, 3):
            self._add(uid, body="body {}".format(uid))
        controller = self._controller(client=FakeClient(), mark_seen=False)
        self.assertTrue(controller.open_index(0))
        # Newest first: index 0 is UID 3, index 1 is UID 2, index 2 is UID 1.
        self.assertEqual(controller.reader_message["uid"], "3")
        self.assertFalse(controller.move_reader(-1))
        self.assertEqual(controller.status, "Already at first message")
        self.assertEqual(controller.view, "reader")
        self.assertEqual(controller.reader_message["uid"], "3")
        self.assertTrue(controller.move_reader(1))
        self.assertEqual(controller.reader_message["uid"], "2")
        self.assertEqual(controller.selected, 1)
        self.assertTrue(controller.move_reader(1))
        self.assertEqual(controller.reader_message["uid"], "1")
        self.assertFalse(controller.move_reader(1))
        self.assertEqual(controller.status, "Already at last message")
        self.assertEqual(controller.reader_message["uid"], "1")
        self.assertEqual(controller.selected, 2)
        self.assertTrue(controller.return_to_list())
        self.assertEqual(controller.view, "list")
        self.assertEqual(controller.selected, 2)
        self.assertFalse(controller.return_to_list())

    def test_invalid_open_index_and_empty_list(self):
        controller = self._controller(client=FakeClient())
        self.assertFalse(controller.open_index(0))
        self.assertEqual(controller.status, "No message selected")
        self.assertFalse(controller.move_reader(1))
        self.assertEqual(controller.status, "No messages")

    # -- split-preview controller semantics ---------------------------
    def test_preview_loads_cached_body_without_moving_focus(self):
        self._add(5, body="preview body", seen=0)
        client = FakeClient()
        controller = self._controller(client=client, mark_seen=True)
        self.assertTrue(controller.open_index(0, focus=False))
        self.assertEqual(controller.view, "list")
        self.assertEqual(controller.selected, 0)
        self.assertEqual(controller.reader_message["uid"], "5")
        self.assertEqual(controller.reader_body, "preview body")
        self.assertEqual(client.body_calls, [])
        self.assertTrue(controller.status.startswith("Message 1/1"))
        self.assertEqual(
            self.cache.get_headers("INBOX", 1)[0]["seen"], 1
        )

        self.assertTrue(controller.open_index(0, focus=True))
        self.assertEqual(controller.view, "reader")
        self.assertEqual(client.body_calls, [])

    def test_preview_fetches_remote_body_and_keeps_list_focus(self):
        self._add(7, body=None, seen=0)
        client = FakeClient()
        client.body_result = ("remote preview", True)
        controller = self._controller(client=client, mark_seen=False)
        self.assertTrue(controller.open_index(0, focus=False))
        self.assertEqual(controller.view, "list")
        self.assertEqual(client.body_calls, [("7", False)])
        self.assertEqual(controller.reader_body, "remote preview")
        self.assertEqual(controller.reader_message["has_attachments"], 1)
        self.assertEqual(self.cache.get_body("INBOX", "7"), "remote preview")

    def test_preview_failure_aligns_pane_with_placeholder(self):
        self._add(10, body="first body")
        self._add(2, body=None)
        controller = self._controller(client=FakeClient(), offline=True)
        self.assertTrue(controller.open_index(0, focus=False))
        self.assertEqual(controller.reader_message["uid"], "10")
        self.assertFalse(controller.open_index(1, focus=False))
        self.assertFalse(controller.open_index(1, focus=True))
        self.assertEqual(controller.view, "list")
        self.assertEqual(controller.selected, 1)
        self.assertEqual(controller.reader_message["uid"], "2")
        self.assertEqual(controller.reader_body, UNAVAILABLE_BODY)
        self.assertEqual(
            controller.status, "Offline: message body is not cached"
        )

    def test_preview_network_failure_uses_placeholder_without_breaking_state(self):
        self._add(10, body="first body")
        self._add(2, body=None)
        client = FakeClient()
        client.body_error = ImapError("network down")
        controller = self._controller(client=client, mark_seen=False)
        self.assertTrue(controller.open_index(0, focus=False))
        self.assertFalse(controller.open_index(1, focus=False))
        self.assertEqual(controller.view, "list")
        self.assertEqual(controller.selected, 1)
        self.assertEqual(controller.reader_message["uid"], "2")
        self.assertEqual(controller.reader_body, UNAVAILABLE_BODY)
        self.assertEqual(controller.status, "Open failed: network down")

    def test_clear_reader(self):
        self._add(1, body="body")
        controller = self._controller(client=FakeClient(), offline=True)
        self.assertTrue(controller.open_index(0, focus=False))
        controller.clear_reader()
        self.assertIsNone(controller.reader_message)
        self.assertEqual(controller.reader_body, EMPTY_BODY)


class LayoutHelperTests(unittest.TestCase):
    def setUp(self):
        self.message = {
            "uid": "10",
            "seen": 0,
            "sender": "Alice Example <alice@example.com>",
            "subject": "A long subject line that definitely needs truncation",
            "date_str": "Wed, 31 Dec 2026 10:00:00",
        }
        self.now = datetime(2026, 12, 31, 12, 0, 0)

    def test_row_format_and_width_contract(self):
        for width in (1, 2, 5, 10, 20, 25, 26, 30, 40, 47, 48, 60, 80, 100, 160):
            with self.subTest(width=width):
                row = format_message_row(
                    self.message, width, now=self.now
                )
                self.assertLessEqual(len(row), width)
                self.assertNotIn("\n", row)
                self.assertNotIn("\x1b", row)
        row = format_message_row(self.message, 80, now=self.now)
        self.assertEqual(len(row), 80)
        self.assertTrue(row.startswith("* 12-31 10:00"))
        self.assertIn("| Alice Example", row)
        self.assertIn("| A long subject", row)

    def test_read_row_keeps_leading_status_space(self):
        message = dict(self.message, seen=1)
        row = format_message_row(message, 80, now=self.now)
        self.assertTrue(row.startswith("  12-31 10:00"))
        self.assertFalse(row.startswith("*"))

    def test_row_placeholders_and_narrow_layouts(self):
        row = format_message_row({"seen": 0}, 80, now=self.now)
        self.assertIn("(unknown sender)", row)
        self.assertIn("(no subject)", row)
        self.assertIn("--", row)
        for width in (26, 30, 40):
            narrow = format_message_row(self.message, width, now=self.now)
            self.assertEqual(len(narrow), width)
            # The date is intentionally dropped below 48 columns.
            self.assertNotIn("12-31", narrow)
            self.assertIn("Alice", narrow)

    def test_row_strips_terminal_sequences_from_fields(self):
        message = {
            "seen": 0,
            "sender": "Ali\x1b[31mce\x1b[0m <a@b>",
            "subject": "Hi\x1b[2J there\x07",
            "date_str": "Wed, 31 Dec 2026 10:00:00",
        }
        row = format_message_row(message, 100, now=self.now)
        self.assertNotIn("\x1b", row)
        self.assertNotIn("\x07", row)
        self.assertIn("Alice", row)
        self.assertIn("Hi there", row)

    def test_fit_text(self):
        self.assertEqual(fit_text("  hello   world  ", 20), "hello   world")
        self.assertEqual(fit_text("abcdefgh", 5), "abcde")
        self.assertEqual(fit_text("abcdefgh", 5, ellipsis=True), "ab...")
        self.assertEqual(fit_text("abc", 5, pad=True), "abc  ")
        self.assertEqual(fit_text("abc\ndef", 8), "abc def")
        self.assertEqual(fit_text("abc", 2), "ab")
        self.assertEqual(fit_text("abc", 0), "")
        self.assertEqual(fit_text("", 5, pad=True), "     ")
        self.assertEqual(fit_text("abcdef", 3, ellipsis=True), "abc")
        self.assertEqual(fit_text("abcdef", 1, pad=True), "a")

    def test_date_short_format(self):
        self.assertEqual(
            format_date_short("Wed, 31 Dec 2026 10:00:00", now=self.now),
            "12-31 10:00",
        )
        self.assertEqual(
            format_date_short("Thu, 01 Jan 2025 10:00:00", now=self.now),
            "2025-01-01",
        )
        self.assertEqual(format_date_short("not a date"), "not a date")
        self.assertEqual(format_date_short(None), "--")
        self.assertEqual(format_date_short(""), "--")

    def test_sender_for_list(self):
        self.assertEqual(
            sender_for_list("Alice Example <alice@example.com>"),
            "Alice Example",
        )
        self.assertEqual(sender_for_list("plain@example.com"), "plain@example.com")
        self.assertEqual(sender_for_list(""), "")
        self.assertEqual(sender_for_list(None), "")
        self.assertNotIn("\x1b", sender_for_list("Ali\x1b[31mce\x1b[0m <a@b>"))

    def test_encoding_fallback(self):
        self.assertEqual(make_encodable("Привет", "utf-8"), "Привет")
        self.assertEqual(make_encodable("Привет", "ascii"), "??????")
        self.assertEqual(make_encodable("Café", "latin-1"), "Café")
        self.assertEqual(make_encodable("A😀B", "ascii"), "A?B")
        # Unknown locale encoding falls back to ASCII rather than raising.
        self.assertEqual(make_encodable("Привет", "no-such-encoding"), "??????")

    def test_wrap_body_preserves_structure_and_width(self):
        text = (
            "  indented line that is long enough to wrap around the screen\n"
            "\n"
            "https://example.com/" + "a" * 100 + "\n"
            "\tTabbed line"
        )
        for width in (1, 2, 5, 10, 20, 40, 78):
            with self.subTest(width=width):
                lines = wrap_body(text, width)
                for line in lines:
                    self.assertLessEqual(len(line), width)
                    self.assertNotIn("\t", line)
                    self.assertNotIn("\n", line)
        lines = wrap_body(text, 78)
        self.assertTrue(lines[0].startswith("  indented"))
        self.assertIn("", lines)
        self.assertTrue(any(line.startswith("    Tabbed") for line in lines))

    def test_wrap_body_empty_and_unbreakable_input(self):
        self.assertEqual(wrap_body("", 78), [EMPTY_BODY])
        self.assertEqual(wrap_body("   \n\t\n", 78), [EMPTY_BODY])
        lines = wrap_body("A" * 100, 13)
        self.assertTrue(all(len(line) <= 13 for line in lines))
        self.assertEqual("".join(lines), "A" * 100)
        self.assertEqual(wrap_body("x", 1), ["x"])
        self.assertEqual(wrap_body("x\x1b[31m!\x1b[0m", 20), ["x!"])

    def test_wrap_header_fields_and_attachment_box(self):
        width = 38
        result = wrap_header_field(
            "Subject",
            "This is a fairly long subject line that should wrap over "
            "several lines and then be cut after a few lines because it "
            "is huge huge huge huge huge",
            width,
            max_lines=3,
        )
        self.assertEqual(len(result), 3)
        self.assertTrue(result[0][0].startswith("Subject: "))
        self.assertEqual(result[0][1], len("Subject: "))
        for line, _bold in result:
            self.assertLessEqual(len(line), width)
        self.assertTrue(result[-1][0].endswith("..."))

        short = wrap_header_field("To", "", 60)
        self.assertEqual(short[0][0], "To: (unknown)")
        self.assertEqual(short[0][1], len("To: "))

        # Tiny widths still respect the width and never loop forever.
        for tiny in (1, 2, 5, 8, 9, 10):
            with self.subTest(width=tiny):
                for line, bold in wrap_header_field(
                    "Subject", "abc def ghi", tiny, max_lines=4
                ):
                    self.assertLessEqual(len(line), tiny)
                    self.assertGreaterEqual(bold, 0)

    def test_reader_header_contains_all_fields_and_attachments(self):
        message = {
            "sender": "Alice <alice@example.com>",
            "recipient": "Bob <bob@example.com>",
            "date_str": "Wed, 31 Dec 2026 10:00:00 +0500",
            "subject": "Hello",
            "has_attachments": 1,
        }
        lines = build_reader_header_lines(message, 78)
        texts = [text for text, _bold in lines]
        self.assertTrue(texts[0].startswith("From: Alice"))
        joined = "\n".join(texts)
        self.assertIn("To: Bob <bob@example.com>", joined)
        self.assertIn("Date: Wed, 31 Dec 2026", joined)
        self.assertIn("Subject: Hello", joined)
        self.assertIn("[Attachments present]", texts)
        self.assertEqual(texts[-1], "-" * 78)
        for line, _bold in lines:
            self.assertLessEqual(len(line), 78)

    def test_reader_header_placeholders(self):
        lines = build_reader_header_lines({}, 78)
        joined = "\n".join(text for text, _bold in lines)
        self.assertIn("(unknown sender)", joined)
        self.assertIn("(unknown recipient)", joined)
        self.assertIn("(unknown date)", joined)
        self.assertIn("(no subject)", joined)
        self.assertNotIn("[Attachments present]", joined)

    def test_short_error_text_is_safe(self):
        self.assertEqual(
            short_error_text(ValueError("hello\n\x1b[31mworld\x1b[0m")),
            "hello world",
        )
        self.assertEqual(len(short_error_text(RuntimeError("x" * 500), 20)), 20)
        self.assertTrue(short_error_text(RuntimeError("x" * 500), 20).endswith("..."))
        self.assertEqual(short_error_text(ValueError(""), 10), "ValueError")


if __name__ == "__main__":
    unittest.main()
