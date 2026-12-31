"""MIME decoding and safe terminal-text helpers.

Only the standard library is used.  All public helpers are defensive: bad
charsets, broken encoded-words, malformed HTML and missing MIME headers must
never propagate an exception into the curses UI.
"""

import codecs
import email
import email.header
import email.policy
import html
import re
import unicodedata
from email.parser import BytesHeaderParser
from html.parser import HTMLParser


EMPTY_BODY = "(empty body)"

# Fallback order used whenever the declared charset is missing, unknown or
# disagrees with the actual bytes.  latin-1 always succeeds, so decoding can
# never fail at the end.
FALLBACK_ENCODINGS = ("utf-8", "windows-1251", "koi8-r", "latin-1")

# ANSI/VT escape sequences: OSC, DCS/SOS/PM/APC, CSI, other 2-byte escapes and
# 8-bit CSI.  Anything left over is removed by the control-character filter.
_ANSI_ESCAPE_RE = re.compile(
    r"""
    \x1b
    (?:
        \][^\x07\x1b]*(?:\x07|\x1b\\)          # OSC ... BEL/ST
      | [P^_X][^\x1b]*(?:\x1b\\)?              # DCS/SOS/PM/APC ... ST
      | \[[0-?]*[ -/]*[@-~]                    # CSI
      | [ -/]*[0-~]                            # ESC, intermediates, final
    )
    | \x9b[0-?]*[ -/]*[@-~]                    # 8-bit CSI
    """,
    re.VERBOSE,
)

_TAG_BREAKS = frozenset(
    (
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "div",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tr",
        "ul",
    )
)
_VOID_TAGS = frozenset(
    (
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    )
)
_SUPPRESSED_TAGS = frozenset(("script", "style"))


def _decode_bytes(data, charset=None):
    """Decode bytes, trying the declared charset and safe legacy fallbacks."""
    if isinstance(data, str):
        return data
    if data is None:
        return ""
    if isinstance(data, (bytes, bytearray, memoryview)):
        raw = bytes(data)
    else:
        try:
            raw = bytes(data)
        except Exception:
            return str(data)

    candidates = []
    if charset is not None:
        candidates.append(charset)
    candidates.extend(FALLBACK_ENCODINGS)

    seen = set()
    for candidate in candidates:
        if not candidate:
            continue
        name = str(candidate).strip().strip("\"'")
        # Charset labels occasionally carry an RFC 2231 language suffix.
        name = name.split("*", 1)[0].strip()
        key = name.lower()
        if not key or key in seen:
            continue
        seen.add(key)
        try:
            codecs.lookup(name)
        except (LookupError, TypeError):
            continue
        try:
            return raw.decode(name)
        except (UnicodeDecodeError, LookupError):
            # Declared charset was wrong; try the next fallback.
            continue
    return raw.decode("utf-8", errors="replace")


def decode_mime_header(value):
    """Safely decode RFC 2047 encoded-words in a header value.

    Returns an empty string for a missing value.  If decode_header itself
    rejects a malformed value, the original (safe, printable) text is returned
    instead of raising.
    """
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        text = _decode_bytes(value)
    elif isinstance(value, str):
        text = value
    else:
        try:
            text = str(value)
        except Exception:
            return ""
    if not text:
        return ""
    try:
        parts = email.header.decode_header(text)
    except Exception:
        return text

    chunks = []
    try:
        for chunk, charset in parts:
            if isinstance(chunk, (bytes, bytearray, memoryview)):
                chunks.append(_decode_bytes(chunk, charset))
            elif chunk is not None:
                chunks.append(str(chunk))
    except Exception:
        return text
    return "".join(chunks)


def sanitize_terminal_text(text):
    """Strip ANSI escapes and non-printable control characters.

    Newlines and tabs are preserved for body text.  Unicode "C" categories
    (C0/C1 controls, DEL, bidi overrides, zero-width format controls, lone
    surrogates and unassigned code points) are removed, which also prevents
    terminal-spoofing tricks in subjects and message bodies.
    """
    if text is None:
        return ""
    if isinstance(text, (bytes, bytearray, memoryview)):
        text = _decode_bytes(text)
    elif not isinstance(text, str):
        try:
            text = str(text)
        except Exception:
            return ""

    text = (
        text.replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\u2028", "\n")
        .replace("\u2029", "\n")
    )
    text = _ANSI_ESCAPE_RE.sub("", text)
    out = []
    for char in text:
        if char in ("\n", "\t"):
            out.append(char)
            continue
        if unicodedata.category(char).startswith("C"):
            continue
        out.append(char)
    return "".join(out)


def clean_inline_text(text):
    """Sanitize a header/status value and collapse it into one line."""
    return " ".join(sanitize_terminal_text(text).split())


def parse_headers(raw_headers):
    """Extract decoded, sanitized From/To/Subject/Date from raw header bytes."""
    if raw_headers is None:
        raw = b""
    elif isinstance(raw_headers, str):
        raw = raw_headers.encode("utf-8", errors="replace")
    elif isinstance(raw_headers, (bytes, bytearray, memoryview)):
        raw = bytes(raw_headers)
    else:
        try:
            raw = bytes(raw_headers)
        except Exception:
            raw = b""

    message = None
    try:
        message = BytesHeaderParser(policy=email.policy.compat32).parsebytes(raw)
    except Exception:
        message = None

    def field(name):
        if message is None:
            return ""
        try:
            value = message.get(name)
        except Exception:
            return ""
        return clean_inline_text(decode_mime_header(value))

    return {
        "sender": field("From"),
        "recipient": field("To"),
        "subject": field("Subject"),
        "date_str": field("Date"),
    }


def _useful_href(href):
    href = (href or "").strip()
    if not href:
        return False
    lowered = href.lower()
    if lowered.startswith(("#", "javascript:", "data:", "vbscript:")):
        return False
    return True


class _HTMLToTextParser(HTMLParser):
    """Very small HTML-to-text converter using only html.parser."""

    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.parts = []
        self._suppress = 0
        self._links = []

    def _break(self):
        # A break at the very beginning is just leading whitespace and is
        # removed later by normalization.  Consecutive breaks are preserved
        # and then capped at one blank line by _normalize_html_text().
        if self.parts:
            self.parts.append("\n")

    def handle_starttag(self, tag, attrs):
        tag = (tag or "").lower()
        if tag in _SUPPRESSED_TAGS:
            self._suppress += 1
            return
        if self._suppress:
            return
        if tag in _TAG_BREAKS:
            self._break()
        if tag == "a":
            href = ""
            for name, value in attrs:
                if (name or "").lower() == "href":
                    href = value or ""
                    break
            self._links.append({"href": href.strip(), "text": []})

    def handle_startendtag(self, tag, attrs):
        tag = (tag or "").lower()
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = (tag or "").lower()
        if tag in _SUPPRESSED_TAGS:
            if self._suppress:
                self._suppress -= 1
            return
        if self._suppress:
            return
        if tag == "a" and self._links:
            link = self._links.pop()
            href = link["href"]
            anchor_text = "".join(link["text"]).strip()
            if _useful_href(href):
                if not anchor_text:
                    self.parts.append(href)
                else:
                    anchor_cmp = " ".join(anchor_text.split())
                    href_cmp = " ".join(href.split())
                    if href_cmp and href_cmp not in anchor_cmp:
                        self.parts.append(" [{}]".format(href))
        if tag in _TAG_BREAKS and tag != "br":
            self._break()

    def handle_data(self, data):
        if self._suppress or not data:
            return
        self.parts.append(data)
        for link in self._links:
            link["text"].append(data)

    # Comments, declarations and processing instructions never reach output.
    def handle_comment(self, data):
        return

    def handle_decl(self, decl):
        return

    def handle_pi(self, data):
        return

    def unknown_decl(self, data):
        return


def _normalize_html_text(text):
    """Normalize whitespace in converted HTML text."""
    text = sanitize_terminal_text(text)
    lines = []
    for line in text.split("\n"):
        # Collapse all horizontal Unicode whitespace, then trim the line.
        line = re.sub(r"[^\S\n]+", " ", line).strip()
        lines.append(line)
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _fallback_html_to_text(html_text):
    """Last-resort HTML stripping if html.parser raises unexpectedly."""
    cleaned = re.sub(
        r"(?is)<(script|style)\b[^>]*>.*?</\1\s*>", " ", html_text
    )
    cleaned = re.sub(r"(?s)<[^>]*>", " ", cleaned)
    try:
        cleaned = html.unescape(cleaned)
    except Exception:
        pass
    return _normalize_html_text(cleaned)


def _html_to_text(html_text):
    """Convert HTML to readable plain text, never raising."""
    parser = _HTMLToTextParser()
    try:
        parser.feed(html_text)
        parser.close()
        raw = "".join(parser.parts)
    except Exception:
        return _fallback_html_to_text(html_text)
    return _normalize_html_text(raw)


def _clean_plain_text(text):
    text = sanitize_terminal_text(text)
    lines = [line.rstrip() for line in text.split("\n")]
    # Trim blank lines with indices: popping from the front of a large list of
    # blank lines would be quadratic and a malicious message could exploit it.
    start = 0
    end = len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return "\n".join(lines[start:end])


def _is_attachment(part):
    try:
        disposition = (part.get_content_disposition() or "").strip().lower()
    except Exception:
        disposition = ""
    if disposition == "attachment":
        return True
    try:
        filename = part.get_filename()
    except Exception:
        filename = None
    return bool(filename)


def _part_to_text(part):
    """Decode one leaf MIME part to str using charset fallbacks."""
    charset = None
    try:
        charset = part.get_content_charset()
    except Exception:
        charset = None

    payload = None
    try:
        payload = part.get_payload(decode=True)
    except Exception:
        payload = None
    if payload is None:
        try:
            payload = part.get_payload()
        except Exception:
            payload = None
    if payload is None:
        return ""
    if isinstance(payload, (bytes, bytearray, memoryview)):
        return _decode_bytes(payload, charset)
    if isinstance(payload, str):
        return payload
    return str(payload)


def extract_body(raw_bytes):
    """Extract a safe plain-text body and an attachments flag from a message.

    Returns ``(text, has_attachments)``.  ``text`` is never empty: when no
    usable text part exists, ``EMPTY_BODY`` is returned.  Attachments are only
    detected, never saved or decoded.
    """
    if raw_bytes is None:
        return EMPTY_BODY, False
    if isinstance(raw_bytes, str):
        raw = raw_bytes.encode("utf-8", errors="replace")
    elif isinstance(raw_bytes, (bytes, bytearray, memoryview)):
        raw = bytes(raw_bytes)
    else:
        try:
            raw = bytes(raw_bytes)
        except Exception:
            return EMPTY_BODY, False

    try:
        message = email.message_from_bytes(raw)
    except Exception:
        # Extremely malformed input: still surface something readable and safe.
        fallback = _clean_plain_text(_decode_bytes(raw))
        return fallback or EMPTY_BODY, False

    has_attachments = False
    plain_parts = []
    html_parts = []
    stack = [message]

    try:
        while stack:
            part = stack.pop()
            try:
                if _is_attachment(part):
                    # This also covers attached message/rfc822 containers: do
                    # not let their inner text become the displayed body.
                    has_attachments = True
                    continue
                if part.is_multipart():
                    children = part.get_payload()
                    if isinstance(children, list):
                        # Reverse push preserves the original MIME order.
                        for child in reversed(children):
                            stack.append(child)
                    continue
                content_type = part.get_content_type()
                if content_type == "text/plain":
                    plain_parts.append(_part_to_text(part))
                elif content_type == "text/html":
                    html_parts.append(_part_to_text(part))
            except Exception:
                # A single broken MIME part must not discard the whole message.
                continue
    except Exception:
        # Defensive catch for unexpected parser payload structures.
        pass

    for text in plain_parts:
        cleaned = _clean_plain_text(text)
        if cleaned:
            return cleaned, has_attachments

    for text in html_parts:
        cleaned = _html_to_text(text)
        if cleaned:
            return cleaned, has_attachments

    return EMPTY_BODY, has_attachments
