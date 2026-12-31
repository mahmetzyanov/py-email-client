"""Curses UI and curses-independent mail controller for pymail-lite.

The controller contains all cache/network decisions and is covered by unit
tests.  :class:`MailTUI` only renders its state and maps keys to controller
actions.  ``curses`` is imported optionally so pure helpers/controller can be
imported and tested on platforms without that module (for example Windows).
"""

import locale
import sys
import textwrap
from datetime import datetime
from email.utils import parseaddr, parsedate_to_datetime

from cache import CacheError
from imap_client import ImapError
from parser_loader import load_parser_module


_parser = load_parser_module()
EMPTY_BODY = _parser.EMPTY_BODY
clean_inline_text = _parser.clean_inline_text
sanitize_terminal_text = _parser.sanitize_terminal_text

try:  # pragma: no cover - availability differs by platform
    import curses
except ImportError:  # pragma: no cover
    curses = None


class UiError(Exception):
    """Raised when the terminal UI cannot be started or maintained."""


def curses_available():
    return curses is not None


# ---------------------------------------------------------------------------
# Pure terminal/text helpers (no curses state, easy to unit-test)
# ---------------------------------------------------------------------------


def short_error_text(exc, limit=240):
    """Return a sanitized single-line error, truncated to *limit* characters."""
    if exc is None:
        return "unknown error"
    try:
        text = clean_inline_text(str(exc))
    except Exception:
        text = ""
    if not text:
        text = exc.__class__.__name__
    limit = max(1, int(limit))
    if len(text) > limit:
        if limit <= 3:
            text = text[:limit]
        else:
            text = text[: limit - 3].rstrip() + "..."
    return text


def single_line_text(text):
    """Remove controls/newlines/tabs while preserving intentional spacing."""
    text = sanitize_terminal_text(text)
    return text.replace("\t", " ").replace("\n", " ").strip()


def fit_text(text, width, pad=False, ellipsis=False):
    """Cut *text* to *width* terminal cells (single line, terminal-safe)."""
    width = max(0, int(width))
    text = single_line_text(text)
    if len(text) > width:
        if ellipsis and width > 3:
            text = text[: width - 3].rstrip() + "..."
        else:
            text = text[:width]
    if pad and len(text) < width:
        text = text.ljust(width)
    return text


def make_encodable(text, encoding):
    """Replace characters the terminal's locale encoding cannot represent."""
    encoding = encoding or "ascii"
    try:
        return text.encode(encoding, "replace").decode(encoding, "replace")
    except (LookupError, UnicodeError):
        return text.encode("ascii", "replace").decode("ascii")


def _flag(value):
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


def format_date_short(date_str, now=None):
    """Format a Date header compactly; fall back to the raw header text."""
    raw = clean_inline_text(date_str)
    if not raw:
        return "--"
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        return raw
    if parsed is None:
        return raw
    try:
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone()
        current = now or datetime.now()
        if parsed.year == current.year:
            return parsed.strftime("%m-%d %H:%M")
        return parsed.strftime("%Y-%m-%d")
    except (ValueError, OverflowError, OSError):
        return raw


def sender_for_list(sender):
    """Prefer a display name over the full ``Name <address>`` header."""
    raw = clean_inline_text(sender)
    if not raw:
        return ""
    try:
        name, address = parseaddr(raw)
    except Exception:
        return raw
    return clean_inline_text(name) or clean_inline_text(address) or raw


def format_message_row(message, width, now=None):
    """Build one list row: ``[status] [date] | [sender] | [subject]``.

    The returned string has no trailing padding but is never longer than
    *width*.  Leading spaces are significant (read status), so this function
    slices the final row instead of stripping it.
    """
    width = max(1, int(width))
    message = message or {}
    mark = " " if _flag(message.get("seen")) else "*"
    subject = clean_inline_text(message.get("subject")) or "(no subject)"
    sender = sender_for_list(message.get("sender")) or "(unknown sender)"
    date_text = format_date_short(message.get("date_str"), now=now)

    if width >= 48:
        date_w = 12
        sender_w = max(8, min(28, width // 4))
        subject_w = max(1, width - 2 - date_w - 3 - sender_w - 3)
        row = "{} {} | {} | {}".format(
            mark,
            fit_text(date_text, date_w, pad=True),
            fit_text(sender, sender_w, pad=True),
            fit_text(subject, subject_w),
        )
    elif width >= 26:
        sender_w = max(8, min(18, width // 3))
        subject_w = max(1, width - 2 - sender_w - 3)
        row = "{} {} | {}".format(
            mark,
            fit_text(sender, sender_w, pad=True),
            fit_text(subject, subject_w),
        )
    else:
        subject_w = max(1, width - 2)
        row = "{} {}".format(mark, fit_text(subject, subject_w))
    return row[:width]


def _wrap_simple(text, width):
    """Wrap plain text without preserving indentation (used by headers)."""
    width = max(1, int(width))
    lines = []
    for logical in text.split("\n"):
        if not logical.strip():
            lines.append("")
            continue
        wrapper = textwrap.TextWrapper(
            width=width,
            break_long_words=True,
            break_on_hyphens=False,
            replace_whitespace=False,
            drop_whitespace=True,
        )
        try:
            wrapped = wrapper.wrap(logical)
        except ValueError:
            wrapped = [logical]
        lines.extend(wrapped or [""])
    return lines or [""]


def wrap_body(text, width):
    """Wrap a message body for a column width, preserving blank lines/indent.

    Every returned line is at most *width* characters.  The caller normally
    passes ``max(1, cols - 2)`` so that one column of margin remains on each
    side.  Empty input yields the placeholder line.
    """
    width = max(1, int(width))
    text = sanitize_terminal_text(text)
    if not text.strip():
        return [EMPTY_BODY]

    lines = []
    for raw_line in text.split("\n"):
        expanded = raw_line.expandtabs(4)
        if not expanded.strip():
            lines.append("")
            continue
        content = expanded.lstrip(" ")
        indent = expanded[: len(expanded) - len(content)]
        if len(indent) >= width:
            # Keep at least one cell for content on absurdly narrow screens.
            indent = indent[: width - 1]
        wrapper = textwrap.TextWrapper(
            width=width,
            initial_indent=indent,
            subsequent_indent=indent,
            break_long_words=True,
            break_on_hyphens=False,
            replace_whitespace=False,
            drop_whitespace=True,
        )
        try:
            wrapped = wrapper.wrap(content)
        except ValueError:
            wrapped = [indent + content]
        lines.extend(wrapped or [""])
    return lines or [EMPTY_BODY]


def wrap_header_field(label, value, width, max_lines=2, placeholder="(unknown)"):
    """Wrap one ``Label: value`` header, returning ``[(line, bold_prefix_len)]``.

    Field values are limited to *max_lines* (with an ellipsis) so a huge
    subject cannot consume the whole reader view.
    """
    width = max(1, int(width))
    max_lines = max(1, int(max_lines))
    label_text = clean_inline_text(label) or "?"
    value_text = clean_inline_text(value) or placeholder
    prefix = label_text + ": "

    if width <= len(prefix) + 1:
        lines = _wrap_simple(prefix + value_text, width)
        result = []
        for index, line in enumerate(lines):
            bold = min(len(prefix), len(line)) if index == 0 else 0
            result.append((line, bold))
    else:
        wrapper = textwrap.TextWrapper(
            width=width,
            initial_indent=prefix,
            subsequent_indent=" " * len(prefix),
            break_long_words=True,
            break_on_hyphens=False,
            replace_whitespace=False,
            drop_whitespace=True,
        )
        try:
            lines = wrapper.wrap(value_text) or [prefix.rstrip()]
        except ValueError:
            lines = _wrap_simple(prefix + value_text, width)
        result = []
        for index, line in enumerate(lines):
            bold = min(len(prefix), len(line)) if index == 0 else 0
            result.append((line, bold))

    if len(result) > max_lines:
        result = result[:max_lines]
        line, bold = result[-1]
        if width > 3:
            if len(line) > width - 3:
                # Replace the tail of a full-width line with an ellipsis.
                cut = line[: width - 3] + "..."
            else:
                # The retained line is shorter than the width because the
                # following wrapped line was dropped.
                cut = line + "..."
        else:
            cut = line[:width]
        result[-1] = (cut, min(bold, len(cut)))
    return result


def build_reader_header_lines(message, width):
    """Return sticky reader header lines as ``[(text, bold_prefix_len)]``."""
    width = max(1, int(width))
    message = message or {}
    lines = []
    fields = (
        ("From", message.get("sender"), 2, "(unknown sender)"),
        ("To", message.get("recipient"), 2, "(unknown recipient)"),
        ("Date", message.get("date_str"), 2, "(unknown date)"),
        ("Subject", message.get("subject"), 3, "(no subject)"),
    )
    for label, value, max_lines, placeholder in fields:
        lines.extend(
            wrap_header_field(
                label,
                value,
                width,
                max_lines=max_lines,
                placeholder=placeholder,
            )
        )
    if _flag(message.get("has_attachments")):
        indicator = "[Attachments present]"
        wrapped = _wrap_simple(indicator, width)
        for index, line in enumerate(wrapped):
            lines.append((line, len(line) if index == 0 else 0))
    lines.append(("-" * width, 0))
    return lines


def _center_line(text, width):
    text = fit_text(text, width)
    if len(text) >= width:
        return text
    pad = (width - len(text)) // 2
    return " " * pad + text


# ---------------------------------------------------------------------------
# Controller: no curses imports or calls in this class
# ---------------------------------------------------------------------------


class MailController:
    """Mail state and cache/network decisions shared by the curses renderer."""

    def __init__(
        self,
        cache,
        client,
        mailbox,
        limit,
        mark_seen_on_open,
        offline=False,
        initial_status=None,
    ):
        self.cache = cache
        self.client = client
        self.mailbox = mailbox
        self.limit = limit
        self.mark_seen_on_open = bool(mark_seen_on_open)
        self.offline = bool(offline)
        # Cache errors here happen before curses starts and are handled by
        # main.py, which can print a normal error message.
        self.messages = self.cache.get_headers(self.mailbox, self.limit)
        self.selected = 0
        self.view = "list"
        self.reader_message = None
        self.reader_body = EMPTY_BODY
        if initial_status:
            self.status = str(initial_status)
        elif self.offline:
            self.status = "Offline mode"
        else:
            self.status = "Ready"

    @property
    def is_online(self):
        return (
            not self.offline
            and self.client is not None
            and bool(self.client.is_connected)
        )

    # -- refresh -------------------------------------------------------
    def refresh(self):
        """Fetch the latest headers and replace the in-memory list.

        The old list is kept if any step fails.  The selection follows the
        same UID if it is still present after the refresh.
        """
        if self.offline:
            self.status = "Offline mode: refresh disabled"
            return False
        if self.client is None:
            self.status = (
                "Cannot refresh: IMAP password/credentials are not available"
            )
            return False

        self.status = "Refreshing..."
        old_uid = None
        if self.messages and 0 <= self.selected < len(self.messages):
            old_uid = str(self.messages[self.selected].get("uid", ""))

        try:
            uids = self.client.fetch_latest_uids(self.mailbox, self.limit)
            headers = self.client.fetch_headers(uids) if uids else []
            self.cache.upsert_headers(self.mailbox, headers)
            messages = self.cache.get_headers(self.mailbox, self.limit)
        except (ImapError, CacheError) as exc:
            self.status = "Refresh failed: " + short_error_text(exc)
            return False

        self.messages = messages
        if old_uid:
            new_selected = None
            for index, message in enumerate(messages):
                if str(message.get("uid", "")) == old_uid:
                    new_selected = index
                    break
            if new_selected is not None:
                self.selected = new_selected
            else:
                self.selected = min(
                    self.selected, max(0, len(messages) - 1)
                )
        else:
            self.selected = 0
        if not messages:
            self.selected = 0
        self.status = "Updated " + datetime.now().strftime("%H:%M:%S")
        return True

    # -- reader --------------------------------------------------------
    def open_index(self, index):
        """Open a message from cache, or lazily fetch it if it is not cached.

        Returns True only when the reader view was entered.  On any failure
        the previous view/selection is preserved and ``status`` explains why.
        Cached bodies never cause a network call, even when the client is
        online.
        """
        if not isinstance(index, int) or not 0 <= index < len(self.messages):
            self.status = "No message selected"
            return False
        message = self.messages[index]
        uid = str(message.get("uid", "") or "")
        if not uid:
            self.status = "Error: selected message has no UID"
            return False
        if not self.offline:
            self.status = "Loading message..."

        try:
            body = self.cache.get_body(self.mailbox, uid)
        except CacheError as exc:
            self.status = "Cache error: " + short_error_text(exc)
            return False

        warning = None
        if body is None:
            if self.offline:
                self.status = "Offline: message body is not cached"
                return False
            if self.client is None:
                self.status = (
                    "Cannot load message: IMAP password/credentials are not available"
                )
                return False
            try:
                body, has_attachments = self.client.fetch_message_body(
                    uid, mark_seen=self.mark_seen_on_open
                )
            except ImapError as exc:
                self.status = "Open failed: " + short_error_text(exc)
                return False

            attachment_flag = 1 if has_attachments else 0
            message["has_attachments"] = attachment_flag
            if self.mark_seen_on_open:
                # BODY[] already changed the flag on the server.
                message["seen"] = 1
            try:
                self.cache.save_body(
                    self.mailbox, uid, body, attachment_flag
                )
            except CacheError as exc:
                warning = "Cache save failed: " + short_error_text(exc)
            if self.mark_seen_on_open:
                try:
                    self.cache.mark_seen(self.mailbox, uid, 1)
                except CacheError as exc:
                    if warning is None:
                        warning = "Cache update failed: " + short_error_text(exc)
        else:
            # Cache hit: no IMAP request.  Still honour mark_seen_on_open
            # locally so the list reflects the read state immediately.
            if self.mark_seen_on_open and not _flag(message.get("seen")):
                try:
                    self.cache.mark_seen(self.mailbox, uid, 1)
                    message["seen"] = 1
                except CacheError as exc:
                    warning = "Cache update failed: " + short_error_text(exc)

        self.selected = index
        self.view = "reader"
        self.reader_message = dict(message)
        self.reader_body = body if body else EMPTY_BODY
        self.status = "Message {}/{}".format(index + 1, len(self.messages))
        if warning:
            self.status += " | " + warning
        return True

    def move_reader(self, delta):
        """Switch to the next/previous message without returning to the list."""
        if not self.messages:
            self.status = "No messages"
            return False
        target = self.selected + int(delta)
        if target < 0:
            self.status = "Already at first message"
            return False
        if target >= len(self.messages):
            self.status = "Already at last message"
            return False
        return self.open_index(target)

    def return_to_list(self):
        if self.view != "reader":
            return False
        self.view = "list"
        return True


# ---------------------------------------------------------------------------
# Curses renderer
# ---------------------------------------------------------------------------


class MailTUI:
    """Two-view curses UI (list + reader) around :class:`MailController`."""

    POLL_MS = 500

    def __init__(self, controller):
        self.controller = controller
        self.stdscr = None
        self.h = 0
        self.w = 0
        self.encoding = "ascii"
        self._last_size = (0, 0)
        self.top = 0
        self.reader_scroll = 0
        self.reader_body_lines = []
        self.reader_header_lines = []
        self.reader_width = None
        self._reader_uid = None
        self._running = True

    # -- lifecycle -----------------------------------------------------
    def run(self, stdscr):
        self.stdscr = stdscr
        self._init_screen()
        self._read_size()
        # Normally the controller starts in list view.  If a caller already
        # opened a message, build the reader's wrapped state before first draw.
        self._sync_reader("list", None)
        while self._running:
            try:
                self._draw()
            except curses.error:
                # A resize race can make drawing fail transiently.  Recompute
                # the size and repaint; never let it escape curses.wrapper.
                self._handle_resize()
                continue

            try:
                key = self.stdscr.getch()
            except curses.error:
                if self._size_changed():
                    self._handle_resize()
                continue

            if key == -1:
                # Periodically confirm the geometry even if the terminal did
                # not deliver KEY_RESIZE (narrow/legacy curses implementations).
                if self._size_changed():
                    self._handle_resize()
                continue

            if key == curses.KEY_RESIZE or self._size_changed():
                self._handle_resize()
                continue

            try:
                self._handle_key(key)
            except (CacheError, ImapError) as exc:
                self.controller.status = "Error: " + short_error_text(exc)
            except Exception as exc:
                # Never dump a traceback into the curses screen.  Keep the UI
                # alive and show a one-line explanation instead.
                self.controller.status = "Error: " + short_error_text(exc)

    def _init_screen(self):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        try:
            self.stdscr.keypad(True)
        except curses.error:
            pass
        try:
            self.stdscr.timeout(self.POLL_MS)
        except curses.error:
            pass
        try:
            self.encoding = (
                locale.getpreferredencoding(False)
                or getattr(sys.stdout, "encoding", None)
                or "ascii"
            )
        except Exception:
            self.encoding = "ascii"

    def _read_size(self):
        try:
            height, width = self.stdscr.getmaxyx()
        except curses.error:
            return False
        self.h, self.w = height, width
        self._last_size = (height, width)
        return True

    def _size_changed(self):
        try:
            return self.stdscr.getmaxyx() != (self.h, self.w)
        except curses.error:
            return False

    def _handle_resize(self):
        if hasattr(curses, "update_lines_cols"):
            try:
                curses.update_lines_cols()
            except (curses.error, AttributeError):
                pass
        self._read_size()
        try:
            self.stdscr.clearok(True)
        except curses.error:
            pass
        if self.controller.view == "reader":
            self._rewrap_reader()
            self._clamp_reader_scroll()

    # -- geometry ------------------------------------------------------
    def _content_area(self):
        top_h = 1 if self.h >= 1 else 0
        bottom_h = 1 if self.h >= 2 else 0
        return top_h, max(0, self.h - top_h - bottom_h)

    def _reader_layout(self):
        """Return ``(content_top, content_h, header_h, body_h)``."""
        content_top, content_h = self._content_area()
        header_h = 0
        if self.controller.view == "reader" and content_h > 0:
            if content_h >= 2:
                # Reserve at least one line for the body so a tall header can
                # never make the reader's content completely invisible.
                header_h = min(len(self.reader_header_lines), content_h - 1)
            else:
                header_h = 0
        body_h = max(0, content_h - header_h)
        return content_top, content_h, header_h, body_h

    def _list_rows(self):
        return self._content_area()[1]

    def _reader_body_height(self):
        return self._reader_layout()[3]

    def _rewrap_reader(self):
        message = self.controller.reader_message
        if message is None:
            self.reader_header_lines = []
            self.reader_body_lines = []
            self.reader_width = None
            return
        width = max(1, self.w - 2)
        self.reader_header_lines = build_reader_header_lines(message, width)
        self.reader_body_lines = wrap_body(self.controller.reader_body, width)
        self.reader_width = width

    def _clamp_reader_scroll(self):
        body_h = self._reader_body_height()
        max_scroll = max(0, len(self.reader_body_lines) - body_h)
        if self.reader_scroll < 0:
            self.reader_scroll = 0
        elif self.reader_scroll > max_scroll:
            self.reader_scroll = max_scroll

    def _ensure_selection_visible(self, rows):
        messages = self.controller.messages
        if not messages:
            self.controller.selected = 0
            self.top = 0
            return
        self.controller.selected = max(
            0, min(self.controller.selected, len(messages) - 1)
        )
        if rows <= 0:
            self.top = 0
            return
        if self.controller.selected < self.top:
            self.top = self.controller.selected
        elif self.controller.selected >= self.top + rows:
            self.top = self.controller.selected - rows + 1
        self.top = max(0, min(self.top, max(0, len(messages) - rows)))

    # -- key handling --------------------------------------------------
    def _handle_key(self, key):
        controller = self.controller
        previous_view = controller.view
        previous_uid = self._reader_uid
        if controller.view == "list":
            self._handle_list_key(key)
        else:
            self._handle_reader_key(key)
        self._sync_reader(previous_view, previous_uid)

    def _handle_list_key(self, key):
        controller = self.controller
        messages = controller.messages
        rows = max(1, self._list_rows())

        if key in (ord("j"), curses.KEY_DOWN):
            if messages:
                controller.selected = min(
                    len(messages) - 1, controller.selected + 1
                )
        elif key in (ord("k"), curses.KEY_UP):
            controller.selected = max(0, controller.selected - 1)
        elif key in (ord("g"), curses.KEY_HOME):
            controller.selected = 0
        elif key in (ord("G"), curses.KEY_END):
            controller.selected = max(0, len(messages) - 1)
        elif key == curses.KEY_NPAGE:
            if messages:
                controller.selected = min(
                    len(messages) - 1, controller.selected + rows
                )
        elif key == curses.KEY_PPAGE:
            controller.selected = max(0, controller.selected - rows)
        elif key in (
            curses.KEY_ENTER,
            10,
            13,
            ord("l"),
            curses.KEY_RIGHT,
        ):
            if messages:
                index = max(0, min(controller.selected, len(messages) - 1))
                self._open_with_loading(index)
            else:
                controller.status = "No messages to open"
        elif key == ord("r"):
            self._refresh_with_loading()
        elif key == ord("q"):
            self._running = False

    def _handle_reader_key(self, key):
        controller = self.controller
        if key in (ord("j"), curses.KEY_DOWN):
            self._scroll_reader(1)
        elif key in (ord("k"), curses.KEY_UP):
            self._scroll_reader(-1)
        elif key in (ord(" "), curses.KEY_NPAGE):
            self._scroll_reader(self._reader_body_height())
        elif key in (ord("b"), curses.KEY_PPAGE):
            self._scroll_reader(-self._reader_body_height())
        elif key == ord("n"):
            if controller.selected + 1 < len(controller.messages):
                self._announce_loading("Loading next message...")
            controller.move_reader(1)
        elif key == ord("p"):
            if controller.selected > 0:
                self._announce_loading("Loading previous message...")
            controller.move_reader(-1)
        elif key in (ord("q"), ord("h"), curses.KEY_LEFT, 27):
            controller.return_to_list()

    def _sync_reader(self, previous_view, previous_uid):
        controller = self.controller
        if controller.view == "reader" and controller.reader_message is not None:
            uid = str(controller.reader_message.get("uid", ""))
            if self._reader_uid != uid or previous_view != "reader":
                self._reader_uid = uid
                self.reader_scroll = 0
                self._rewrap_reader()
            # A failed next/previous keeps the same message and scroll offset.
        else:
            self._reader_uid = None
            self.reader_header_lines = []
            self.reader_body_lines = []
            self.reader_width = None
            self.reader_scroll = 0

    def _scroll_reader(self, delta):
        if not self.reader_body_lines:
            return
        body_h = self._reader_body_height()
        max_scroll = max(0, len(self.reader_body_lines) - body_h)
        target = self.reader_scroll + int(delta)
        self.reader_scroll = max(0, min(max_scroll, target))

    def _announce_loading(self, message):
        """Show a status line before a potentially blocking network call."""
        if self.controller.offline:
            return
        self.controller.status = message
        try:
            self._draw()
        except curses.error:
            pass

    def _open_with_loading(self, index):
        if not self.controller.offline:
            self._announce_loading("Loading message...")
        self.controller.open_index(index)

    def _refresh_with_loading(self):
        if not self.controller.offline and self.controller.client is not None:
            self._announce_loading("Refreshing...")
        self.controller.refresh()

    # -- drawing -------------------------------------------------------
    def _put(self, y, x, text, attr=0, max_width=None):
        """Write one clipped line; curses errors at screen edges are ignored."""
        if self.stdscr is None or self.h <= 0 or self.w <= 0:
            return
        if y < 0 or y >= self.h or x < 0 or x >= self.w:
            return
        limit = self.w - x if max_width is None else min(max_width, self.w - x)
        if limit <= 0:
            return
        try:
            safe = sanitize_terminal_text(text)
            # Single-line rendering only: newlines/tabs would move the cursor
            # and break the layout.  All intended tabs are expanded earlier.
            if "\n" in safe or "\t" in safe:
                safe = safe.replace("\t", "    ").replace("\n", " ")
            safe = make_encodable(safe, self.encoding)
            if len(safe) > limit:
                safe = safe[:limit]
            self.stdscr.addnstr(y, x, safe, limit, attr)
        except (curses.error, UnicodeError):
            pass

    def _draw(self):
        if self.stdscr is None or self.w <= 0 or self.h <= 0:
            return
        self.stdscr.erase()
        if self.h >= 1:
            self._draw_top_bar()
        if self.h >= 2:
            self._draw_bottom_bar()
        if self.h >= 3:
            if self.controller.view == "list":
                self._draw_list()
            else:
                self._draw_reader()
        self.stdscr.refresh()

    def _draw_top_bar(self):
        controller = self.controller
        state = "ONLINE" if controller.is_online else "OFFLINE"
        text = "pymail-lite | {} | {} loaded | {} | {}".format(
            clean_inline_text(controller.mailbox),
            len(controller.messages),
            state,
            clean_inline_text(controller.status),
        )
        row = fit_text(text, self.w, pad=True)
        self._put(0, 0, row, curses.A_REVERSE)

    def _draw_bottom_bar(self):
        if self.controller.view == "list":
            hints = (
                "j/k g/G PgUp/PgDn move | Enter open | r refresh | q quit"
            )
        else:
            body_h = self._reader_body_height()
            total = len(self.reader_body_lines)
            if total <= 0:
                indicator = "Lines 0/0 (0%)"
            elif body_h <= 0:
                indicator = "Lines 0/{} (0%)".format(total)
            else:
                last = min(total, self.reader_scroll + body_h)
                percent = (last * 100) // total
                indicator = "Lines {}-{}/{} ({}%)".format(
                    self.reader_scroll + 1, last, total, percent
                )
            hints = (
                indicator
                + " | j/k scroll | Space/b page | n/p next/prev | q list"
            )
        row = fit_text(hints, self.w, pad=True)
        self._put(self.h - 1, 0, row, curses.A_REVERSE)

    def _draw_list(self):
        controller = self.controller
        content_top, content_h = self._content_area()
        self._ensure_selection_visible(content_h)
        messages = controller.messages
        if not messages:
            lines = ["No messages loaded"]
            if controller.offline:
                lines.append("Offline mode - showing cached mail only.")
            elif controller.client is None:
                lines.append("IMAP password is not available.")
            elif controller.is_online:
                lines.append("Press r to refresh.")
            else:
                lines.append("Not connected - press r to retry.")
            start = content_top + max(0, (content_h - len(lines)) // 2)
            for offset, line in enumerate(lines):
                if offset >= content_h:
                    break
                self._put(
                    start + offset,
                    0,
                    _center_line(line, self.w),
                    0,
                    self.w,
                )
            return

        for row_index in range(content_h):
            message_index = self.top + row_index
            if message_index >= len(messages):
                break
            row = format_message_row(messages[message_index], self.w)
            if len(row) < self.w:
                row = row + " " * (self.w - len(row))
            attr = (
                curses.A_REVERSE
                if message_index == controller.selected
                else 0
            )
            self._put(content_top + row_index, 0, row, attr, self.w)

    def _draw_reader(self):
        message = self.controller.reader_message
        if message is None:
            return
        content_top, _content_h, header_h, body_h = self._reader_layout()
        self._clamp_reader_scroll()
        width = max(1, self.w - 2)
        x = 1 if self.w >= 3 else 0

        header_limit = min(header_h, len(self.reader_header_lines))
        for index in range(header_limit):
            line, bold = self.reader_header_lines[index]
            line = line[:width]
            y = content_top + index
            label = line[: min(bold, len(line))]
            rest = line[len(label) :]
            if label:
                self._put(y, x, label, curses.A_BOLD, width)
            if rest:
                self._put(y, x + len(label), rest, 0, width - len(label))

        body_top = content_top + header_h
        for row_index in range(body_h):
            line_index = self.reader_scroll + row_index
            if line_index >= len(self.reader_body_lines):
                break
            self._put(
                body_top + row_index,
                x,
                self.reader_body_lines[line_index],
                0,
                width,
            )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def run_ui(
    *,
    cache,
    client,
    mailbox,
    limit,
    mark_seen_on_open,
    offline=False,
    initial_status=None,
):
    """Run the curses application; restores the terminal via curses.wrapper."""
    if curses is None:
        raise UiError(
            "The Python curses module is not available on this system. "
            "Install a Python build with curses support (standard on antiX/Debian)."
        )

    controller = MailController(
        cache=cache,
        client=client,
        mailbox=mailbox,
        limit=limit,
        mark_seen_on_open=mark_seen_on_open,
        offline=offline,
        initial_status=initial_status,
    )
    app = MailTUI(controller)
    try:
        curses.wrapper(app.run)
    except KeyboardInterrupt:
        raise
    except curses.error as exc:
        raise UiError("Terminal error: " + short_error_text(exc)) from exc
