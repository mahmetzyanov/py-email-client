"""End-to-end protocol test: real imaplib against a tiny local IMAP server.

The server speaks plain IMAP on 127.0.0.1 with no TLS.  The SSL factory is
replaced only for this test; command construction, literal/tuple handling and
all response parsing are performed by the real stdlib imaplib and our client.
"""

import imaplib
import socket
import threading
import unittest
from unittest import mock

import imap_client
from imap_client import ImapClient


def header_bytes(subject):
    return (
        "From: Alice <alice@example.com>\r\n"
        "To: Bob <bob@example.com>\r\n"
        "Subject: {}\r\n"
        "Date: Wed, 31 Dec 2026 10:00:00 +0500\r\n"
        "\r\n"
    ).format(subject).encode("utf-8")


def message_bytes(body):
    return (
        "From: Alice <alice@example.com>\r\n"
        "To: Bob <bob@example.com>\r\n"
        "Subject: Real protocol test\r\n"
        "Date: Wed, 31 Dec 2026 10:00:00 +0500\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "Content-Transfer-Encoding: 8bit\r\n"
        "\r\n"
        "{}"
    ).format(body).encode("utf-8")


class MiniImapServer:
    """Very small IMAP4rev1 subset sufficient for ImapClient's read path."""

    def __init__(self, headers, messages, search_result="2 5 10"):
        self.headers = headers
        self.messages = messages
        self.search_result = search_result
        self.commands = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(5)
        self._listener.settimeout(0.2)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        try:
            self._listener.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                connection, _address = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            worker = threading.Thread(
                target=self._serve_client, args=(connection,), daemon=True
            )
            worker.start()

    def _send(self, connection, data):
        connection.sendall(data)

    def _serve_client(self, connection):
        connection.settimeout(5.0)
        reader = connection.makefile("rb")
        try:
            self._send(
                connection,
                b"* OK [CAPABILITY IMAP4rev1] mini server ready\r\n",
            )
            while not self._stop.is_set():
                line = reader.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip("\r\n")
                with self._lock:
                    self.commands.append(text)
                parts = text.split(" ", 2)
                if len(parts) < 2:
                    continue
                tag = parts[0]
                command = parts[1].upper()
                arguments = parts[2] if len(parts) > 2 else ""
                if command == "CAPABILITY":
                    self._send(connection, b"* CAPABILITY IMAP4rev1\r\n")
                    self._send(connection, (tag + " OK CAPABILITY done\r\n").encode())
                elif command == "LOGIN":
                    self._send(connection, (tag + " OK LOGIN done\r\n").encode())
                elif command == "SELECT":
                    self._send(
                        connection,
                        b"* 3 EXISTS\r\n"
                        b"* 0 RECENT\r\n"
                        b"* FLAGS (\\Answered \\Flagged \\Deleted \\Seen \\Draft)\r\n"
                        b"* OK [UIDVALIDITY 1] UIDs valid\r\n"
                        b"* OK [UIDNEXT 100] Predicted next UID\r\n",
                    )
                    self._send(
                        connection,
                        (tag + " OK [READ-WRITE] SELECT completed\r\n").encode(),
                    )
                elif command == "UID":
                    self._handle_uid(connection, tag, arguments)
                elif command == "LOGOUT":
                    self._send(connection, b"* BYE mini server logging out\r\n")
                    self._send(connection, (tag + " OK LOGOUT done\r\n").encode())
                    break
                elif command == "NOOP":
                    self._send(connection, (tag + " OK NOOP done\r\n").encode())
                else:
                    self._send(connection, (tag + " BAD unsupported command\r\n").encode())
        except (OSError, ValueError):
            pass
        finally:
            try:
                reader.close()
            except OSError:
                pass
            try:
                connection.close()
            except OSError:
                pass

    def _handle_uid(self, connection, tag, arguments):
        subparts = arguments.split(" ", 1)
        subcommand = subparts[0].upper()
        subarguments = subparts[1] if len(subparts) > 1 else ""
        if subcommand == "SEARCH":
            self._send(
                connection,
                ("* SEARCH {}\r\n".format(self.search_result)).encode(),
            )
            self._send(connection, (tag + " OK SEARCH completed\r\n").encode())
            return
        if subcommand != "FETCH":
            self._send(connection, (tag + " BAD unsupported UID command\r\n").encode())
            return

        sequence, _space, query = subarguments.partition(" ")
        upper_query = query.upper()
        if "HEADER.FIELDS" in upper_query:
            for sequence_number, uid in enumerate(sequence.split(","), 1):
                header = self.headers.get(uid)
                if header is None:
                    continue
                self._send(
                    connection,
                    (
                        "* {} FETCH (UID {} FLAGS (\\Seen) "
                        "BODY[HEADER.FIELDS (FROM TO SUBJECT DATE)] {{{}}}\r\n"
                    ).format(sequence_number, uid, len(header)).encode("ascii"),
                )
                self._send(connection, header)
                self._send(connection, b")\r\n")
        elif "BODY.PEEK[]" in upper_query or "BODY[]" in upper_query:
            for sequence_number, uid in enumerate(sequence.split(","), 1):
                raw = self.messages.get(uid)
                if raw is None:
                    continue
                self._send(
                    connection,
                    "* {} FETCH (UID {} BODY[] {{{}}}\r\n".format(
                        sequence_number, uid, len(raw)
                    ).encode("ascii"),
                )
                self._send(connection, raw)
                self._send(connection, b")\r\n")
        else:
            self._send(connection, (tag + " BAD unsupported FETCH query\r\n").encode())
            return
        self._send(connection, (tag + " OK FETCH completed\r\n").encode())


class RealProtocolTests(unittest.TestCase):
    def setUp(self):
        self.server = MiniImapServer(
            headers={
                "10": header_bytes(
                    "=?utf-8?B?0J/RgNC40LLQtdGC?="
                ),
                "5": header_bytes("Older message"),
            },
            messages={"10": message_bytes("Protocol body")},
        )
        self.addCleanup(self.server.stop)

        def plain_factory(host, port, ssl_context=None, timeout=None):
            # Ignore TLS only for this in-process test; the real client always
            # uses IMAP4_SSL and a default verifying SSL context.
            return imaplib.IMAP4(host, port, timeout=timeout)

        self.imap_patch = mock.patch.object(
            imap_client.imaplib, "IMAP4_SSL", side_effect=plain_factory
        )
        self.imap_patch.start()
        self.addCleanup(self.imap_patch.stop)
        self.ssl_patch = mock.patch.object(
            imap_client.ssl, "create_default_context", return_value=object()
        )
        self.ssl_patch.start()
        self.addCleanup(self.ssl_patch.stop)

    def _client(self):
        return ImapClient(
            host="127.0.0.1",
            port=self.server.port,
            username="alice@example.com",
            password="local-test-password",
            mailbox="INBOX",
            timeout=5,
        )

    def test_search_headers_body_and_logout_through_real_imaplib(self):
        client = self._client()
        client.connect()
        self.assertTrue(client.is_connected)

        self.assertEqual(client.fetch_latest_uids("INBOX", 2), ["5", "10"])
        records = client.fetch_headers(["10", "5"])
        self.assertEqual([record["uid"] for record in records], ["10", "5"])
        self.assertEqual(records[0]["subject"], "Привет")
        self.assertEqual(records[0]["sender"], "Alice <alice@example.com>")
        self.assertEqual(records[0]["seen"], 1)
        self.assertEqual(records[1]["subject"], "Older message")

        body, attachments = client.fetch_message_body("10", mark_seen=False)
        self.assertEqual(body, "Protocol body")
        self.assertFalse(attachments)
        body, attachments = client.fetch_message_body("10", mark_seen=True)
        self.assertEqual(body, "Protocol body")
        self.assertFalse(attachments)

        client.disconnect()
        self.assertFalse(client.is_connected)

        commands = list(self.server.commands)
        self.assertTrue(any("UID SEARCH ALL" in command for command in commands))
        header_commands = [
            command
            for command in commands
            if "UID FETCH" in command and "HEADER.FIELDS" in command
        ]
        self.assertTrue(header_commands)
        self.assertTrue(
            all("BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)]" in c for c in header_commands)
        )
        self.assertTrue(all("FLAGS" in c for c in header_commands))
        self.assertFalse(any("RFC822" in c for c in commands))
        self.assertTrue(
            any("UID FETCH 10 (BODY.PEEK[])" in c for c in commands)
        )
        self.assertTrue(any("UID FETCH 10 (BODY[])" in c for c in commands))
        self.assertTrue(any(command.endswith("LOGOUT") for command in commands))


if __name__ == "__main__":
    unittest.main()
