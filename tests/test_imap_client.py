import imaplib
import socket
import unittest
from unittest import mock

import imap_client
from imap_client import (
    ImapClient,
    ImapError,
    extract_body_literal,
    parse_header_fetch_response,
)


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
        "Subject: Body test\r\n"
        "Date: Wed, 31 Dec 2026 10:00:00 +0500\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "Content-Transfer-Encoding: 8bit\r\n"
        "\r\n"
        "{}"
    ).format(body).encode("utf-8")


class FakeIMAP:
    """Just enough of imaplib.IMAP4_SSL to exercise the real parsing code."""

    def __init__(self, host, port, ssl_context=None, timeout=None):
        self.host = host
        self.port = port
        self.ssl_context = ssl_context
        self.timeout = timeout
        self.sock = None
        self.calls = []
        self.logged_in = False
        self.logout_called = False
        self.shutdown_called = False
        self.selected_mailbox = None
        self.login_error = None
        self.login_result = ("OK", [b"logged in"])
        self.select_result = ("OK", [b"1"])
        self.select_error = None
        self.search_result = ("OK", [b"3 10 2"])
        self.headers = {}
        self.flags = {}
        self.messages = {}
        self.uid_handler = None

    def login(self, user, password):
        self.calls.append(("login", user, password))
        if self.login_error is not None:
            raise self.login_error
        self.logged_in = True
        return self.login_result

    def select(self, mailbox, readonly=False):
        self.calls.append(("select", mailbox, readonly))
        if self.select_error is not None:
            raise self.select_error
        self.selected_mailbox = mailbox
        return self.select_result

    def uid(self, command, *args):
        self.calls.append(("uid", command, args))
        if self.uid_handler is not None:
            return self.uid_handler(self, command, args)
        return self._default_uid(command, args)

    def _default_uid(self, command, args):
        command = command.upper()
        if command == "SEARCH":
            return self.search_result
        if command == "FETCH":
            sequence = str(args[0])
            query = args[1] if len(args) > 1 else ""
            if "HEADER.FIELDS" in query:
                data = []
                for uid in sequence.split(","):
                    headers = self.headers.get(uid)
                    if headers is None:
                        continue
                    flags = self.flags.get(uid, "")
                    meta = (
                        "{} (UID {} FLAGS ({}) "
                        "BODY[HEADER.FIELDS (FROM TO SUBJECT DATE)] {{{}}}"
                    ).format(uid, uid, flags, len(headers)).encode("ascii")
                    data.append((meta, headers))
                data.append(b")")
                return ("OK", data)
            if "BODY.PEEK[]" in query or "BODY[]" in query:
                raw = self.messages.get(sequence)
                if raw is None:
                    return ("OK", [b")"])
                meta = "{} (UID {} BODY[] {{{}}}".format(
                    sequence, sequence, len(raw)
                ).encode("ascii")
                return ("OK", [(meta, raw), b")"])
        return ("OK", [b""])

    def logout(self):
        self.calls.append(("logout",))
        self.logout_called = True
        return ("BYE", [b"logged out"])

    def shutdown(self):
        self.shutdown_called = True


class ImapClientTests(unittest.TestCase):
    def setUp(self):
        self.instances = []
        self.ssl_context = object()
        self.login_error_once = None
        self.login_result_once = None
        self.constructor_error_once = None
        self.factory_uid_handler = None

        self.ssl_patcher = mock.patch.object(
            imap_client.ssl,
            "create_default_context",
            return_value=self.ssl_context,
        )
        self.ssl_mock = self.ssl_patcher.start()
        self.addCleanup(self.ssl_patcher.stop)

        self.imap_patcher = mock.patch.object(
            imap_client.imaplib,
            "IMAP4_SSL",
            side_effect=self._factory,
        )
        self.imap_mock = self.imap_patcher.start()
        self.addCleanup(self.imap_patcher.stop)

    def _factory(self, host, port, ssl_context=None, timeout=None):
        if self.constructor_error_once is not None:
            error = self.constructor_error_once
            self.constructor_error_once = None
            raise error
        fake = FakeIMAP(host, port, ssl_context, timeout)
        fake.login_error = self.login_error_once
        self.login_error_once = None
        if self.login_result_once is not None:
            fake.login_result = self.login_result_once
            self.login_result_once = None
        fake.uid_handler = self.factory_uid_handler
        self.instances.append(fake)
        return fake

    def _client(self, mailbox="INBOX", timeout=7):
        return ImapClient(
            host="imap.example.com",
            port=993,
            username="alice@example.com",
            password="top-secret-password",
            mailbox=mailbox,
            timeout=timeout,
        )

    def _uid_calls(self, fake, command):
        return [
            call
            for call in fake.calls
            if call[0] == "uid" and call[1].upper() == command.upper()
        ]

    # -- connection/search --------------------------------------------
    def test_connect_uses_ssl_context_and_timeout_and_logs_in(self):
        client = self._client()
        client.connect()
        self.assertEqual(len(self.instances), 1)
        fake = self.instances[0]
        self.ssl_mock.assert_called_once_with()
        self.assertIs(fake.ssl_context, self.ssl_context)
        self.assertEqual(fake.host, "imap.example.com")
        self.assertEqual(fake.port, 993)
        self.assertEqual(fake.timeout, 7.0)
        self.assertTrue(client.is_connected)
        self.assertEqual(
            fake.calls[0],
            ("login", "alice@example.com", "top-secret-password"),
        )
        # connect() is idempotent while the socket is open.
        client.connect()
        self.assertEqual(len(self.instances), 1)

    def test_fetch_latest_uids_sorts_and_takes_the_last_limit(self):
        client = self._client()
        client.connect()
        fake = self.instances[0]
        fake.search_result = ("OK", [b"30 2 10 20 5"])

        self.assertEqual(
            client.fetch_latest_uids("INBOX", 3), ["10", "20", "30"]
        )
        selects = [c for c in fake.calls if c[0] == "select"]
        self.assertEqual(selects, [("select", '"INBOX"', False)])
        search = self._uid_calls(fake, "SEARCH")
        self.assertEqual(len(search), 1)
        self.assertEqual(search[0][2], (None, "ALL"))

        fake.search_result = ("OK", [b"1 2"])
        self.assertEqual(client.fetch_latest_uids("INBOX", 10), ["1", "2"])
        self.assertEqual(
            [c for c in fake.calls if c[0] == "select"],
            [("select", '"INBOX"', False)],
        )

    def test_fetch_latest_uids_selects_a_different_mailbox(self):
        client = self._client()
        client.connect()
        fake = self.instances[0]
        self.assertEqual(client.fetch_latest_uids("Archive", 1), ["10"])
        selects = [c for c in fake.calls if c[0] == "select"]
        self.assertEqual(selects, [("select", '"Archive"', False)])

    def test_empty_search_result(self):
        client = self._client()
        client.connect()
        self.instances[0].search_result = ("OK", [b""])
        self.assertEqual(client.fetch_latest_uids("INBOX", 10), [])

    def test_absurd_digit_strings_from_server_are_ignored(self):
        client = self._client()
        client.connect()
        huge = b"9" * 30
        self.instances[0].search_result = (
            "OK",
            [b"1 " + huge + b" 3"],
        )
        self.assertEqual(
            client.fetch_latest_uids("INBOX", 10), ["1", "3"]
        )
        meta = (
            b"1 (UID "
            + huge
            + b" BODY[HEADER.FIELDS (FROM TO SUBJECT DATE)] {4}"
        )
        data = [(meta, header_bytes("ignored")), b")"]
        self.assertEqual(parse_header_fetch_response(data, ["1"]), [])

    def test_zero_or_negative_limit_does_not_connect(self):
        client = self._client()
        self.assertEqual(client.fetch_latest_uids("INBOX", 0), [])
        self.assertEqual(client.fetch_latest_uids("INBOX", -5), [])
        self.assertEqual(self.instances, [])

    def test_search_failure_is_wrapped(self):
        client = self._client()
        client.connect()
        self.instances[0].search_result = ("NO", [b"SEARCH is disabled"])
        with self.assertRaises(ImapError) as caught:
            client.fetch_latest_uids("INBOX", 5)
        self.assertIn("UID SEARCH failed", str(caught.exception))
        self.assertIn("SEARCH is disabled", str(caught.exception))

    def test_malformed_server_data_value_error_is_wrapped(self):
        def fail(imap, command, args):
            raise ValueError("malformed server data")

        client = self._client()
        client.connect()
        self.instances[0].uid_handler = fail
        with self.assertRaises(ImapError) as caught:
            client.fetch_latest_uids("INBOX", 5)
        self.assertIn("IMAP UID search failed", str(caught.exception))
        self.assertIn("malformed server data", str(caught.exception))
        # A protocol/data error is not a transport failure: no reconnect.
        self.assertEqual(len(self.instances), 1)

    def test_mailbox_names_are_quoted_and_controls_rejected(self):
        client = self._client()
        client.connect()
        fake = self.instances[0]
        client.fetch_latest_uids('My "Mail"\\Folder', 1)
        selects = [c for c in fake.calls if c[0] == "select"]
        self.assertEqual(
            selects, [("select", '"My \\"Mail\\"\\\\Folder"', False)]
        )

        client2 = self._client()
        with self.assertRaises(ImapError) as caught:
            client2.fetch_latest_uids("INBOX\r\nSELECT Evil", 1)
        self.assertIn("control characters", str(caught.exception))
        fake2 = self.instances[-1]
        self.assertEqual([c for c in fake2.calls if c[0] == "select"], [])

    # -- headers -------------------------------------------------------
    def test_fetch_headers_requests_only_headers_and_flags(self):
        client = self._client()
        client.connect()
        fake = self.instances[0]
        fake.headers = {
            "10": header_bytes("=?utf-8?B?0J/RgNC40LLQtdGC?="),
            "2": header_bytes("Second"),
        }
        fake.flags = {"10": "\\Seen \\Answered", "2": ""}

        records = client.fetch_headers(["10", "2"])
        self.assertEqual([r["uid"] for r in records], ["10", "2"])
        self.assertEqual(records[0]["sender"], "Alice <alice@example.com>")
        self.assertEqual(records[0]["recipient"], "Bob <bob@example.com>")
        self.assertEqual(records[0]["subject"], "Привет")
        self.assertEqual(
            records[0]["date_str"], "Wed, 31 Dec 2026 10:00:00 +0500"
        )
        self.assertEqual(records[0]["seen"], 1)
        self.assertEqual(records[1]["subject"], "Second")
        self.assertEqual(records[1]["seen"], 0)

        fetch_calls = self._uid_calls(fake, "FETCH")
        self.assertEqual(len(fetch_calls), 1)
        sequence, query = fetch_calls[0][2]
        self.assertEqual(sequence, "10,2")
        self.assertEqual(query, imap_client.HEADER_FETCH_COMMAND)
        self.assertIn("BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)]", query)
        self.assertIn("FLAGS", query)
        self.assertNotIn("RFC822", query)
        self.assertNotIn("BODY.PEEK[]", query)

    def test_fetch_headers_auto_selects_the_configured_mailbox(self):
        client = self._client(mailbox="Archive")
        self.assertEqual(self.instances, [])
        self.assertEqual(client.fetch_headers(["1"]), [])
        fake = self.instances[0]
        self.assertEqual(
            [c for c in fake.calls if c[0] == "select"],
            [("select", '"Archive"', False)],
        )

    def test_fetch_headers_batches_and_deduplicates(self):
        client = self._client()
        client.connect()
        fake = self.instances[0]
        fake.headers = {
            str(uid): header_bytes("Subject {}".format(uid))
            for uid in (1, 2, 3, 4, 5)
        }
        with mock.patch.object(imap_client, "HEADER_BATCH_SIZE", 2):
            records = client.fetch_headers(["1", "2", "2", "3", "4", "5"])
        self.assertEqual([r["uid"] for r in records], ["1", "2", "3", "4", "5"])
        sequences = [
            call[2][0] for call in self._uid_calls(fake, "FETCH")
        ]
        self.assertEqual(sequences, ["1,2", "3,4", "5"])

    def test_fetch_headers_empty_or_invalid_inputs(self):
        client = self._client()
        self.assertEqual(client.fetch_headers([]), [])
        self.assertEqual(self.instances, [])
        for bad in ("0", "abc", "1,2", -1, None, "9" * 30):
            with self.subTest(uid=bad):
                with self.assertRaises(ImapError):
                    client.fetch_headers([bad])
        self.assertEqual(self.instances, [])

    def test_header_response_without_flags_keeps_seen_unspecified(self):
        raw_one = header_bytes("One")
        raw_two = header_bytes("Two")
        data = [
            (
                "1 (UID 5 BODY[HEADER.FIELDS (FROM TO SUBJECT DATE)] {{{}}}"
                .format(len(raw_one)).encode("ascii"),
                raw_one,
            ),
            (
                "2 (UID 6 BODY[HEADER.FIELDS (FROM TO SUBJECT DATE)] {{{}}}"
                .format(len(raw_two)).encode("ascii"),
                raw_two,
            ),
            b"2 (UID 6 FLAGS (\\Seen))",
            b")",
        ]
        records = parse_header_fetch_response(data, ["5", "6"])
        self.assertEqual([r["uid"] for r in records], ["5", "6"])
        self.assertNotIn("seen", records[0])
        self.assertEqual(records[1]["seen"], 1)

    def test_header_response_skips_literal_less_and_sorts_by_default(self):
        raw_two = header_bytes("Two")
        raw_ten = header_bytes("Ten")
        data = [
            (
                "1 (UID 2 FLAGS (\\Seen) BODY[HEADER.FIELDS (FROM TO SUBJECT DATE)] {{{}}}"
                .format(len(raw_two)).encode("ascii"),
                raw_two,
            ),
            (
                "2 (UID 10 FLAGS () BODY[HEADER.FIELDS (FROM TO SUBJECT DATE)] {{{}}}"
                .format(len(raw_ten)).encode("ascii"),
                raw_ten,
            ),
            b"3 (UID 77 FLAGS (\\Seen))",
            b")",
        ]
        records = parse_header_fetch_response(data)
        self.assertEqual([r["uid"] for r in records], ["2", "10"])
        self.assertEqual(parse_header_fetch_response(data, ["77"]), [])

    # -- bodies --------------------------------------------------------
    def test_fetch_message_body_peek_and_mark_seen_variants(self):
        client = self._client()
        client.connect()
        fake = self.instances[0]
        fake.messages = {"10": message_bytes("Hello body")}

        body, attachments = client.fetch_message_body("010", mark_seen=False)
        self.assertEqual(body, "Hello body")
        self.assertFalse(attachments)
        fetch_calls = self._uid_calls(fake, "FETCH")
        self.assertEqual(len(fetch_calls), 1)
        self.assertEqual(fetch_calls[0][2], ("10", "(BODY.PEEK[])"))

        body, attachments = client.fetch_message_body("10", mark_seen=True)
        self.assertEqual(body, "Hello body")
        self.assertFalse(attachments)
        fetch_calls = self._uid_calls(fake, "FETCH")
        self.assertEqual(fetch_calls[1][2], ("10", "(BODY[])"))

    def test_fetch_message_body_returns_attachment_flag(self):
        from email.message import EmailMessage

        raw_message = EmailMessage()
        raw_message.set_content("See attached")
        raw_message.add_attachment(
            b"data",
            maintype="application",
            subtype="octet-stream",
            filename="file.bin",
        )
        client = self._client()
        client.connect()
        self.instances[0].messages = {"5": raw_message.as_bytes()}
        body, attachments = client.fetch_message_body("5")
        self.assertEqual(body, "See attached")
        self.assertTrue(attachments)

    def test_fetch_message_body_missing_or_error(self):
        client = self._client()
        client.connect()
        fake = self.instances[0]
        with self.assertRaises(ImapError) as caught:
            client.fetch_message_body("44")
        self.assertIn("UID 44", str(caught.exception))
        self.assertIn("not found", str(caught.exception))
        self.assertIn("INBOX", str(caught.exception))
        self.assertFalse(fake.shutdown_called)

        def fail(imap, command, args):
            return ("NO", [b"permission denied"])

        fake.uid_handler = fail
        with self.assertRaises(ImapError) as caught:
            client.fetch_message_body("44")
        self.assertIn("Fetching message UID 44 failed", str(caught.exception))
        self.assertIn("permission denied", str(caught.exception))

    def test_invalid_body_uid_is_rejected_without_connecting(self):
        client = self._client()
        for bad in ("0", "-1", "1,2", "abc", "1 2", "9" * 30):
            with self.subTest(uid=bad):
                with self.assertRaises(ImapError):
                    client.fetch_message_body(bad)
        self.assertEqual(self.instances, [])

    def test_extract_body_literal_selects_matching_uid(self):
        raw = b"message"
        data = [
            (b"1 (UID 9 BODY[] {7}", b"OTHER!!"),
            (b"2 (UID 10 FLAGS (\\Seen) BODY[] {7}", raw),
            b")",
        ]
        self.assertEqual(extract_body_literal(data, "10"), raw)
        self.assertEqual(extract_body_literal(data, 9), b"OTHER!!")
        self.assertIsNone(extract_body_literal(data, "11"))
        self.assertIsNone(extract_body_literal([], "10"))

    # -- failures/reconnect -------------------------------------------
    def test_login_failure_is_clear_and_does_not_leak_password(self):
        self.login_error_once = imaplib.IMAP4.error(
            "[AUTHENTICATIONFAILED] Invalid credentials"
        )
        client = self._client()
        with self.assertRaises(ImapError) as caught:
            client.connect()
        message = str(caught.exception)
        self.assertIn("Login failed", message)
        self.assertIn("AUTHENTICATIONFAILED", message)
        self.assertNotIn("top-secret-password", message)
        self.assertFalse(client.is_connected)
        self.assertEqual(len(self.instances), 1)
        self.assertTrue(self.instances[0].shutdown_called)

    def test_login_no_response_is_clear(self):
        client = self._client()
        self.login_result_once = ("NO", [b"account disabled"])
        with self.assertRaises(ImapError) as caught:
            client.connect()
        self.assertIn("account disabled", str(caught.exception))
        self.assertFalse(client.is_connected)
        self.assertTrue(self.instances[0].shutdown_called)

    def test_connect_transport_failure_is_wrapped(self):
        self.constructor_error_once = OSError("network is unreachable")
        client = self._client()
        with self.assertRaises(ImapError) as caught:
            client.connect()
        self.assertIn("Cannot connect", str(caught.exception))
        self.assertIn("network is unreachable", str(caught.exception))
        self.assertEqual(self.instances, [])

    def test_reconnects_once_after_transport_failures(self):
        client = self._client()
        for error in (
            imaplib.IMAP4.abort("connection reset"),
            socket.timeout("timed out"),
            OSError("network down"),
        ):
            with self.subTest(error=type(error).__name__):
                self.instances.clear()
                client = self._client()
                client.connect()
                first = self.instances[0]

                def fail(imap, command, args, error=error):
                    if command.upper() == "SEARCH":
                        raise error
                    return FakeIMAP._default_uid(imap, command, args)

                first.uid_handler = fail
                self.assertEqual(
                    client.fetch_latest_uids("INBOX", 2), ["3", "10"]
                )
                self.assertEqual(len(self.instances), 2)
                self.assertTrue(first.shutdown_called)
                self.assertTrue(self.instances[1].logged_in)
                self.assertEqual(
                    self.instances[1].calls[0][0], "login"
                )

    def test_gives_up_after_two_failures(self):
        def fail(imap, command, args):
            if command.upper() == "SEARCH":
                raise imaplib.IMAP4.abort("still down")
            return FakeIMAP._default_uid(imap, command, args)

        self.factory_uid_handler = fail
        client = self._client()
        with self.assertRaises(ImapError) as caught:
            client.fetch_latest_uids("INBOX", 2)
        self.assertIn("failed after reconnecting", str(caught.exception))
        self.assertIn("still down", str(caught.exception))
        self.assertEqual(len(self.instances), 2)
        self.assertFalse(client.is_connected)

    def test_disconnect_logs_out_and_allows_reconnect(self):
        client = self._client()
        client.connect()
        first = self.instances[0]
        client.disconnect()
        self.assertTrue(first.logout_called)
        self.assertFalse(client.is_connected)
        client.disconnect()  # idempotent
        self.assertEqual(client.fetch_latest_uids("INBOX", 2), ["3", "10"])
        self.assertEqual(len(self.instances), 2)
        self.assertTrue(client.is_connected)


if __name__ == "__main__":
    unittest.main()
