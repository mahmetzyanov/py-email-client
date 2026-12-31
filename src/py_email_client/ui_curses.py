"""Curses UI and curses-independent mail controller for pymail-lite.

The controller contains all cache/network decisions and is covered by unit
tests.  :class:`MailTUI` only renders its state and maps keys to controller
actions.  ``curses`` is imported optionally so pure helpers/controller can be
imported and tested on platforms without that module (for example Windows).
"""

import locale
import os
import sys
import textwrap
from datetime import datetime
from email.utils import parseaddr, parsedate_to_datetime

from .cache import CacheError
from .imap_client import ImapError
from .parser import EMPTY_BODY, clean_inline_text, sanitize_terminal_text


UNAVAILABLE_BODY = "(message body unavailable)"

# Split orientation thresholds.  100 columns is the minimum target terminal;
# narrower terminals get stacked panes, and very small screens fall back to a
# single active pane so the UI stays usable.
SPLIT_COLUMNS_MIN_WIDTH = 100
SPLIT_COLUMNS_MIN_HEIGHT = 12
SPLIT_ROWS_MIN_WIDTH = 40
SPLIT_ROWS_MIN_HEIGHT = 16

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


def _bundled_terminfo_dirs(prefixes=None):
    """Locate interpreter- and application-provided terminfo databases.

    uv-managed CPython builds bundle their own terminfo files under
    ``<prefix>/share/terminfo``, but ncurses cannot discover a relocatable
    database on its own.  A venv has a different ``sys.prefix`` from the
    interpreter, so both prefixes are checked.  The application also ships a
    small fallback database for common terminals, for minimal systems where
    neither the interpreter nor the OS provides one.
    """
    if prefixes is None:
        prefixes = (
            getattr(sys, "prefix", None),
            getattr(sys, "base_prefix", None),
        )
    found = []
    seen_prefixes = set()
    for prefix in prefixes:
        if not prefix:
            continue
        normalized = os.path.normcase(os.path.abspath(prefix))
        if normalized in seen_prefixes:
            continue
        seen_prefixes.add(normalized)
        for relative in (("share", "terminfo"), ("lib", "terminfo")):
            path = os.path.join(prefix, *relative)
            if os.path.isdir(path) and path not in found:
                found.append(path)
    package_dir = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "terminfo"
    )
    if os.path.isdir(package_dir) and package_dir not in found:
        found.append(package_dir)
    return found


def _ensure_bundled_terminfo():
    """Expose interpreter-bundled terminfo through TERMINFO_DIRS.

    Existing user entries are preserved.  When TERMINFO_DIRS is unset, the
    normal system directories are added explicitly so that replacing the
    default search path does not hide entries installed by the OS.  Returns
    True when the environment was changed.
    """
    bundled = _bundled_terminfo_dirs()
    if not bundled:
        return False
    current = os.environ.get("TERMINFO_DIRS", "")
    if current:
        entries = current.split(os.pathsep)
    else:
        entries = []
        for path in (
            "/etc/terminfo",
            "/lib/terminfo",
            "/usr/share/terminfo",
            "/usr/lib/terminfo",
        ):
            if os.path.isdir(path) and path not in entries:
                entries.append(path)
    changed = False
    for path in bundled:
        if path not in entries:
            entries.append(path)
            changed = True
    if not changed:
        return False
    value = os.pathsep.join(entries)
    if value == current:
        return False
    os.environ["TERMINFO_DIRS"] = value
    return True


def _terminal_candidates():
    """Return TERM values to try, starting with the user-provided value."""
    current = (os.environ.get("TERM") or "").strip()
    candidates = []
    if current:
        candidates.append(current)
    for term in (
        "xterm-256color",
        "xterm",
        "screen-256color",
        "screen",
        "linux",
        "vt100",
        "ansi",
    ):
        if term not in candidates:
            candidates.append(term)
    return candidates


def _terminal_failure_message(detail=None):
    """Build an actionable message for a missing/invalid terminfo database."""
    term = os.environ.get("TERM") or "(unset)"
    message = (
        "Cannot initialize the terminal: no usable terminfo entry was found "
        "for TERM={}".format(term)
    )
    if detail:
        message += " ({})".format(short_error_text(detail, 120))
    message += (
        ". Install the terminfo database (Debian/antiX/Ubuntu: sudo apt-get "
        "install ncurses-base ncurses-term) and run from a real terminal with "
        "TERM set, for example: TERM=xterm-256color uv run pymail-lite."
    )
    if os.environ.get("TERMINFO") or os.environ.get("TERMINFO_DIRS"):
        message += (
            " If TERMINFO or TERMINFO_DIRS is set manually, check that it "
            "points to a valid terminfo directory."
        )
    return message


def prepare_terminal():
    """Make a usable terminfo/TERM available before curses starts.

    On POSIX systems the curses module needs a compiled terminfo entry both
    to initialize the screen and to decode keys.  uv-managed Pythons ship a
    database that ncurses does not search automatically, and non-interactive
    launchers sometimes omit TERM.  This function adds the bundled database
    to TERMINFO_DIRS and selects a working fallback TERM when necessary.
    Returns the selected TERM, or None when the current platform/curses module
    does not expose setupterm (notably windows-curses).
    """
    if os.name == "nt" or curses is None:
        return None
    setupterm = getattr(curses, "setupterm", None)
    if setupterm is None:
        return None
    _ensure_bundled_terminfo()
    last_detail = None
    for term in _terminal_candidates():
        try:
            setupterm(term=term)
        except (curses.error, OSError, UnicodeError) as exc:
            last_detail = str(exc) or exc.__class__.__name__
            continue
        if os.environ.get("TERM") != term:
            os.environ["TERM"] = term
        return term
    raise UiError(_terminal_failure_message(last_detail))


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
    def open_index(self, index, focus=True):
        """Load a message from cache, or lazily fetch it if it is not cached.

        ``focus=True`` (the default) opens the message for reading and moves
        keyboard focus to the reader.  ``focus=False`` loads the same data for
        the split preview pane while leaving focus in the list.  On a focus
        failure the previous view/selection is preserved; a preview failure
        keeps the pane aligned with the list selection and shows a placeholder
        body while ``status`` explains the reason.  Cached bodies never cause a
        network call, even when the client is online.
        """
        ok = self._open_index(index, focus)
        if not ok and not focus:
            if isinstance(index, int) and 0 <= index < len(self.messages):
                self.selected = index
                self.reader_message = dict(self.messages[index])
                self.reader_body = UNAVAILABLE_BODY
        return ok

    def _open_index(self, index, focus):
        """Implementation of :meth:`open_index`; returns True on success."""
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
        if focus:
            self.view = "reader"
        self.reader_message = dict(message)
        self.reader_body = body if body else EMPTY_BODY
        self.status = "Message {}/{}".format(index + 1, len(self.messages))
        if warning:
            self.status += " | " + warning
        return True

    def clear_reader(self):
        """Forget the displayed message (for example after the list is empty)."""
        self.reader_message = None
        self.reader_body = EMPTY_BODY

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
    """Split-pane curses UI (list + reader) around :class:`MailController`."""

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
        self._reader_signature = None
        self._pending_preview = False
        self._running = True

    # -- lifecycle -----------------------------------------------------
    def run(self, stdscr):
        self.stdscr = stdscr
        self._init_screen()
        self._read_size()
        self._sync_reader()
        if (
            self._layout_mode() != "single"
            and self.controller.messages
            and not self._preview_matches_selection()
        ):
            self._pending_preview = True
        while self._running:
            try:
                self._draw()
            except curses.error:
                # A resize race can make drawing fail transiently.  Recompute
                # the size and repaint; never let it escape curses.wrapper.
                self._handle_resize()
                continue

            if self._pending_preview:
                # Initial/resize previews are loaded only after the UI has
                # painted, so the user sees the list immediately.  The same
                # controller path is used for key-driven previews.
                self._pending_preview = False
                if (
                    self._layout_mode() != "single"
                    and self.controller.messages
                ):
                    self._preview_selected(announce=True)
                    self._sync_reader()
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
        if self.controller.reader_message is not None:
            self._rewrap_reader()
            self._clamp_reader_scroll()
        if (
            self._layout_mode() != "single"
            and self.controller.messages
            and not self._preview_matches_selection()
        ):
            self._pending_preview = True

    # -- geometry ------------------------------------------------------
    def _content_area(self):
        top_h = 1 if self.h >= 1 else 0
        bottom_h = 1 if self.h >= 2 else 0
        return top_h, max(0, self.h - top_h - bottom_h)

    def _layout_mode(self):
        """Return ``columns``, ``rows`` or ``single`` for the current size."""
        if (
            self.w >= SPLIT_COLUMNS_MIN_WIDTH
            and self.h >= SPLIT_COLUMNS_MIN_HEIGHT
        ):
            return "columns"
        if (
            self.w >= SPLIT_ROWS_MIN_WIDTH
            and self.h >= SPLIT_ROWS_MIN_HEIGHT
        ):
            return "rows"
        return "single"

    def _pane_layout(self):
        """Return pane rectangles and title positions for the current mode.

        Coordinates are absolute screen cells.  ``list_h`` is the number of
        list rows available after the pane title; ``reader_h`` is the reader
        area available after its pane title (it still contains the sticky
        message headers and the body).
        """
        content_top, content_h = self._content_area()
        mode = self._layout_mode()
        layout = {
            "mode": mode,
            "content_top": content_top,
            "content_h": content_h,
            "divider_kind": None,
            "divider_x": None,
            "divider_y": None,
            "divider_h": 0,
        }

        if mode == "columns":
            list_w = max(48, min(60, (self.w * 2) // 5))
            reader_x = list_w + 1
            reader_w = max(0, self.w - reader_x)
            body_h = max(0, content_h - 1)
            layout.update(
                {
                    "list_title": (0, content_top, list_w),
                    "list_x": 0,
                    "list_y": content_top + 1,
                    "list_w": list_w,
                    "list_h": body_h,
                    "reader_title": (reader_x, content_top, reader_w),
                    "reader_x": reader_x,
                    "reader_y": content_top + 1,
                    "reader_w": reader_w,
                    "reader_h": body_h,
                    "divider_kind": "columns",
                    "divider_x": list_w,
                    "divider_y": content_top,
                    "divider_h": content_h,
                }
            )
        elif mode == "rows":
            list_h = max(4, (content_h * 2) // 5)
            list_h = min(list_h, max(0, content_h - 3))
            divider_y = content_top + list_h
            reader_title_y = divider_y + 1
            layout.update(
                {
                    "list_title": (0, content_top, self.w),
                    "list_x": 0,
                    "list_y": content_top + 1,
                    "list_w": self.w,
                    "list_h": max(0, list_h - 1),
                    "reader_title": (0, reader_title_y, self.w),
                    "reader_x": 0,
                    "reader_y": reader_title_y + 1,
                    "reader_w": self.w,
                    "reader_h": max(0, content_h - list_h - 2),
                    "divider_kind": "rows",
                    "divider_x": 0,
                    "divider_y": divider_y,
                    "divider_h": 1,
                }
            )
        else:
            layout.update(
                {
                    "list_title": None,
                    "list_x": 0,
                    "list_y": content_top,
                    "list_w": self.w,
                    "list_h": content_h,
                    "reader_title": None,
                    "reader_x": 0,
                    "reader_y": content_top,
                    "reader_w": self.w,
                    "reader_h": content_h,
                }
            )
        return layout

    def _reader_header_body(self, available_h):
        """Split an available reader height into sticky header and body rows."""
        available_h = max(0, available_h)
        header_h = 0
        if (
            self.controller.reader_message is not None
            and available_h >= 2
        ):
            # Reserve at least one line for the body so a tall header can
            # never make the message text completely invisible.
            header_h = min(len(self.reader_header_lines), available_h - 1)
        return header_h, max(0, available_h - header_h)

    def _list_rows(self):
        return max(1, self._pane_layout()["list_h"])

    def _reader_body_height(self):
        layout = self._pane_layout()
        return self._reader_header_body(layout["reader_h"])[1]

    def _preview_matches_selection(self):
        """True when the preview pane already belongs to the selected message."""
        controller = self.controller
        if not controller.messages:
            return controller.reader_message is None
        if controller.reader_message is None:
            return False
        index = max(0, min(controller.selected, len(controller.messages) - 1))
        selected_uid = str(controller.messages[index].get("uid", ""))
        reader_uid = str(controller.reader_message.get("uid", ""))
        return bool(selected_uid) and selected_uid == reader_uid

    def _rewrap_reader(self):
        message = self.controller.reader_message
        if message is None:
            self.reader_header_lines = []
            self.reader_body_lines = []
            self.reader_width = None
            return
        width = max(1, self._pane_layout()["reader_w"] - 2)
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
        if self.controller.view == "list":
            self._handle_list_key(key)
        else:
            self._handle_reader_key(key)
        self._sync_reader()

    def _handle_list_key(self, key):
        controller = self.controller
        messages = controller.messages
        rows = self._list_rows()
        previous_selected = controller.selected
        moved = False

        if key in (ord("j"), curses.KEY_DOWN):
            if messages:
                controller.selected = min(
                    len(messages) - 1, controller.selected + 1
                )
            moved = True
        elif key in (ord("k"), curses.KEY_UP):
            controller.selected = max(0, controller.selected - 1)
            moved = True
        elif key in (ord("g"), curses.KEY_HOME):
            controller.selected = 0
            moved = True
        elif key in (ord("G"), curses.KEY_END):
            controller.selected = max(0, len(messages) - 1)
            moved = True
        elif key == curses.KEY_NPAGE:
            if messages:
                controller.selected = min(
                    len(messages) - 1, controller.selected + rows
                )
            moved = True
        elif key == curses.KEY_PPAGE:
            controller.selected = max(0, controller.selected - rows)
            moved = True
        elif key in (
            curses.KEY_ENTER,
            10,
            13,
            ord("l"),
            ord("\t"),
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

        if moved and controller.selected != previous_selected:
            # Keep the preview in sync with the highlighted row.  In the
            # single-pane fallback the hidden message is loaded only when the
            # user actually moves focus into the reader.
            self._preview_selected(announce=True)

    def _preview_selected(self, announce=True):
        """Load the selected message body for the preview pane, if visible."""
        controller = self.controller
        if self._layout_mode() == "single" or not controller.messages:
            return False
        index = max(0, min(controller.selected, len(controller.messages) - 1))
        if announce and not controller.offline:
            self._announce_loading("Loading message...")
        return controller.open_index(index, focus=False)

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
        elif key in (
            ord("q"),
            ord("h"),
            ord("\t"),
            curses.KEY_LEFT,
            27,
        ):
            controller.return_to_list()

    def _reader_signature_for(self, message):
        return (
            str(message.get("uid", "")),
            self.controller.reader_body,
            message.get("sender"),
            message.get("recipient"),
            message.get("subject"),
            message.get("date_str"),
            message.get("has_attachments"),
        )

    def _sync_reader(self):
        controller = self.controller
        message = controller.reader_message
        if message is None:
            self._reader_uid = None
            self._reader_signature = None
            self.reader_header_lines = []
            self.reader_body_lines = []
            self.reader_width = None
            self.reader_scroll = 0
            return

        signature = self._reader_signature_for(message)
        if signature != self._reader_signature:
            old_uid = self._reader_uid
            old_body = (
                self._reader_signature[1]
                if self._reader_signature is not None
                else None
            )
            new_uid = signature[0]
            self._reader_uid = new_uid
            self._reader_signature = signature
            if old_uid != new_uid or old_body != signature[1]:
                self.reader_scroll = 0
            self._rewrap_reader()
            self._clamp_reader_scroll()
        elif self.reader_width != max(
            1, self._pane_layout()["reader_w"] - 2
        ):
            # A resize between two _sync_reader() calls.
            self._rewrap_reader()
            self._clamp_reader_scroll()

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
        self.controller.open_index(index, focus=True)

    def _refresh_with_loading(self):
        if not self.controller.offline and self.controller.client is not None:
            self._announce_loading("Refreshing...")
        self.controller.refresh()
        if not self.controller.messages:
            self.controller.clear_reader()
            self._pending_preview = False
        elif (
            self._layout_mode() != "single"
            and not self._preview_matches_selection()
        ):
            self._pending_preview = True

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
        layout = self._pane_layout()
        if layout["content_h"] > 0:
            if layout["mode"] == "single":
                if self.controller.view == "list":
                    self._draw_list_pane(layout)
                else:
                    self._draw_reader_pane(layout)
            else:
                self._draw_split_chrome(layout)
                self._draw_list_pane(layout)
                self._draw_reader_pane(layout)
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

    def _draw_split_chrome(self, layout):
        """Draw pane titles and the divider between the two panes."""
        mode = layout["mode"]
        if mode == "columns":
            for y in range(
                layout["divider_y"],
                layout["divider_y"] + layout["divider_h"],
            ):
                self._put(
                    y,
                    layout["divider_x"],
                    "|",
                    curses.A_BOLD,
                    1,
                )
        elif mode == "rows":
            self._put(
                layout["divider_y"],
                0,
                "-" * self.w,
                curses.A_BOLD,
                self.w,
            )

        if layout["list_title"] is not None:
            x, y, width = layout["list_title"]
            self._draw_pane_title(
                x,
                y,
                width,
                self._list_title_text(),
                self.controller.view == "list",
            )
        if layout["reader_title"] is not None:
            x, y, width = layout["reader_title"]
            self._draw_pane_title(
                x,
                y,
                width,
                self._reader_title_text(),
                self.controller.view == "reader",
            )

    def _draw_pane_title(self, x, y, width, text, focused):
        attr = curses.A_REVERSE if focused else curses.A_BOLD
        self._put(y, x, fit_text(text, width, pad=True), attr, width)

    def _list_title_text(self):
        controller = self.controller
        return "LIST | {} ({})".format(
            clean_inline_text(controller.mailbox),
            len(controller.messages),
        )

    def _reader_title_text(self):
        controller = self.controller
        if not controller.messages:
            return "READER | (no message)"
        index = max(
            0, min(controller.selected, len(controller.messages) - 1)
        )
        return "READER | Message {}/{}".format(
            index + 1, len(controller.messages)
        )

    def _draw_bottom_bar(self):
        if self.controller.view == "list":
            hints = (
                "j/k g/G PgUp/PgDn move | Enter/Tab read | r refresh | q quit"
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
                + " | j/k scroll | Space/b page | n/p next/prev | q/Tab list"
            )
        row = fit_text(hints, self.w, pad=True)
        self._put(self.h - 1, 0, row, curses.A_REVERSE)

    def _draw_list_pane(self, layout):
        controller = self.controller
        if layout["mode"] == "single" and controller.view != "list":
            return
        list_x = layout["list_x"]
        list_y = layout["list_y"]
        list_w = layout["list_w"]
        list_h = layout["list_h"]
        if list_w <= 0 or list_h <= 0:
            return

        self._ensure_selection_visible(list_h)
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
            start = list_y + max(0, (list_h - len(lines)) // 2)
            for offset, line in enumerate(lines):
                if offset >= list_h:
                    break
                self._put(
                    start + offset,
                    list_x,
                    _center_line(line, list_w),
                    0,
                    list_w,
                )
            return

        for row_index in range(list_h):
            message_index = self.top + row_index
            if message_index >= len(messages):
                break
            row = format_message_row(messages[message_index], list_w)
            if len(row) < list_w:
                row = row + " " * (list_w - len(row))
            attr = (
                curses.A_REVERSE
                if message_index == controller.selected
                else 0
            )
            self._put(
                list_y + row_index, list_x, row, attr, list_w
            )

    def _draw_reader_pane(self, layout):
        controller = self.controller
        if layout["mode"] == "single" and controller.view != "reader":
            return
        reader_x = layout["reader_x"]
        reader_y = layout["reader_y"]
        reader_w = layout["reader_w"]
        reader_h = layout["reader_h"]
        if reader_w <= 0 or reader_h <= 0:
            return

        message = controller.reader_message
        if message is None:
            lines = (
                ["Loading message..."]
                if controller.messages
                else ["No messages loaded"]
            )
            start = reader_y + max(0, (reader_h - len(lines)) // 2)
            for offset, line in enumerate(lines):
                if offset >= reader_h:
                    break
                self._put(
                    start + offset,
                    reader_x,
                    _center_line(line, reader_w),
                    0,
                    reader_w,
                )
            return

        header_h, body_h = self._reader_header_body(reader_h)
        self._clamp_reader_scroll()
        width = max(1, reader_w - 2)
        x = reader_x + (1 if reader_w >= 3 else 0)

        header_limit = min(header_h, len(self.reader_header_lines))
        for index in range(header_limit):
            line, bold = self.reader_header_lines[index]
            line = line[:width]
            y = reader_y + index
            label = line[: min(bold, len(line))]
            rest = line[len(label) :]
            if label:
                self._put(y, x, label, curses.A_BOLD, width)
            if rest:
                self._put(y, x + len(label), rest, 0, width - len(label))

        body_top = reader_y + header_h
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
            "The curses module is not available. On Windows run through uv "
            "(uv sync, then uv run pymail-lite) to install windows-curses; "
            "on Linux use a Python build with curses support."
        )

    prepare_terminal()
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
        detail = short_error_text(exc)
        lowered = detail.lower()
        if "setupterm" in lowered or "terminfo" in lowered:
            raise UiError(_terminal_failure_message(detail)) from exc
        raise UiError("Terminal error: " + detail) from exc
