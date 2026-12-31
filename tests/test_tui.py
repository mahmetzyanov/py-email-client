"""Drive the real curses renderer with a tiny in-memory curses stand-in.

These tests exercise drawing, key handling, scrolling and resizing without a
real terminal.  They run on Windows too, where _curses is not available.
"""

import os
import re
import tempfile
import unittest
from collections import deque
from unittest import mock

import ui_curses
from cache import MailCache
from ui_curses import MailController, MailTUI


A_REVERSE = 1
A_BOLD = 2

KEY_DOWN = 258
KEY_UP = 259
KEY_LEFT = 260
KEY_RIGHT = 261
KEY_HOME = 262
KEY_NPAGE = 338
KEY_PPAGE = 339
KEY_ENTER = 343
KEY_END = 360
KEY_RESIZE = 410


class InputExhausted(Exception):
    """Test guard: the UI kept running after consuming all queued input."""


class FakeCursesError(Exception):
    pass


class FakeCurses:
    error = FakeCursesError
    A_REVERSE = A_REVERSE
    A_BOLD = A_BOLD
    KEY_DOWN = KEY_DOWN
    KEY_UP = KEY_UP
    KEY_LEFT = KEY_LEFT
    KEY_RIGHT = KEY_RIGHT
    KEY_HOME = KEY_HOME
    KEY_NPAGE = KEY_NPAGE
    KEY_PPAGE = KEY_PPAGE
    KEY_ENTER = KEY_ENTER
    KEY_END = KEY_END
    KEY_RESIZE = KEY_RESIZE

    def __init__(self):
        self.cursor_visibility = 1
        self.updated_lines_cols = False
        self.last_screen = None

    def curs_set(self, visibility):
        self.cursor_visibility = visibility
        return 0

    def update_lines_cols(self):
        self.updated_lines_cols = True

    def wrapper(self, function, *args):
        screen = FakeScreen([ord("q")])
        self.last_screen = screen
        return function(screen, *args)


class FakeScreen:
    def __init__(self, events, height=40, width=100):
        self.events = deque(events)
        self.h = height
        self.w = width
        self.keypad_enabled = False
        self.timeout_ms = None
        self.snapshots = []
        self._blank()

    def _blank(self):
        self.grid = [[" "] * self.w for _ in range(self.h)]
        self.attrs = [[0] * self.w for _ in range(self.h)]

    def getmaxyx(self):
        return self.h, self.w

    def keypad(self, enabled):
        self.keypad_enabled = bool(enabled)

    def timeout(self, milliseconds):
        self.timeout_ms = milliseconds

    def erase(self):
        self._blank()

    def clearok(self, enabled):
        return

    def addnstr(self, y, x, text, n, attr=0):
        if y < 0 or y >= self.h or x < 0 or x >= self.w:
            raise FakeCursesError(
                "addnstr out of bounds: y={} x={} h={} w={}".format(
                    y, x, self.h, self.w
                )
            )
        if n is None:
            n = len(text)
        for offset, char in enumerate(text[:n]):
            column = x + offset
            if column >= self.w:
                break
            self.grid[y][column] = char
            self.attrs[y][column] = attr

    def refresh(self):
        self.snapshots.append(
            {
                "h": self.h,
                "w": self.w,
                "lines": ["".join(row) for row in self.grid],
                "attrs": [list(row) for row in self.attrs],
            }
        )

    def getch(self):
        if not self.events:
            raise InputExhausted("UI did not quit after the queued keys")
        event = self.events.popleft()
        if isinstance(event, tuple):
            kind, height, width = event
            self.h, self.w = height, width
            self._blank()
            if kind == "resize":
                return KEY_RESIZE
            if kind == "silent":
                return -1
            raise AssertionError("unknown resize event: {!r}".format(kind))
        return event


def content_rows(snapshot):
    """Screen rows between the top bar and the bottom bar."""
    return range(1, max(1, snapshot["h"] - 1))


def selected_rows(snapshot):
    rows = []
    for y in content_rows(snapshot):
        attrs = snapshot["attrs"][y]
        if attrs and all(attr & A_REVERSE for attr in attrs):
            rows.append(y)
    return rows


LINE_INDICATOR_RE = re.compile(r"Lines (\d+)-(\d+)/(\d+)")


def reader_footers(snapshot):
    match = LINE_INDICATOR_RE.search(snapshot["lines"][-1])
    return match


class TuiTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.cache = MailCache(os.path.join(self.tempdir.name, "mail.db"))
        self.addCleanup(self.cache.close)
        self.fake_curses = FakeCurses()
        patcher = mock.patch.object(ui_curses, "curses", self.fake_curses)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _add(
        self,
        uid,
        subject=None,
        body=None,
        attachments=0,
        seen=0,
        sender=None,
    ):
        self.cache.upsert_headers(
            "INBOX",
            [
                {
                    "uid": str(uid),
                    "sender": sender
                    or "Sender {} <sender{}@example.com>".format(uid, uid),
                    "recipient": "User <user@example.com>",
                    "subject": subject or "Subject {}".format(uid),
                    "date_str": "Wed, 31 Dec 2026 10:00:00 +0500",
                    "seen": seen,
                }
            ],
        )
        if body is not None:
            self.cache.save_body("INBOX", uid, body, attachments)

    def _controller(
        self,
        offline=True,
        mark_seen=False,
        limit=50,
        initial_status="Updated 12:00:00",
    ):
        return MailController(
            cache=self.cache,
            client=None,
            mailbox="INBOX",
            limit=limit,
            mark_seen_on_open=mark_seen,
            offline=offline,
            initial_status=initial_status,
        )

    def _run(self, controller, events, height=40, width=100, encoding=None):
        screen = FakeScreen(events, height, width)
        app = MailTUI(controller)
        if encoding is None:
            app.run(screen)
        else:
            with mock.patch.object(
                ui_curses.locale,
                "getpreferredencoding",
                return_value=encoding,
            ):
                app.run(screen)
        self.assertFalse(app._running)
        return screen, app

    # -- list view -----------------------------------------------------
    def test_initial_list_view_highlight_and_chrome(self):
        for uid in (1, 2, 3):
            self._add(uid, body="Body {}".format(uid))
        controller = self._controller()
        screen, _app = self._run(controller, [ord("q")])
        self.assertEqual(len(screen.snapshots), 1)
        snapshot = screen.snapshots[0]
        top = snapshot["lines"][0]
        self.assertIn("pymail-lite", top)
        self.assertIn("INBOX", top)
        self.assertIn("3 loaded", top)
        self.assertIn("OFFLINE", top)
        self.assertIn("Updated 12:00:00", top)
        # Newest (UID 3) first, unread marker, sender and subject.
        row = snapshot["lines"][1]
        self.assertTrue(row.startswith("* "))
        self.assertIn("Sender 3", row)
        self.assertIn("Subject 3", row)
        self.assertIn("j/k", snapshot["lines"][-1])
        self.assertEqual(selected_rows(snapshot), [1])
        # Unselected rows are not reverse-highlighted.
        self.assertFalse(any(snapshot["attrs"][2]))
        self.assertTrue(all(attr & A_REVERSE for attr in snapshot["attrs"][0]))
        self.assertTrue(all(attr & A_REVERSE for attr in snapshot["attrs"][-1]))

    def test_list_navigation_and_page_scrolling(self):
        for uid in range(1, 16):
            self._add(uid)
        controller = self._controller()
        # 10-row terminal: 8 list rows for 15 messages, so selection scrolling
        # and page movement (by 8) are both exercised.
        events = [
            ord("G"),
            ord("k"),
            ord("g"),
            KEY_DOWN,
            KEY_NPAGE,
            KEY_PPAGE,
            ord("q"),
        ]
        screen, app = self._run(controller, events, height=10, width=100)
        # Snapshots: initial, after G, after k, after g, after Down, after
        # PgDn, after PgUp.
        self.assertEqual(len(screen.snapshots), 7)
        self.assertEqual(
            [selected_rows(s)[0] for s in screen.snapshots],
            [1, 8, 7, 1, 2, 8, 1],
        )
        # End selects the oldest message and scrolls the window down.
        self.assertIn("Subject 1", screen.snapshots[1]["lines"][8])
        # g returns to the newest message and the window to the top.
        self.assertIn("Subject 15", screen.snapshots[3]["lines"][1])
        # Selection moves to the last visible row after PageDown.
        self.assertEqual(controller.selected, 1)
        self.assertEqual(app.top, 1)

    def test_empty_mailbox_offline_message(self):
        controller = self._controller(offline=True)
        screen, _app = self._run(controller, [ord("q")])
        snapshot = screen.snapshots[0]
        joined = "\n".join(snapshot["lines"])
        self.assertIn("No messages loaded", joined)
        self.assertIn("Offline mode", joined)
        self.assertIn("0 loaded", snapshot["lines"][0])

    def test_offline_uncached_open_shows_error_and_stays_in_list(self):
        self._add(1, body=None)
        controller = self._controller(offline=True)
        screen, _app = self._run(controller, [KEY_ENTER, ord("q")])
        self.assertEqual(len(screen.snapshots), 2)
        self.assertEqual(controller.view, "list")
        self.assertIn(
            "Offline: message body is not cached",
            screen.snapshots[1]["lines"][0],
        )

    def test_all_list_open_keys_enter_reader(self):
        self._add(1, body="Cached body", subject="Open me")
        controller = self._controller()
        for key in (10, 13, KEY_ENTER, ord("l"), KEY_RIGHT):
            with self.subTest(key=key):
                screen, _app = self._run(
                    controller, [key, ord("q"), ord("q")]
                )
                self.assertGreaterEqual(len(screen.snapshots), 3)
                reader = screen.snapshots[1]
                self.assertIn("Subject: Open me", "\n".join(reader["lines"]))
                self.assertEqual(controller.view, "list")
                self.assertEqual(controller.selected, 0)

    # -- reader view ---------------------------------------------------
    def test_reader_shows_headers_sticky_body_and_marks_seen_locally(self):
        for uid in (1, 2, 3):
            self._add(
                uid,
                body="\n".join("Line {:03d}".format(i) for i in range(1, 81)),
                attachments=1 if uid == 3 else 0,
                seen=0,
            )
        controller = self._controller(mark_seen=True)
        screen, _app = self._run(controller, [KEY_ENTER, ord("q"), ord("q")])
        self.assertEqual(len(screen.snapshots), 3)
        list_before = screen.snapshots[0]
        reader = screen.snapshots[1]
        list_after = screen.snapshots[2]
        self.assertTrue(list_before["lines"][1].startswith("* "))

        reader_text = "\n".join(reader["lines"])
        self.assertIn("From: Sender 3 <sender3@example.com>", reader_text)
        self.assertIn("To: User <user@example.com>", reader_text)
        self.assertIn("Subject: Subject 3", reader_text)
        self.assertIn("Date: Wed, 31 Dec 2026", reader_text)
        self.assertIn("[Attachments present]", reader_text)
        self.assertIn("Line 001", reader_text)
        self.assertIn("Lines 1-", reader["lines"][-1])
        self.assertIn("j/k scroll", reader["lines"][-1])
        # Reader content has no reverse-highlighted "selection" row.
        self.assertEqual(selected_rows(reader), [])
        # Returning to the list shows the message as read (local cache update).
        self.assertTrue(list_after["lines"][1].startswith("  "))

    def test_reader_scrolling_lines_and_pages(self):
        body = "\n".join("Line {:03d}".format(i) for i in range(1, 201))
        self._add(1, body=body)
        controller = self._controller()
        events = [
            KEY_ENTER,
            ord(" "),
            ord(" "),
            ord("b"),
            ord("j"),
            ord("k"),
            ord("q"),
            ord("q"),
        ]
        screen, _app = self._run(controller, events, height=20, width=100)
        footers = []
        for snapshot in screen.snapshots:
            match = reader_footers(snapshot)
            if match is not None:
                footers.append(tuple(int(value) for value in match.groups()))
        self.assertEqual(len(footers), 6)
        first_start, first_end, total = footers[0]
        body_h = first_end - first_start + 1
        self.assertEqual(first_start, 1)
        self.assertEqual(total, 200)
        self.assertEqual(
            [entry[0] for entry in footers],
            [
                1,
                1 + body_h,
                1 + 2 * body_h,
                1 + body_h,
                2 + body_h,
                1 + body_h,
            ],
        )
        self.assertEqual(controller.view, "list")

    def test_reader_next_previous_switch_without_list(self):
        for uid in (1, 2, 3):
            self._add(uid, body="Body {}".format(uid))
        controller = self._controller()
        screen, _app = self._run(
            controller, [KEY_ENTER, ord("n"), ord("p"), ord("q"), ord("q")]
        )
        reader_texts = []
        for snapshot in screen.snapshots:
            if reader_footers(snapshot) is not None:
                reader_texts.append("\n".join(snapshot["lines"]))
        self.assertEqual(len(reader_texts), 3)
        self.assertIn("Subject: Subject 3", reader_texts[0])
        self.assertIn("Body 3", reader_texts[0])
        self.assertIn("Subject: Subject 2", reader_texts[1])
        self.assertIn("Body 2", reader_texts[1])
        self.assertIn("Subject: Subject 3", reader_texts[2])
        self.assertEqual(controller.view, "list")
        self.assertEqual(controller.selected, 0)

    def test_reader_return_keys(self):
        self._add(1, body="Cached body")
        controller = self._controller()
        for key in (ord("q"), ord("h"), KEY_LEFT, 27):
            with self.subTest(key=key):
                screen, app = self._run(
                    controller, [KEY_ENTER, key, ord("q")]
                )
                self.assertEqual(controller.view, "list")
                self.assertIsNone(app._reader_uid)
                self.assertIsNone(reader_footers(screen.snapshots[-1]))

    def test_reader_boundary_statuses(self):
        self._add(1, body="Cached body")
        controller = self._controller()
        screen, _app = self._run(
            controller, [KEY_ENTER, ord("n"), ord("p"), ord("q"), ord("q")]
        )
        reader_snapshots = [
            s for s in screen.snapshots if reader_footers(s) is not None
        ]
        self.assertEqual(len(reader_snapshots), 3)
        self.assertIn(
            "Already at last message", reader_snapshots[1]["lines"][0]
        )
        self.assertIn(
            "Already at first message", reader_snapshots[2]["lines"][0]
        )
        self.assertIn("Subject: Subject 1", "\n".join(reader_snapshots[2]["lines"]))

    # -- resizing and encoding ----------------------------------------
    def test_list_resize_via_event_and_silent_poll(self):
        for uid in range(1, 6):
            self._add(uid)
        for kind in ("resize", "silent"):
            with self.subTest(kind=kind):
                controller = self._controller()
                screen, _app = self._run(
                    controller,
                    [(kind, 24, 80), ord("j"), ord("q")],
                    height=40,
                    width=100,
                )
                self.assertGreaterEqual(len(screen.snapshots), 3)
                resized = screen.snapshots[1]
                self.assertEqual((resized["h"], resized["w"]), (24, 80))
                self.assertTrue(all(len(line) <= 80 for line in resized["lines"]))
                self.assertEqual(len(resized["lines"]), 24)
                self.assertEqual(selected_rows(resized), [1])
                self.assertTrue(
                    all(attr & A_REVERSE for attr in resized["attrs"][-1])
                )

    def test_reader_resize_rewraps_body_and_adapts_scrolling(self):
        self._add(1, body=("X" * 1000) + "\nend")
        for kind in ("resize", "silent"):
            with self.subTest(kind=kind):
                controller = self._controller()
                screen, _app = self._run(
                    controller,
                    [
                        KEY_ENTER,
                        (kind, 20, 60),
                        ord(" "),
                        ord("q"),
                        ord("q"),
                    ],
                    height=40,
                    width=100,
                )
                reader_snapshots = [
                    s for s in screen.snapshots if reader_footers(s) is not None
                ]
                self.assertEqual(len(reader_snapshots), 3)
                before, after_resize, after_page = reader_snapshots
                before_match = reader_footers(before)
                resized_match = reader_footers(after_resize)
                paged_match = reader_footers(after_page)
                self.assertEqual(resized_match.group(1), "1")
                # The 1000-char word wraps into more lines at 58 columns than
                # at 98 columns, so the total line count grows.
                self.assertGreater(
                    int(resized_match.group(3)), int(before_match.group(3))
                )
                self.assertGreater(int(paged_match.group(1)), 1)
                self.assertEqual(
                    (after_resize["h"], after_resize["w"]), (20, 60)
                )
                self.assertEqual(len(after_resize["lines"]), 20)
                self.assertTrue(
                    all(len(line) <= 60 for line in after_resize["lines"])
                )
                self.assertTrue(
                    all(len(line) <= 60 for line in after_page["lines"])
                )

    def test_ascii_locale_fallback_does_not_crash(self):
        self._add(
            1,
            subject="Привет",
            sender="Иван <ivan@example.com>",
            body="Тело письма",
        )
        controller = self._controller()
        screen, _app = self._run(
            controller,
            [KEY_ENTER, ord("q"), ord("q")],
            encoding="ascii",
        )
        for snapshot in screen.snapshots:
            for line in snapshot["lines"]:
                self.assertTrue(all(ord(char) < 128 for char in line))
        self.assertIn("??????", "\n".join(screen.snapshots[0]["lines"]))

    def test_widths_80_columns_are_usable(self):
        for uid in range(1, 30):
            self._add(uid, body="Body {}".format(uid))
        controller = self._controller()
        screen, _app = self._run(
            controller, [ord("G"), KEY_ENTER, ord("q"), ord("q")],
            height=24, width=80,
        )
        list_snapshot = screen.snapshots[0]
        self.assertTrue(all(len(line) <= 80 for line in list_snapshot["lines"]))
        reader_snapshots = [
            s for s in screen.snapshots if reader_footers(s) is not None
        ]
        self.assertEqual(len(reader_snapshots), 1)
        reader = reader_snapshots[0]
        self.assertTrue(all(len(line) <= 80 for line in reader["lines"]))
        self.assertIn("From:", "\n".join(reader["lines"]))
        self.assertIn("Lines 1-", reader["lines"][-1])

    def test_run_ui_entrypoint_wires_controller_and_wrapper(self):
        self._add(1, body="Entrypoint body")
        ui_curses.run_ui(
            cache=self.cache,
            client=None,
            mailbox="INBOX",
            limit=50,
            mark_seen_on_open=False,
            offline=True,
            initial_status="Offline mode",
        )
        screen = self.fake_curses.last_screen
        self.assertIsNotNone(screen)
        self.assertEqual(len(screen.snapshots), 1)
        top = screen.snapshots[0]["lines"][0]
        self.assertIn("pymail-lite", top)
        self.assertIn("1 loaded", top)
        self.assertIn("OFFLINE", top)
        self.assertIn("Offline mode", top)

    def test_run_ui_without_curses_raises_clean_ui_error(self):
        with mock.patch.object(ui_curses, "curses", None):
            with self.assertRaises(ui_curses.UiError) as caught:
                ui_curses.run_ui(
                    cache=self.cache,
                    client=None,
                    mailbox="INBOX",
                    limit=50,
                    mark_seen_on_open=False,
                    offline=True,
                )
        self.assertIn("windows-curses", str(caught.exception))
        self.assertIn("uv sync", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
