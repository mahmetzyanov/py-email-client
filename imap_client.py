"""Minimal IMAP4 over SSL client with cached-friendly, lazy operations."""

import imaplib
import re
import socket
import ssl

from parser_loader import load_parser_module


_parser = load_parser_module()
clean_inline_text = _parser.clean_inline_text
extract_body = _parser.extract_body
parse_headers = _parser.parse_headers


HEADER_FETCH_COMMAND = (
    "(BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)] FLAGS)"
)
HEADER_BATCH_SIZE = 50

_UID_RE = re.compile(rb"\bUID\s+(\d+)", re.IGNORECASE)
_FLAGS_RE = re.compile(rb"\bFLAGS\s*\(([^)]*)\)", re.IGNORECASE)
_BODY_SECTION_RE = re.compile(rb"\bBODY(?:\.PEEK)?\[", re.IGNORECASE)


class ImapError(Exception):
    """User-facing IMAP failure; never contains credentials or tracebacks."""


def _short(text, limit=240):
    text = str(text)
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3].rstrip() + "..."


def _error_detail(exc):
    """Turn any exception into a short, single-line, terminal-safe message."""
    if exc is None:
        return "unknown error"
    try:
        argument = exc.args[0] if getattr(exc, "args", None) else None
        if isinstance(argument, (bytes, bytearray, memoryview)):
            text = clean_inline_text(bytes(argument))
        else:
            text = clean_inline_text(str(exc))
    except Exception:
        text = ""
    if not text:
        text = exc.__class__.__name__
    return _short(text)


def _response_reason(data):
    """Extract a readable reason from an imaplib response tuple."""
    parts = []
    for item in data or ():
        if isinstance(item, (bytes, bytearray, memoryview)):
            parts.append(bytes(item).decode("utf-8", errors="replace"))
        elif isinstance(item, str):
            parts.append(item)
        elif isinstance(item, tuple):
            for sub in item:
                if isinstance(sub, (bytes, bytearray, memoryview)):
                    parts.append(bytes(sub).decode("utf-8", errors="replace"))
                elif isinstance(sub, str):
                    parts.append(sub)
    return _short(clean_inline_text(" ".join(parts)), 200)


def _normalize_uid(uid):
    """Validate an IMAP UID and return its canonical decimal string."""
    text = str(uid).strip()
    if len(text) > 20 or not re.fullmatch(r"[0-9]+", text):
        raise ImapError("Invalid message UID: {!r}".format(uid))
    try:
        number = int(text)
    except (ValueError, OverflowError):
        raise ImapError("Invalid message UID: {!r}".format(uid)) from None
    if number <= 0:
        raise ImapError("Invalid message UID: {!r}".format(uid))
    return str(number)


def _decode_meta(meta):
    if isinstance(meta, str):
        return meta.encode("utf-8", errors="replace")
    if isinstance(meta, (bytes, bytearray, memoryview)):
        return bytes(meta)
    return None


def parse_header_fetch_response(data, ordered_uids=None):
    """Parse ``UID FETCH`` header responses into cache-ready dicts.

    ``imaplib`` returns lists containing tuples of ``(metadata, literal)``.
    Metadata can be split across several response elements, so flags are
    merged per UID before headers are decoded.
    """
    merged = {}
    for item in data or ():
        meta = None
        literal = None
        if isinstance(item, tuple):
            if not item:
                continue
            meta = item[0]
            if len(item) > 1:
                literal = item[1]
        else:
            meta = item

        meta_bytes = _decode_meta(meta)
        if not meta_bytes:
            continue
        match = _UID_RE.search(meta_bytes)
        if match is None:
            continue
        digits = match.group(1)
        if len(digits) > 20:
            # UIDs are 32-bit in IMAP.  A huge digit string must not trigger
            # Python's integer-conversion limit or waste memory.
            continue
        uid = str(int(digits.decode("ascii")))
        entry = merged.get(uid)
        if entry is None:
            entry = {"headers": None, "flags": None}
            merged[uid] = entry

        flags_match = _FLAGS_RE.search(meta_bytes)
        if flags_match is not None:
            entry["flags"] = flags_match.group(1)
        if isinstance(literal, (bytes, bytearray, memoryview)):
            entry["headers"] = bytes(literal)

    records = {}
    for uid, entry in merged.items():
        if entry["headers"] is None:
            # A section without a literal is either an unsolicited FLAGS
            # response or a malformed entry.  Never replace cached headers
            # with blanks because of it.
            continue
        record = {"uid": uid}
        record.update(parse_headers(entry["headers"]))
        if entry["flags"] is not None:
            # RFC 3501 flag names are case-insensitive.
            record["seen"] = 1 if b"\\seen" in entry["flags"].lower() else 0
        records[uid] = record

    if ordered_uids is not None:
        return [records[uid] for uid in ordered_uids if uid in records]
    return [records[uid] for uid in sorted(records, key=lambda value: int(value))]


def extract_body_literal(data, uid):
    """Return the message literal belonging to *uid* from a FETCH response."""
    wanted = int(uid)
    preferred = []
    fallback = []
    for item in data or ():
        if not isinstance(item, tuple) or len(item) < 2:
            continue
        meta = _decode_meta(item[0]) or b""
        literal = item[1]
        if not isinstance(literal, (bytes, bytearray, memoryview)):
            continue
        match = _UID_RE.search(meta)
        if match is None or len(match.group(1)) > 20:
            continue
        if int(match.group(1)) != wanted:
            continue
        if _BODY_SECTION_RE.search(meta):
            preferred.append(bytes(literal))
        else:
            fallback.append(bytes(literal))
    if preferred:
        return preferred[0]
    if fallback:
        return fallback[0]
    return None


class ImapClient:
    """IMAP4_SSL wrapper that fetches headers and bodies separately.

    The client remembers the last successfully selected mailbox so that body
    fetches and reconnects target the right mailbox.  Body and header fetches
    are read-only from the application's point of view except for the explicit
    ``mark_seen=True`` variant of :meth:`fetch_message_body`.
    """

    def __init__(
        self,
        host,
        port,
        username,
        password,
        mailbox="INBOX",
        timeout=15.0,
    ):
        self.host = str(host)
        self.port = int(port)
        self.username = str(username)
        self._password = password
        self._mailbox = mailbox
        self.timeout = float(timeout)
        self._imap = None
        self._selected_mailbox = None

    @property
    def is_connected(self):
        return self._imap is not None

    # -- lifecycle -----------------------------------------------------
    def connect(self):
        """Open the SSL connection and log in.  Idempotent while connected."""
        if self._imap is not None:
            return
        self._open_connection()

    def disconnect(self):
        """Log out and release the socket.  Safe to call more than once."""
        imap, self._imap = self._imap, None
        self._selected_mailbox = None
        if imap is None:
            return
        try:
            imap.logout()
        except Exception:
            self._discard(imap)

    @staticmethod
    def _discard(imap):
        """Close a socket without trying to speak IMAP on it."""
        shutdown = getattr(imap, "shutdown", None)
        if shutdown is not None:
            try:
                shutdown()
            except Exception:
                pass
            return
        for attribute in ("file", "sock"):
            handle = getattr(imap, attribute, None)
            close = getattr(handle, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    pass

    def _open_connection(self):
        """Create the SSL socket and authenticate; never leaks a password."""
        try:
            context = ssl.create_default_context()
            imap = imaplib.IMAP4_SSL(
                self.host,
                self.port,
                ssl_context=context,
                timeout=self.timeout,
            )
        except (OSError, imaplib.IMAP4.error, ValueError, OverflowError) as exc:
            raise ImapError(
                "Cannot connect to {}:{}: {}".format(
                    self.host, self.port, _error_detail(exc)
                )
            ) from exc

        try:
            sock = getattr(imap, "sock", None)
            if sock is not None:
                sock.settimeout(self.timeout)
        except OSError:
            pass

        try:
            typ, data = imap.login(self.username, self._password)
        except imaplib.IMAP4.abort as exc:
            self._discard(imap)
            raise ImapError(
                "Connection to {}:{} was lost during login: {}".format(
                    self.host, self.port, _error_detail(exc)
                )
            ) from exc
        except imaplib.IMAP4.error as exc:
            self._discard(imap)
            raise ImapError(
                "Login failed for {} at {}:{}: {}".format(
                    self.username,
                    self.host,
                    self.port,
                    _error_detail(exc),
                )
            ) from exc
        except (OSError, ValueError, OverflowError) as exc:
            self._discard(imap)
            raise ImapError(
                "Connection to {}:{} failed during login: {}".format(
                    self.host, self.port, _error_detail(exc)
                )
            ) from exc

        if typ != "OK":
            self._discard(imap)
            reason = _response_reason(data) or "server rejected the login"
            raise ImapError(
                "Login failed for {} at {}:{}: {}".format(
                    self.username, self.host, self.port, reason
                )
            )

        self._imap = imap
        self._selected_mailbox = None

    def _drop_connection(self):
        imap, self._imap = self._imap, None
        self._selected_mailbox = None
        if imap is not None:
            self._discard(imap)

    def _execute(self, description, operation):
        """Run an operation, reconnecting and retrying once on transport loss."""
        last_error = None
        for attempt in (0, 1):
            if self._imap is None:
                # Authentication/connection failures already carry a clear
                # ImapError message and are not retried here.
                self._open_connection()
            try:
                return operation()
            except ImapError:
                raise
            except (imaplib.IMAP4.abort, socket.timeout, OSError) as exc:
                last_error = exc
                self._drop_connection()
                if attempt == 0:
                    continue
                raise ImapError(
                    "IMAP {} failed after reconnecting: {}".format(
                        description, _error_detail(exc)
                    )
                ) from exc
            except imaplib.IMAP4.error as exc:
                raise ImapError(
                    "IMAP {} failed: {}".format(description, _error_detail(exc))
                ) from exc
            except (ValueError, OverflowError) as exc:
                raise ImapError(
                    "IMAP {} failed: {}".format(description, _error_detail(exc))
                ) from exc
        raise ImapError(
            "IMAP {} failed: {}".format(description, _error_detail(last_error))
        )

    # -- mailbox selection --------------------------------------------
    @staticmethod
    def _mailbox_argument(mailbox):
        """Return a quoted IMAP string, rejecting protocol-breaking controls."""
        if not isinstance(mailbox, str) or not mailbox.strip():
            raise ImapError("Mailbox name is empty")
        if any(ord(char) < 32 or ord(char) == 127 for char in mailbox):
            raise ImapError("Mailbox name contains control characters")
        escaped = mailbox.replace("\\", "\\\\").replace('"', '\\"')
        return '"{}"'.format(escaped)

    def _select_locked(self, imap, mailbox):
        argument = self._mailbox_argument(mailbox)
        typ, data = imap.select(argument, readonly=False)
        if typ != "OK":
            reason = _response_reason(data) or "server refused the mailbox"
            raise ImapError(
                "Cannot open mailbox {!r}: {}".format(mailbox, reason)
            )
        self._selected_mailbox = mailbox
        self._mailbox = mailbox

    def _ensure_selected_locked(self, imap):
        if self._selected_mailbox != self._mailbox:
            self._select_locked(imap, self._mailbox)

    # -- read operations ----------------------------------------------
    def fetch_latest_uids(self, mailbox, limit):
        """Return the newest *limit* UIDs of *mailbox* as canonical strings."""
        mailbox = str(mailbox)
        if not mailbox.strip():
            raise ImapError("Mailbox name is empty")
        try:
            limit = int(limit)
        except (TypeError, ValueError, OverflowError):
            raise ImapError("Invalid fetch limit") from None
        if limit <= 0:
            return []

        def operation():
            imap = self._imap
            if self._selected_mailbox != mailbox:
                self._select_locked(imap, mailbox)
            self._mailbox = mailbox
            typ, data = imap.uid("SEARCH", None, "ALL")
            if typ != "OK":
                raise ImapError(
                    "UID SEARCH failed: {}".format(
                        _response_reason(data) or "server refused the search"
                    )
                )
            raw = b" ".join(
                bytes(item)
                for item in (data or ())
                if isinstance(item, (bytes, bytearray, memoryview))
            )
            numbers = sorted(
                {
                    int(value)
                    for value in re.findall(rb"\d+", raw)
                    if len(value) <= 20
                }
            )
            return [str(value) for value in numbers[-limit:]]

        return self._execute("UID search", operation)

    def fetch_headers(self, uids):
        """Fetch only From/To/Subject/Date headers and FLAGS for *uids*.

        No message bodies (``RFC822``) are requested for the list view.
        """
        ordered = []
        seen = set()
        for raw_uid in uids or ():
            uid = _normalize_uid(raw_uid)
            if uid not in seen:
                seen.add(uid)
                ordered.append(uid)
        if not ordered:
            return []

        def operation():
            imap = self._imap
            self._ensure_selected_locked(imap)
            records = {}
            for start in range(0, len(ordered), HEADER_BATCH_SIZE):
                batch = ordered[start : start + HEADER_BATCH_SIZE]
                typ, data = imap.uid(
                    "FETCH", ",".join(batch), HEADER_FETCH_COMMAND
                )
                if typ != "OK":
                    raise ImapError(
                        "Header fetch failed: {}".format(
                            _response_reason(data) or "server refused the request"
                        )
                    )
                for record in parse_header_fetch_response(data, batch):
                    records[record["uid"]] = record
            return [records[uid] for uid in ordered if uid in records]

        return self._execute("header fetch", operation)

    def fetch_message_body(self, uid, mark_seen=False):
        """Fetch one full message lazily and return ``(body_text, has_attachments)``.

        Uses ``BODY.PEEK[]`` by default so listing/opening does not silently
        change flags.  With ``mark_seen=True`` it uses ``BODY[]`` as required by
        the selected policy.
        """
        uid = _normalize_uid(uid)

        def operation():
            imap = self._imap
            self._ensure_selected_locked(imap)
            section = "BODY[]" if mark_seen else "BODY.PEEK[]"
            typ, data = imap.uid("FETCH", uid, "({})".format(section))
            if typ != "OK":
                raise ImapError(
                    "Fetching message UID {} failed: {}".format(
                        uid,
                        _response_reason(data) or "server refused the request",
                    )
                )
            raw = extract_body_literal(data, uid)
            if raw is None:
                raise ImapError(
                    "Message UID {} was not found in mailbox {!r}".format(
                        uid, self._mailbox
                    )
                )
            try:
                return extract_body(raw)
            except Exception as exc:
                raise ImapError(
                    "Cannot parse message UID {}: {}".format(
                        uid, _error_detail(exc)
                    )
                ) from exc

        return self._execute("message fetch", operation)
