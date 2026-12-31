"""Drive the curses split-pane renderer with an in-memory fake screen.

The tests run on Windows too, where _curses is not available.  Wide screens
render the list and the selected message side by side; narrower screens stack
them vertically, and very small screens fall back to one active pane.
"""

import os
import re
import tempfile
import unittest
from collections import deque
from unittest import mock

import ui_curses
from cache import MailCache
from ui_curses import MailController, MailTUI, UNAVAILABLE_BODY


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


class FakeSetupCurses:
    """Just enough of the POSIX curses module to test setupterm probing."""

    class error(Exception):
        pass

    def __init__(self, valid_terms):
        self.valid_terms = set(valid_terms)
        self.calls = []

    def setupterm(self, term=None, fd=-1):
        self.calls.append(term)
        if term not in self.valid_terms:
            raise self.error("setupterm: could not find terminfo database")
        return 0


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


class RefreshClient:
    """Minimal online client used to exercise refresh-induced preview reloads."""

    def __init__(self, uids, headers):
        self.is_connected = True
        self.uids = list(uids)
        self.headers = headers
        self.body_requests = []

    def fetch_latest_uids(self, mailbox, limit):
        return self.uids[:limit]

    def fetch_headers(self, uids):
        wanted = {str(uid) for uid in uids}
        return [
            dict(item)
            for item in self.headers
            if str(item["uid"]) in wanted
        ]

    def fetch_message_body(self, uid, mark_seen=False):
        self.body_requests.append((str(uid), mark_seen))
        raise AssertionError("cached body should have been used")


LINE_INDICATOR_RE = re.compile(r"Lines (\d+)-(\d+)/(\d+)")


def reader_footers(snapshot):
    return LINE_INDICATOR_RE.search(snapshot["lines"][-1])


def snapshot_text(snapshot):
    return "\n".join(snapshot["lines"])


def pane_focus(snapshot):
    """Return (list_focused, reader_focused) from the pane-title attributes."""
    list_focused = None
    reader_focused = None
    for y, line in enumerate(snapshot["lines"]):
        if "LIST |" in line:
            start = line.index("LIST |")
            list_focused = all(
                attr & A_REVERSE
                for attr in snapshot["attrs"][y][start : start + 10]
            )
        if "READER |" in line:
            start = line.index("READER |")
            reader_focused = all(
                attr & A_REVERSE
                for attr in snapshot["attrs"][y][start : start + 10]
            )
    return list_focused, reader_focused


def line_index(snapshot, needle):
    for y, line in enumerate(snapshot["lines"]):
        if needle in line:
            return y
    raise AssertionError("{!r} not found on screen".format(needle))


def selected_left_row(snapshot, list_width, start_y=2):
    """Row whose list-pane cells are all reverse-highlighted."""
    for y in range(start_y, snapshot["h"] - 1):
        attrs = snapshot["attrs"][y][:list_width]
        if attrs and all(attr & A_REVERSE for attr in attrs):
            return y
    return None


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
        client=None,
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

    # -- split layouts -------------------------------------------------
    def test_columns_split_layout_and_automatic_preview(self):
        for uid in (1, 2, 3):
            self._add(uid, body="Body {}".format(uid))
        controller = self._controller()
        screen, app = self._run(controller, [ord("q")])
        self.assertEqual(len(screen.snapshots), 2)
        initial, final = screen.snapshots
        self.assertIn("Loading message...", snapshot_text(initial))

        top = final["lines"][0]
        self.assertIn("pymail-lite", top)
        self.assertIn("INBOX", top)
        self.assertIn("3 loaded", top)
        self.assertIn("OFFLINE", top)
        self.assertIn("Message 1/3", top)

        title = final["lines"][1]
        self.assertTrue(title.startswith("LIST | INBOX (3)"))
        self.assertEqual(title[48], "|")
        self.assertTrue(title[49:].startswith("READER | Message 1/3"))
        self.assertEqual(pane_focus(final), (True, False))

        # Selected list row is reverse-highlighted inside the left pane only.
        self.assertTrue(all(attr & A_REVERSE for attr in final["attrs"][2][:48]))
        self.assertFalse(any(attr & A_REVERSE for attr in final["attrs"][2][49:]))
        self.assertTrue(final["lines"][2].startswith("* "))
        self.assertIn("Subject 3", final["lines"][2][:48])

        reader_text = "\n".join(
            line[49:] for line in final["lines"][1 : final["h"] - 1]
        )
        self.assertIn("From: Sender 3 <sender3@example.com>", reader_text)
        self.assertIn("Subject: Subject 3", reader_text)
        self.assertIn("Body 3", reader_text)
        self.assertEqual(controller.view, "list")
        self.assertEqual(app._reader_uid, "3")

    def test_rows_split_on_eighty_columns(self):
        for uid in (1, 2):
            self._add(uid, body="Body {}".format(uid))
        controller = self._controller()
        screen, app = self._run(controller, [ord("q")], height=30, width=80)
        final = screen.snapshots[-1]
        self.assertEqual(app._layout_mode(), "rows")
        list_title_y = line_index(final, "LIST | INBOX (2)")
        reader_title_y = line_index(final, "READER | Message 1/2")
        self.assertEqual(list_title_y, 1)
        self.assertLess(list_title_y, reader_title_y)
        divider_y = next(
            y
            for y in range(list_title_y + 1, reader_title_y)
            if final["lines"][y].strip()
            and set(final["lines"][y].strip()) == {"-"}
        )
        self.assertGreater(divider_y, list_title_y)
        self.assertLess(divider_y, reader_title_y)
        list_row = final["lines"][list_title_y + 1]
        self.assertTrue(list_row.startswith("* "))
        self.assertIn("Subject 2", list_row)
        reader_text = "\n".join(final["lines"][reader_title_y + 1 :])
        self.assertIn("From: Sender 2 <sender2@example.com>", reader_text)
        self.assertIn("Subject: Subject 2", reader_text)
        self.assertIn("Body 2", reader_text)
        self.assertEqual(pane_focus(final), (True, False))
        self.assertTrue(all(len(line) <= 80 for line in final["lines"]))

    def test_small_terminal_falls_back_to_single_pane(self):
        self._add(1, body="Body 1", subject="Subject 1")
        controller = self._controller()
        screen, app = self._run(controller, [ord("q")], height=12, width=60)
        self.assertEqual(app._layout_mode(), "single")
        self.assertEqual(len(screen.snapshots), 1)
        text = snapshot_text(screen.snapshots[0])
        self.assertNotIn("LIST |", text)
        self.assertNotIn("From:", text)
        self.assertIn("Subject 1", text)
        self.assertIsNone(controller.reader_message)
        self.assertEqual(controller.view, "list")

        screen, app = self._run(
            controller, [KEY_ENTER, ord("q"), ord("q")], height=12, width=60
        )
        reader_snapshots = [
            snapshot
            for snapshot in screen.snapshots
            if "From:" in snapshot_text(snapshot)
        ]
        self.assertEqual(len(reader_snapshots), 1)
        reader_text = snapshot_text(reader_snapshots[0])
        self.assertNotIn("LIST |", reader_text)
        self.assertIn("Body 1", reader_text)
        self.assertEqual(controller.view, "list")
        self.assertEqual(app._reader_uid, "1")

    # -- preview follows the selection ---------------------------------
    def test_selection_changes_update_the_preview(self):
        for uid in (1, 2, 3):
            self._add(uid, body="Body {}".format(uid))
        controller = self._controller()
        screen, app = self._run(
            controller, [ord("j"), ord("j"), ord("k"), ord("q")]
        )
        self.assertEqual(len(screen.snapshots), 5)
        final = screen.snapshots[-1]
        self.assertIn("READER | Message 2/3", final["lines"][1])
        reader_text = "\n".join(
            line[49:] for line in final["lines"][1 : final["h"] - 1]
        )
        self.assertIn("Subject: Subject 2", reader_text)
        self.assertIn("Body 2", reader_text)
        self.assertNotIn("Body 3", reader_text)
        self.assertTrue(
            any(
                "READER | Message 3/3" in snapshot_text(snapshot)
                for snapshot in screen.snapshots
            )
        )
        self.assertEqual(controller.view, "list")
        self.assertEqual(controller.selected, 1)
        self.assertEqual(app._reader_uid, "2")
        self.assertEqual(pane_focus(final), (True, False))
        selected_y = selected_left_row(final, 48)
        self.assertEqual(selected_y, 3)
        self.assertIn("Subject 2", final["lines"][selected_y][:48])

    def test_open_and_return_keys_toggle_focus(self):
        self._add(1, body="Cached body", subject="Open me")
        controller = self._controller()

        for key in (10, 13, KEY_ENTER, ord("l"), KEY_RIGHT, ord("\t")):
            with self.subTest(open_key=key):
                screen, app = self._run(
                    controller, [key, ord("q"), ord("q")]
                )
                self.assertTrue(
                    any(
                        pane_focus(snapshot) == (False, True)
                        for snapshot in screen.snapshots
                    )
                )
                self.assertEqual(controller.view, "list")
                self.assertEqual(app._reader_uid, "1")
                self.assertEqual(pane_focus(screen.snapshots[-1]), (True, False))
                self.assertIn("From: Sender 1", snapshot_text(screen.snapshots[-1]))

        for key in (ord("q"), ord("h"), ord("\t"), KEY_LEFT, 27):
            with self.subTest(return_key=key):
                screen, app = self._run(
                    controller, [KEY_ENTER, key, ord("q")]
                )
                self.assertEqual(controller.view, "list")
                self.assertEqual(pane_focus(screen.snapshots[-1]), (True, False))
                self.assertIn("From: Sender 1", snapshot_text(screen.snapshots[-1]))
                self.assertEqual(app._reader_uid, "1")

    def test_reader_scrolling_uses_the_reader_pane_height(self):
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
        screen, app = self._run(controller, events)
        footers = []
        for snapshot in screen.snapshots:
            if pane_focus(snapshot) != (False, True):
                continue
            match = reader_footers(snapshot)
            self.assertIsNotNone(match)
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

    def test_reader_next_previous_and_boundaries(self):
        for uid in (1, 2, 3):
            self._add(uid, body="Body {}".format(uid))
        controller = self._controller()
        screen, app = self._run(
            controller, [KEY_ENTER, ord("n"), ord("p"), ord("q"), ord("q")]
        )
        reader_snapshots = [
            snapshot
            for snapshot in screen.snapshots
            if pane_focus(snapshot) == (False, True)
        ]
        self.assertEqual(len(reader_snapshots), 3)
        texts = [snapshot_text(snapshot) for snapshot in reader_snapshots]
        self.assertIn("Subject: Subject 3", texts[0])
        self.assertIn("Body 3", texts[0])
        self.assertIn("Subject: Subject 2", texts[1])
        self.assertIn("Body 2", texts[1])
        self.assertIn("Subject: Subject 3", texts[2])
        self.assertEqual(controller.view, "list")
        self.assertEqual(controller.selected, 0)

    def test_reader_boundaries(self):
        self._add(1, body="Cached body")
        controller = self._controller()
        screen, _app = self._run(
            controller, [KEY_ENTER, ord("n"), ord("p"), ord("q"), ord("q")]
        )
        reader_snapshots = [
            snapshot
            for snapshot in screen.snapshots
            if pane_focus(snapshot) == (False, True)
        ]
        self.assertEqual(len(reader_snapshots), 3)
        self.assertIn(
            "Already at last message", reader_snapshots[1]["lines"][0]
        )
        self.assertIn(
            "Already at first message", reader_snapshots[2]["lines"][0]
        )
        self.assertIn("Subject: Subject 1", snapshot_text(reader_snapshots[2]))

    def test_refresh_updates_list_and_reloads_preview(self):
        self._add(1, body="Body 1")
        self._add(2, body="Body 2")
        headers = [
            {
                "uid": "3",
                "sender": "Sender 3 <sender3@example.com>",
                "recipient": "User <user@example.com>",
                "subject": "Subject 3",
                "date_str": "Wed, 31 Dec 2026 10:00:00 +0500",
                "seen": 0,
            },
            {
                "uid": "2",
                "sender": "Sender 2 <sender2@example.com>",
                "recipient": "User <user@example.com>",
                "subject": "Subject 2",
                "date_str": "Wed, 31 Dec 2026 09:00:00 +0500",
                "seen": 0,
            },
        ]
        client = RefreshClient(["3", "2"], headers)
        controller = self._controller(offline=False, limit=2, client=client)
        screen, app = self._run(
            controller, [ord("j"), ord("r"), ord("q")]
        )
        self.assertEqual(
            [message["uid"] for message in controller.messages], ["3", "2"]
        )
        self.assertEqual(controller.selected, 1)
        self.assertEqual(app._reader_uid, "2")
        final = screen.snapshots[-1]
        text = snapshot_text(final)
        self.assertIn("READER | Message 2/2", text)
        self.assertIn("Subject: Subject 2", text)
        self.assertIn("Body 2", text)
        self.assertIn("2 loaded", final["lines"][0])
        self.assertEqual(client.body_requests, [])
        self.assertEqual(pane_focus(final), (True, False))

    def test_auto_preview_headers_attachments_and_mark_seen(self):
        for uid in (1, 2, 3):
            self._add(
                uid,
                body="\n".join("Line {:03d}".format(i) for i in range(1, 81)),
                attachments=1 if uid == 3 else 0,
                seen=0,
            )
        controller = self._controller(mark_seen=True)
        screen, _app = self._run(controller, [ord("q")])
        self.assertEqual(len(screen.snapshots), 2)
        final = screen.snapshots[-1]
        text = snapshot_text(final)
        self.assertIn("From: Sender 3 <sender3@example.com>", text)
        self.assertIn("To: User <user@example.com>", text)
        self.assertIn("Subject: Subject 3", text)
        self.assertIn("Date: Wed, 31 Dec 2026", text)
        self.assertIn("[Attachments present]", text)
        self.assertIn("Line 001", text)
        self.assertIn("Message 1/3", final["lines"][0])
        # The selected row is seen now; the selected message was previewed
        # offline and marked locally without any network request.
        self.assertTrue(final["lines"][2].startswith("  "))
        self.assertEqual(self.cache.get_headers("INBOX", 1)[0]["seen"], 1)
        self.assertEqual(pane_focus(final), (True, False))
        self.assertIsNone(reader_footers(final))

    def test_offline_uncached_preview_uses_placeholder(self):
        self._add(1, body=None)
        controller = self._controller()
        screen, _app = self._run(
            controller, [KEY_ENTER, ord("q")]
        )
        final = screen.snapshots[-1]
        self.assertEqual(controller.view, "list")
        self.assertEqual(controller.reader_body, UNAVAILABLE_BODY)
        self.assertEqual(controller.status, "Offline: message body is not cached")
        self.assertIn(UNAVAILABLE_BODY, snapshot_text(final))
        self.assertIn("Offline: message body is not cached", final["lines"][0])
        self.assertEqual(pane_focus(final), (True, False))
        self.assertIn("READER | Message 1/1", final["lines"][1])

    # -- resizing and encoding ----------------------------------------
    def test_resize_columns_rows_and_single_rewraps_reader(self):
        self._add(3, body=("X" * 1000) + "\nend", subject="Subject 3")
        controller = self._controller()
        events = [
            KEY_ENTER,
            ("resize", 24, 80),
            ord(" "),
            ("silent", 12, 60),
            ord("q"),
            ord("q"),
        ]
        screen, app = self._run(controller, events)

        columns_reader = next(
            snapshot
            for snapshot in screen.snapshots
            if (snapshot["h"], snapshot["w"]) == (40, 100)
            and pane_focus(snapshot) == (False, True)
        )
        rows_snapshots = [
            snapshot
            for snapshot in screen.snapshots
            if (snapshot["h"], snapshot["w"]) == (24, 80)
        ]
        self.assertTrue(rows_snapshots)
        rows = rows_snapshots[0]
        rows_text = snapshot_text(rows)
        self.assertIn("LIST | INBOX (1)", rows_text)
        self.assertIn("READER | Message 1/1", rows_text)
        self.assertEqual(pane_focus(rows), (False, True))
        self.assertTrue(all(len(line) <= 80 for line in rows["lines"]))
        self.assertEqual(len(rows["lines"]), 24)
        # Side-by-side reader is narrower (49 content columns) than the
        # stacked reader (78 columns), so the 1000-char word needs more lines.
        self.assertGreater(
            int(reader_footers(columns_reader).group(3)),
            int(reader_footers(rows).group(3)),
        )

        single_snapshots = [
            snapshot
            for snapshot in screen.snapshots
            if (snapshot["h"], snapshot["w"]) == (12, 60)
        ]
        self.assertEqual(len(single_snapshots), 2)
        single_reader, single_list = single_snapshots
        self.assertNotIn("LIST |", snapshot_text(single_reader))
        self.assertNotIn("READER |", snapshot_text(single_reader))
        self.assertIn("From:", snapshot_text(single_reader))
        self.assertIn("Subject: Subject 3", snapshot_text(single_reader))
        self.assertIn("X", snapshot_text(single_reader))
        self.assertIn("From:", snapshot_text(single_reader))
        self.assertNotIn("From:", snapshot_text(single_list))
        self.assertIn("Subject 3", snapshot_text(single_list))
        self.assertEqual(controller.view, "list")
        self.assertEqual(app._running, False)

    def test_resize_while_list_focused_keeps_preview_synced(self):
        for uid in range(1, 6):
            self._add(uid, body="Body {}".format(uid))
        controller = self._controller()
        screen, app = self._run(
            controller, [("silent", 24, 80), ord("j"), ord("q")]
        )
        resized_snapshots = [
            snapshot
            for snapshot in screen.snapshots
            if (snapshot["h"], snapshot["w"]) == (24, 80)
        ]
        self.assertGreaterEqual(len(resized_snapshots), 2)
        rows = resized_snapshots[0]
        self.assertIn("LIST | INBOX (5)", snapshot_text(rows))
        self.assertIn("READER | Message 1/5", snapshot_text(rows))
        self.assertEqual(pane_focus(rows), (True, False))
        self.assertEqual(selected_left_row(rows, 80), 2)
        final = screen.snapshots[-1]
        self.assertIn("READER | Message 2/5", snapshot_text(final))
        self.assertIn("Subject: Subject 4", snapshot_text(final))
        self.assertIn("Body 4", snapshot_text(final))
        self.assertEqual(controller.selected, 1)
        self.assertEqual(app._reader_uid, "4")
        self.assertTrue(all(len(line) <= 80 for line in final["lines"]))

    def test_ascii_locale_fallback_does_not_crash(self):
        self._add(
            1,
            subject="Привет",
            sender="Иван <ivan@example.com>",
            body="Тело письма",
        )
        controller = self._controller()
        screen, _app = self._run(
            controller, [ord("q")], encoding="ascii"
        )
        for snapshot in screen.snapshots:
            for line in snapshot["lines"]:
                self.assertTrue(all(ord(char) < 128 for char in line))
        self.assertIn("??????", snapshot_text(screen.snapshots[-1]))

    def test_eighty_columns_are_usable(self):
        for uid in range(1, 30):
            self._add(uid, body="Body {}".format(uid))
        controller = self._controller()
        screen, app = self._run(
            controller, [ord("G"), ord("q")], height=24, width=80
        )
        final = screen.snapshots[-1]
        text = snapshot_text(final)
        self.assertTrue(all(len(line) <= 80 for line in final["lines"]))
        self.assertEqual(len(final["lines"]), 24)
        self.assertIn("LIST | INBOX (29)", text)
        self.assertIn("READER | Message 29/29", text)
        self.assertIn("Subject: Subject 1", text)
        self.assertIn("Body 1", text)
        self.assertEqual(controller.selected, 28)
        self.assertEqual(app._reader_uid, "1")
        self.assertEqual(pane_focus(final), (True, False))

    # -- empty state, entry point --------------------------------------
    def test_empty_mailbox_in_split_mode(self):
        controller = self._controller(offline=True)
        screen, _app = self._run(controller, [ord("q")])
        self.assertEqual(len(screen.snapshots), 1)
        final = screen.snapshots[0]
        text = snapshot_text(final)
        self.assertIn("0 loaded", final["lines"][0])
        self.assertIn("LIST | INBOX (0)", text)
        self.assertIn("READER | (no message)", text)
        self.assertIn("No messages loaded", text)
        self.assertEqual(pane_focus(final), (True, False))
        self.assertIsNone(controller.reader_message)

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
        self.assertGreaterEqual(len(screen.snapshots), 2)
        final = screen.snapshots[-1]
        text = snapshot_text(final)
        self.assertIn("pymail-lite", final["lines"][0])
        self.assertIn("1 loaded", final["lines"][0])
        self.assertIn("OFFLINE", final["lines"][0])
        self.assertIn("LIST | INBOX (1)", text)
        self.assertIn("READER | Message 1/1", text)
        self.assertIn("Subject: Subject 1", text)
        self.assertNotIn("Traceback", text)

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


class TerminalSetupTests(unittest.TestCase):
    """Linux/uv terminfo discovery and TERM fallback logic, platform-neutral."""

    def _prepare(self, fake_curses, environment, name="posix"):
        with mock.patch.object(ui_curses.os, "name", name), mock.patch.object(
            ui_curses, "curses", fake_curses
        ), mock.patch.object(
            ui_curses, "_ensure_bundled_terminfo", return_value=False
        ):
            with mock.patch.dict(os.environ, environment, clear=False):
                chosen = ui_curses.prepare_terminal()
                return chosen, dict(os.environ)

    def test_valid_term_is_not_changed(self):
        fake = FakeSetupCurses({"xterm-256color"})
        chosen, environment = self._prepare(
            fake,
            {
                "TERM": "xterm-256color",
                "TERMINFO": "",
                "TERMINFO_DIRS": "",
            },
        )
        self.assertEqual(chosen, "xterm-256color")
        self.assertEqual(environment["TERM"], "xterm-256color")
        self.assertEqual(fake.calls, ["xterm-256color"])

    def test_invalid_term_falls_back_to_xterm(self):
        fake = FakeSetupCurses({"xterm"})
        chosen, environment = self._prepare(
            fake,
            {"TERM": "not-a-real-term", "TERMINFO": "", "TERMINFO_DIRS": ""},
        )
        self.assertEqual(chosen, "xterm")
        self.assertEqual(environment["TERM"], "xterm")
        self.assertEqual(
            fake.calls,
            ["not-a-real-term", "xterm-256color", "xterm"],
        )

    def test_missing_term_uses_known_fallback(self):
        fake = FakeSetupCurses({"xterm-256color"})
        chosen, environment = self._prepare(
            fake,
            {"TERM": "", "TERMINFO": "", "TERMINFO_DIRS": ""},
        )
        self.assertEqual(chosen, "xterm-256color")
        self.assertEqual(environment["TERM"], "xterm-256color")
        self.assertEqual(fake.calls[0], "xterm-256color")

    def test_no_usable_term_raises_actionable_error(self):
        fake = FakeSetupCurses(set())
        with mock.patch.object(ui_curses.os, "name", "posix"), mock.patch.object(
            ui_curses, "curses", fake
        ), mock.patch.object(
            ui_curses, "_ensure_bundled_terminfo", return_value=False
        ):
            with mock.patch.dict(
                os.environ,
                {"TERM": "broken", "TERMINFO": "", "TERMINFO_DIRS": ""},
                clear=False,
            ):
                with self.assertRaises(ui_curses.UiError) as caught:
                    ui_curses.prepare_terminal()
        message = str(caught.exception)
        self.assertIn("TERM=broken", message)
        self.assertIn("ncurses-base", message)
        self.assertIn("setupterm", message)
        self.assertIn("TERM=xterm-256color", message)

    def test_windows_skips_terminfo_probing(self):
        fake = FakeSetupCurses(set())
        chosen, environment = self._prepare(
            fake, {"TERM": "whatever"}, name="nt"
        )
        self.assertIsNone(chosen)
        self.assertEqual(environment["TERM"], "whatever")
        self.assertEqual(fake.calls, [])

    def test_bundled_terminfo_directory_is_detected(self):
        with tempfile.TemporaryDirectory() as tempdir:
            venv = os.path.join(tempdir, "venv")
            base = os.path.join(tempdir, "python")
            bundled = os.path.join(base, "share", "terminfo")
            os.makedirs(bundled)
            dirs = ui_curses._bundled_terminfo_dirs([venv, base])
        package_dir = os.path.join(
            os.path.dirname(os.path.abspath(ui_curses.__file__)), "terminfo"
        )
        self.assertIn(bundled, dirs)
        self.assertIn(package_dir, dirs)

    def test_packaged_fallback_terminfo_entries_exist(self):
        package_dir = os.path.join(
            os.path.dirname(os.path.abspath(ui_curses.__file__)), "terminfo"
        )
        for relative in (
            "a/ansi",
            "g/gnome-256color",
            "l/linux",
            "s/screen-256color",
            "t/tmux-256color",
            "v/vt100",
            "x/xterm",
            "x/xterm-256color",
        ):
            self.assertTrue(
                os.path.isfile(os.path.join(package_dir, relative)),
                relative,
            )
        # The packaged database is used even when no interpreter database
        # exists under the supplied prefixes.
        self.assertIn(
            package_dir, ui_curses._bundled_terminfo_dirs([])
        )

    def test_bundled_terminfo_is_appended_to_existing_search_path(self):
        bundled = os.path.join("somewhere", "share", "terminfo")
        with mock.patch.object(
            ui_curses, "_bundled_terminfo_dirs", return_value=[bundled]
        ), mock.patch.dict(
            os.environ, {"TERMINFO_DIRS": "CUSTOM"}, clear=False
        ):
            changed = ui_curses._ensure_bundled_terminfo()
            entries = os.environ["TERMINFO_DIRS"].split(os.pathsep)
        self.assertTrue(changed)
        self.assertEqual(entries[0], "CUSTOM")
        self.assertIn(bundled, entries)

    def test_bundled_terminfo_is_used_when_search_path_is_unset(self):
        bundled = os.path.join("somewhere", "share", "terminfo")
        with mock.patch.object(
            ui_curses, "_bundled_terminfo_dirs", return_value=[bundled]
        ), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TERMINFO_DIRS", None)
            changed = ui_curses._ensure_bundled_terminfo()
            entries = os.environ["TERMINFO_DIRS"].split(os.pathsep)
        self.assertTrue(changed)
        self.assertIn(bundled, entries)

    def test_no_bundled_terminfo_leaves_environment_untouched(self):
        with mock.patch.object(
            ui_curses, "_bundled_terminfo_dirs", return_value=[]
        ), mock.patch.dict(
            os.environ, {"TERMINFO_DIRS": "CUSTOM"}, clear=False
        ):
            changed = ui_curses._ensure_bundled_terminfo()
            value = os.environ["TERMINFO_DIRS"]
        self.assertFalse(changed)
        self.assertEqual(value, "CUSTOM")


if __name__ == "__main__":
    unittest.main()
