"""SQLite cache for message headers and lazily fetched bodies."""

import os
import sqlite3
import time


class CacheError(Exception):
    """User-facing cache failure (wraps sqlite3 / filesystem errors)."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    uid TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    sender TEXT,
    recipient TEXT,
    subject TEXT,
    date_str TEXT,
    seen INTEGER DEFAULT 0,
    has_attachments INTEGER DEFAULT 0,
    body_text TEXT,
    fetched_at INTEGER,
    PRIMARY KEY (uid, mailbox)
);
"""

HEADER_COLUMNS = ("sender", "recipient", "subject", "date_str")


def _flag(value):
    """Coerce common truthy/falsy representations to SQLite's 0/1."""
    if isinstance(value, str):
        return 1 if value.strip().lower() in ("1", "true", "yes") else 0
    return 1 if value else 0


def _uid(value):
    uid = str(value).strip()
    if not uid:
        raise ValueError("empty UID")
    return uid


class MailCache:
    """Small, single-threaded SQLite wrapper.

    Only current header rows and one message body (inside the caller) are kept
    in memory, which keeps the footprint low on legacy hardware.
    """

    def __init__(self, path):
        self.path = os.path.expanduser(str(path))
        self._conn = None
        try:
            if self.path != ":memory:":
                parent = os.path.dirname(os.path.abspath(self.path))
                if parent and not os.path.isdir(parent):
                    os.makedirs(parent, mode=0o700, exist_ok=True)
            self._conn = sqlite3.connect(self.path, timeout=5.0)
            self._conn.row_factory = sqlite3.Row
            self._conn.executescript(SCHEMA)
            self._conn.commit()
            self._secure_file()
        except (OSError, sqlite3.Error) as exc:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None
            raise CacheError(
                "Cannot open cache database {!r}: {}".format(self.path, exc)
            ) from None

    def _secure_file(self):
        """Best-effort 0600 for the cache file on POSIX systems."""
        if os.name != "posix" or self.path == ":memory:":
            return
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _connection(self):
        if self._conn is None:
            raise CacheError("Cache database is closed")
        return self._conn

    # -- reads ---------------------------------------------------------
    def get_headers(self, mailbox, limit):
        """Return up to *limit* newest headers (numeric UID descending)."""
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            raise CacheError("Invalid header limit") from None
        if limit <= 0:
            return []
        try:
            rows = self._connection().execute(
                """
                SELECT uid, mailbox, sender, recipient, subject, date_str,
                       seen, has_attachments, fetched_at
                  FROM messages
                 WHERE mailbox = ?
                 ORDER BY CAST(uid AS INTEGER) DESC, uid DESC
                 LIMIT ?
                """,
                (mailbox, limit),
            ).fetchall()
        except sqlite3.Error as exc:
            raise CacheError("Cannot read cached headers: {}".format(exc)) from None
        return [dict(row) for row in rows]

    def get_body(self, mailbox, uid):
        """Return cached body_text or None when the body was never fetched."""
        try:
            row = self._connection().execute(
                "SELECT body_text FROM messages WHERE uid = ? AND mailbox = ?",
                (_uid(uid), mailbox),
            ).fetchone()
        except ValueError:
            return None
        except sqlite3.Error as exc:
            raise CacheError("Cannot read cached message: {}".format(exc)) from None
        if row is None or row["body_text"] is None:
            return None
        return row["body_text"]

    # -- writes --------------------------------------------------------
    def upsert_headers(self, mailbox, items):
        """Insert/update header metadata without touching cached bodies.

        Missing keys in an item leave the existing column unchanged, which
        prevents a partial IMAP response from erasing useful cached headers.
        """
        conn = self._connection()
        try:
            with conn:
                for item in items or ():
                    if not isinstance(item, dict) or not item.get("uid"):
                        continue
                    uid = _uid(item["uid"])
                    # Create only the shell row first.  body_text, fetched_at
                    # and has_attachments stay untouched for existing rows.
                    conn.execute(
                        "INSERT OR IGNORE INTO messages (uid, mailbox, seen) "
                        "VALUES (?, ?, ?)",
                        (uid, mailbox, _flag(item.get("seen", 0))),
                    )
                    assignments = []
                    values = []
                    for column in HEADER_COLUMNS:
                        if column in item:
                            value = item[column]
                            assignments.append("{} = ?".format(column))
                            values.append("" if value is None else str(value))
                    if "seen" in item:
                        assignments.append("seen = ?")
                        values.append(_flag(item["seen"]))
                    if not assignments:
                        continue
                    values.extend((uid, mailbox))
                    conn.execute(
                        "UPDATE messages SET {} WHERE uid = ? AND mailbox = ?".format(
                            ", ".join(assignments)
                        ),
                        values,
                    )
        except (sqlite3.Error, ValueError) as exc:
            raise CacheError("Cannot save message headers: {}".format(exc)) from None

    def save_body(self, mailbox, uid, body_text, has_attachments):
        """Store a fetched body and its attachment flag.

        The UPDATE normally hits an existing header row.  If it does not (for
        example after manually clearing headers), a minimal row is inserted so
        the body is never lost.
        """
        now = int(time.time())
        uid = _uid(uid)
        body_text = "" if body_text is None else str(body_text)
        has_attachments = _flag(has_attachments)
        conn = self._connection()
        try:
            with conn:
                # Update the shell row if it exists.  INSERT OR IGNORE first
                # avoids relying on UPDATE rowcount (which can be zero even
                # when the values are unchanged and would break an upsert).
                conn.execute(
                    "INSERT OR IGNORE INTO messages (uid, mailbox) VALUES (?, ?)",
                    (uid, mailbox),
                )
                conn.execute(
                    "UPDATE messages SET body_text = ?, has_attachments = ?, "
                    "fetched_at = ? WHERE uid = ? AND mailbox = ?",
                    (body_text, has_attachments, now, uid, mailbox),
                )
        except sqlite3.Error as exc:
            raise CacheError("Cannot save message body: {}".format(exc)) from None

    def mark_seen(self, mailbox, uid, seen=1):
        """Update the local seen flag for one cached message."""
        uid = _uid(uid)
        conn = self._connection()
        try:
            with conn:
                conn.execute(
                    "UPDATE messages SET seen = ? WHERE uid = ? AND mailbox = ?",
                    (_flag(seen), uid, mailbox),
                )
        except sqlite3.Error as exc:
            raise CacheError("Cannot update seen flag: {}".format(exc)) from None

    # -- lifecycle -----------------------------------------------------
    def close(self):
        """Close the database; safe to call more than once."""
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
