import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest import mock

import main as main_module
from cache import CacheError, MailCache
from imap_client import ImapError
from ui_curses import UiError


def env_text(cache_path):
    return "".join(
        "{}={}\n".format(name, value)
        for name, value in (
            ("PYMAIL_IMAP_HOST", "imap.example.com"),
            ("PYMAIL_IMAP_PORT", "993"),
            ("PYMAIL_USERNAME", "user@example.com"),
            ("PYMAIL_PASSWORD_ENV", "PYMAIL_PASS"),
            ("PYMAIL_PASS", "from-file"),
            ("PYMAIL_MAILBOX", "INBOX"),
            ("PYMAIL_FETCH_LIMIT", "50"),
            ("PYMAIL_MARK_SEEN_ON_OPEN", "true"),
            ("PYMAIL_CACHE_DB", cache_path),
            ("PYMAIL_SOCKET_TIMEOUT", "15"),
        )
    )


def header(uid, subject=None, seen=0):
    return {
        "uid": str(uid),
        "sender": "Sender <sender@example.com>",
        "recipient": "user@example.com",
        "subject": subject or "Subject {}".format(uid),
        "date_str": "Wed, 31 Dec 2026 10:00:00 +0500",
        "seen": seen,
    }


class StubImapClient:
    instances = []
    search_result = []
    headers = []
    search_error = None
    header_error = None
    connect_error = None

    def __init__(
        self, host, port, username, password, mailbox="INBOX", timeout=15.0
    ):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.mailbox = mailbox
        self.timeout = timeout
        self.connected = False
        self.disconnect_called = False
        self.search_calls = []
        self.header_calls = []
        self.__class__.instances.append(self)

    @property
    def is_connected(self):
        return self.connected

    def connect(self):
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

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

    def disconnect(self):
        self.disconnect_called = True
        self.connected = False


class MainTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.cache_path = os.path.join(self.tempdir.name, "mail.db")
        self.env_path = os.path.join(self.tempdir.name, ".env")
        with open(self.env_path, "w", encoding="utf-8") as handle:
            handle.write(env_text(self.cache_path))
        if os.name == "posix":
            os.chmod(self.env_path, 0o600)

        clean_env = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith("PYMAIL_")
        }
        env_patcher = mock.patch.dict(os.environ, clean_env, clear=True)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        StubImapClient.instances = []
        StubImapClient.search_result = []
        StubImapClient.headers = []
        StubImapClient.search_error = None
        StubImapClient.header_error = None
        StubImapClient.connect_error = None

        self.ui_calls = []
        self.ui_exception = None
        self.cache_rows_at_ui = None
        self.ui_states = []

        patches = [
            mock.patch.object(
                main_module, "curses_available", return_value=True
            ),
            mock.patch.object(
                main_module, "_interactive_terminal", return_value=True
            ),
            mock.patch.object(
                main_module, "run_ui", side_effect=self._fake_run_ui
            ),
            mock.patch.object(
                main_module,
                "get_imap_password",
                return_value="stub-password",
            ),
            mock.patch.object(main_module, "ImapClient", StubImapClient),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fake_run_ui(self, **kwargs):
        self.ui_calls.append(kwargs)
        if self.ui_exception is not None:
            raise self.ui_exception
        self.cache_rows_at_ui = kwargs["cache"].get_headers(
            kwargs["mailbox"], kwargs["limit"]
        )
        self.ui_states.append(
            {
                "online": kwargs["client"] is not None
                and kwargs["client"].is_connected,
                "offline": kwargs["offline"],
                "status": kwargs["initial_status"],
            }
        )

    def _prepopulate(self, uid=1, body="cached body"):
        cache = MailCache(self.cache_path)
        cache.upsert_headers("INBOX", [header(uid)])
        cache.save_body("INBOX", uid, body, False)
        cache.close()

    def _assert_ui_cache_closed(self):
        self.assertEqual(len(self.ui_calls), 1)
        with self.assertRaises(CacheError):
            self.ui_calls[0]["cache"].get_headers("INBOX", 1)

    def test_offline_never_prompts_or_constructs_imap_client(self):
        self._prepopulate(uid=5, body="offline cached body")
        with mock.patch.object(
            main_module,
            "get_imap_password",
            side_effect=AssertionError("offline must not ask for a password"),
        ):
            code = main_module.main(
                ["--env-file", self.env_path, "--offline"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(StubImapClient.instances, [])
        self.assertEqual(len(self.ui_calls), 1)
        call = self.ui_calls[0]
        self.assertIsNone(call["client"])
        self.assertTrue(call["offline"])
        self.assertEqual(call["mailbox"], "INBOX")
        self.assertEqual(call["limit"], 50)
        self.assertTrue(call["mark_seen_on_open"])
        self.assertEqual(call["initial_status"], "Offline mode")
        self.assertEqual(
            [row["uid"] for row in self.cache_rows_at_ui], ["5"]
        )
        self._assert_ui_cache_closed()

    def test_online_flow_fetches_headers_and_passes_cli_overrides(self):
        StubImapClient.search_result = ["10", "2"]
        StubImapClient.headers = [
            header(10, subject="Newest"),
            header(2, subject="Older"),
        ]
        code = main_module.main(
            [
                "--env-file",
                self.env_path,
                "--mailbox",
                "Archive",
                "--limit",
                "2",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(StubImapClient.instances), 1)
        client = StubImapClient.instances[0]
        self.assertEqual(client.host, "imap.example.com")
        self.assertEqual(client.port, 993)
        self.assertEqual(client.username, "user@example.com")
        self.assertEqual(client.password, "stub-password")
        self.assertEqual(client.mailbox, "Archive")
        self.assertEqual(client.timeout, 15.0)
        self.assertEqual(client.search_calls, [("Archive", 2)])
        self.assertEqual(client.header_calls, [["10", "2"]])
        self.assertTrue(client.disconnect_called)
        self.assertFalse(client.connected)

        call = self.ui_calls[0]
        self.assertIs(call["client"], client)
        self.assertFalse(call["offline"])
        self.assertEqual(call["mailbox"], "Archive")
        self.assertEqual(call["limit"], 2)
        self.assertTrue(call["initial_status"].startswith("Updated "))
        self.assertEqual(
            [row["uid"] for row in self.cache_rows_at_ui], ["10", "2"]
        )
        self._assert_ui_cache_closed()
        # Saved data survives the closed cache in SQLite.
        reopened = MailCache(self.cache_path)
        try:
            rows = reopened.get_headers("Archive", 5)
            self.assertEqual([row["subject"] for row in rows], ["Newest", "Older"])
        finally:
            reopened.close()

    def test_initial_network_error_still_opens_ui_with_error_status(self):
        self._prepopulate()
        StubImapClient.search_error = ImapError("server is unreachable")
        code = main_module.main(["--env-file", self.env_path])
        self.assertEqual(code, 0)
        call = self.ui_calls[0]
        self.assertEqual(call["initial_status"], "Error: server is unreachable")
        self.assertFalse(call["offline"])
        self.assertEqual(len(StubImapClient.instances), 1)
        self.assertTrue(StubImapClient.instances[0].disconnect_called)
        # Existing cache remains usable in the UI.
        self.assertEqual(
            [row["uid"] for row in self.cache_rows_at_ui], ["1"]
        )
        self._assert_ui_cache_closed()

    def test_header_error_after_search_is_reported_and_still_launches_ui(self):
        StubImapClient.search_result = ["1"]
        StubImapClient.header_error = ImapError("header fetch failed")
        code = main_module.main(["--env-file", self.env_path])
        self.assertEqual(code, 0)
        self.assertEqual(
            self.ui_calls[0]["initial_status"],
            "Error: header fetch failed",
        )
        self.assertTrue(StubImapClient.instances[0].disconnect_called)

    def test_missing_password_starts_cache_only_ui(self):
        self._prepopulate()
        with mock.patch.object(
            main_module, "get_imap_password", return_value=None
        ):
            code = main_module.main(["--env-file", self.env_path])
        self.assertEqual(code, 0)
        self.assertEqual(StubImapClient.instances, [])
        call = self.ui_calls[0]
        self.assertIsNone(call["client"])
        self.assertFalse(call["offline"])
        self.assertTrue(
            call["initial_status"].startswith("Error: IMAP password was not provided")
        )
        self.assertEqual(
            [row["uid"] for row in self.cache_rows_at_ui], ["1"]
        )

    def test_ui_exception_is_reported_and_resources_are_closed(self):
        self.ui_exception = UiError("terminal failed")
        StubImapClient.search_result = ["1"]
        StubImapClient.headers = [header(1)]
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = main_module.main(["--env-file", self.env_path])
        self.assertEqual(code, 2)
        self.assertIn("terminal failed", stderr.getvalue())
        client = StubImapClient.instances[0]
        self.assertTrue(client.disconnect_called)
        with self.assertRaises(CacheError):
            self.ui_calls[0]["cache"].get_headers("INBOX", 1)

    def test_missing_curses_returns_clean_error_without_connecting(self):
        with mock.patch.object(
            main_module, "curses_available", return_value=False
        ), redirect_stderr(io.StringIO()) as stderr:
            code = main_module.main(["--env-file", self.env_path])
        self.assertEqual(code, 2)
        self.assertIn("curses", stderr.getvalue())
        self.assertIn("windows-curses", stderr.getvalue())
        self.assertIn("uv sync", stderr.getvalue())
        self.assertEqual(StubImapClient.instances, [])
        self.assertEqual(self.ui_calls, [])

    def test_non_interactive_terminal_returns_clean_error(self):
        with mock.patch.object(
            main_module, "_interactive_terminal", return_value=False
        ), redirect_stderr(io.StringIO()) as stderr:
            code = main_module.main(["--env-file", self.env_path])
        self.assertEqual(code, 2)
        self.assertIn("interactive terminal", stderr.getvalue())
        self.assertEqual(StubImapClient.instances, [])
        self.assertEqual(self.ui_calls, [])

    def test_keyboard_interrupt_at_password_prompt_exits_130(self):
        with mock.patch.object(
            main_module,
            "get_imap_password",
            side_effect=KeyboardInterrupt,
        ), redirect_stderr(io.StringIO()):
            code = main_module.main(["--env-file", self.env_path])
        self.assertEqual(code, 130)
        self.assertEqual(self.ui_calls, [])
        self.assertEqual(StubImapClient.instances, [])

    def test_missing_env_file_returns_clean_error(self):
        missing = os.path.join(self.tempdir.name, "does-not-exist.env")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = main_module.main(["--env-file", missing])
        self.assertEqual(code, 2)
        self.assertIn("Environment file not found", stderr.getvalue())
        self.assertEqual(self.ui_calls, [])
        self.assertEqual(StubImapClient.instances, [])

    def test_invalid_limit_override_is_rejected_before_network(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = main_module.main(
                ["--env-file", self.env_path, "--limit", "0"]
            )
        self.assertEqual(code, 2)
        self.assertIn("fetch_limit", stderr.getvalue())
        self.assertEqual(self.ui_calls, [])
        self.assertEqual(StubImapClient.instances, [])

    def test_connect_error_is_reported_and_ui_still_launches(self):
        StubImapClient.connect_error = ImapError("TLS handshake failed")
        code = main_module.main(["--env-file", self.env_path])
        self.assertEqual(code, 0)
        self.assertEqual(
            self.ui_calls[0]["initial_status"],
            "Error: TLS handshake failed",
        )
        self.assertTrue(StubImapClient.instances[0].disconnect_called)


if __name__ == "__main__":
    unittest.main()
