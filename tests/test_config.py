import contextlib
import io
import json
import os
import tempfile
import types
import unittest
from unittest import mock

import config as config_module
from config import (
    ConfigError,
    check_config_permissions,
    get_imap_password,
    load_config,
    validate_config,
)


def sample_config(cache_db="/tmp/pymail-lite-test.db"):
    return {
        "imap_host": "imap.example.com",
        "imap_port": 993,
        "username": "user@example.com",
        "password_env": "PYMAIL_PASS",
        "mailbox": "INBOX",
        "fetch_limit": 50,
        "mark_seen_on_open": True,
        "cache_db": cache_db,
        "socket_timeout": 15,
    }


class ValidationTests(unittest.TestCase):
    def test_valid_config_is_normalized(self):
        config = validate_config(sample_config())
        self.assertEqual(config["imap_port"], 993)
        self.assertEqual(config["fetch_limit"], 50)
        self.assertIs(config["mark_seen_on_open"], True)
        self.assertEqual(config["socket_timeout"], 15.0)
        self.assertEqual(set(config), set(config_module.REQUIRED_FIELDS))
        self.assertNotIn("password", config)

    def test_unknown_fields_are_ignored(self):
        raw = sample_config()
        raw["some_future_feature"] = "ignored"
        config = validate_config(raw)
        self.assertNotIn("some_future_feature", config)

    def test_missing_required_fields_are_reported(self):
        with self.assertRaises(ConfigError) as caught:
            validate_config({"imap_host": "imap.example.com"})
        self.assertIn("Missing required config field", str(caught.exception))
        self.assertIn("username", str(caught.exception))

    def test_invalid_value_types_and_ranges(self):
        cases = (
            ("imap_host", ""),
            ("imap_host", 123),
            ("imap_host", "imap.example.com\nEvil"),
            ("imap_port", 0),
            ("imap_port", 65536),
            ("imap_port", True),
            ("imap_port", "993"),
            ("imap_port", 993.0),
            ("username", ""),
            ("username", "user\r\n"),
            ("password_env", ""),
            ("password_env", "BAD\nNAME"),
            ("mailbox", ""),
            ("mailbox", "   "),
            ("mailbox", "INBOX\r\nSELECT"),
            ("fetch_limit", 0),
            ("fetch_limit", -1),
            ("fetch_limit", True),
            ("fetch_limit", "50"),
            ("fetch_limit", 50.0),
            ("mark_seen_on_open", 1),
            ("mark_seen_on_open", "true"),
            ("mark_seen_on_open", None),
            ("cache_db", ""),
            ("cache_db", "bad\x00path"),
            ("socket_timeout", 0),
            ("socket_timeout", -5),
            ("socket_timeout", True),
            ("socket_timeout", "15"),
            ("socket_timeout", float("inf")),
            ("socket_timeout", float("nan")),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                raw = sample_config()
                raw[field] = value
                with self.assertRaises(ConfigError):
                    validate_config(raw)

    def test_cache_path_expands_environment_variables(self):
        raw = sample_config(
            cache_db=os.path.join("$PYMAIL_TEST_CACHE", "mail.db")
        )
        with mock.patch.dict(
            os.environ, {"PYMAIL_TEST_CACHE": "/tmp/pymail-env"}
        ):
            config = validate_config(raw)
        self.assertEqual(
            config["cache_db"], os.path.join("/tmp/pymail-env", "mail.db")
        )

    def test_password_key_is_ignored_with_warning(self):
        raw = sample_config()
        raw["password"] = "must-not-be-used"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            config = validate_config(raw)
        self.assertNotIn("password", config)
        self.assertIn("ignoring 'password'", stderr.getvalue())

    def test_root_must_be_object(self):
        for value in ([], "text", 5, None):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError):
                    validate_config(value)


class FileLoadingTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tempdir.name, "config.json")

    def tearDown(self):
        self.tempdir.cleanup()

    def _write_json(self, data):
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        if os.name == "posix":
            os.chmod(self.path, 0o600)

    def test_load_valid_file(self):
        raw = sample_config(
            cache_db=os.path.join(self.tempdir.name, "mail.db")
        )
        self._write_json(raw)
        loaded = load_config(self.path)
        self.assertEqual(loaded["imap_host"], "imap.example.com")
        self.assertEqual(loaded["cache_db"], raw["cache_db"])
        self.assertEqual(loaded["socket_timeout"], 15.0)

    def test_missing_file_has_actionable_error(self):
        with self.assertRaises(ConfigError) as caught:
            load_config(self.path)
        self.assertIn("Config file not found", str(caught.exception))
        self.assertIn(self.path, str(caught.exception))

    def test_invalid_json_has_line_and_column(self):
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write('{"imap_host": "x",}')
        with self.assertRaises(ConfigError) as caught:
            load_config(self.path)
        self.assertIn("Invalid JSON", str(caught.exception))
        self.assertIn("line", str(caught.exception))

    def test_non_utf8_file_is_rejected(self):
        with open(self.path, "wb") as handle:
            handle.write(b"\xff\xfe\x00not utf8")
        with self.assertRaises(ConfigError) as caught:
            load_config(self.path)
        self.assertIn("not valid UTF-8", str(caught.exception))

    def test_missing_field_in_file_is_reported(self):
        raw = sample_config()
        del raw["mailbox"]
        self._write_json(raw)
        with self.assertRaises(ConfigError) as caught:
            load_config(self.path)
        self.assertIn("mailbox", str(caught.exception))

    def test_invalid_field_in_file_is_reported(self):
        raw = sample_config()
        raw["imap_port"] = 70000
        self._write_json(raw)
        with self.assertRaises(ConfigError) as caught:
            load_config(self.path)
        self.assertIn("imap_port", str(caught.exception))


class PermissionTests(unittest.TestCase):
    def test_loose_permissions_warn(self):
        fake_stat = types.SimpleNamespace(st_mode=0o100644)
        stderr = io.StringIO()
        with mock.patch.object(config_module.os, "name", "posix"), mock.patch.object(
            config_module.os, "stat", return_value=fake_stat
        ), contextlib.redirect_stderr(stderr):
            check_config_permissions("/tmp/config.json")
        warning = stderr.getvalue()
        self.assertIn("warning", warning)
        self.assertIn("0644", warning)
        self.assertIn("chmod 600", warning)

    def test_private_permissions_do_not_warn(self):
        fake_stat = types.SimpleNamespace(st_mode=0o100600)
        stderr = io.StringIO()
        with mock.patch.object(config_module.os, "name", "posix"), mock.patch.object(
            config_module.os, "stat", return_value=fake_stat
        ), contextlib.redirect_stderr(stderr):
            check_config_permissions("/tmp/config.json")
        self.assertEqual(stderr.getvalue(), "")

    def test_non_posix_does_not_warn(self):
        fake_stat = types.SimpleNamespace(st_mode=0o100644)
        stderr = io.StringIO()
        with mock.patch.object(config_module.os, "name", "nt"), mock.patch.object(
            config_module.os, "stat", return_value=fake_stat
        ), contextlib.redirect_stderr(stderr):
            check_config_permissions("C:\\config.json")
        self.assertEqual(stderr.getvalue(), "")

    def test_missing_file_is_ignored_by_permission_check(self):
        with mock.patch.object(config_module.os, "name", "posix"), mock.patch.object(
            config_module.os, "stat", side_effect=OSError("nope")
        ), contextlib.redirect_stderr(io.StringIO()):
            check_config_permissions("/tmp/missing.json")


class PasswordTests(unittest.TestCase):
    def setUp(self):
        self.config = sample_config()

    def test_password_from_environment(self):
        with mock.patch.dict(
            os.environ, {"PYMAIL_PASS": "from-env"}, clear=False
        ), mock.patch.object(config_module.getpass, "getpass") as prompt:
            self.assertEqual(get_imap_password(self.config), "from-env")
        prompt.assert_not_called()

    def test_empty_environment_value_prompts(self):
        with mock.patch.dict(
            os.environ, {"PYMAIL_PASS": ""}, clear=False
        ), mock.patch.object(
            config_module.getpass, "getpass", return_value="typed"
        ) as prompt:
            self.assertEqual(get_imap_password(self.config), "typed")
        prompt.assert_called_once()

    def test_prompt_without_environment(self):
        env = dict(os.environ)
        env.pop("PYMAIL_PASS", None)
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            config_module.getpass, "getpass", return_value="typed-secret"
        ) as prompt:
            self.assertEqual(get_imap_password(self.config), "typed-secret")
        self.assertIn("user@example.com", prompt.call_args[0][0])
        self.assertNotIn("typed-secret", prompt.call_args[0][0])

    def test_eof_returns_none(self):
        env = dict(os.environ)
        env.pop("PYMAIL_PASS", None)
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            config_module.getpass, "getpass", side_effect=EOFError
        ):
            self.assertIsNone(get_imap_password(self.config))

    def test_empty_entry_returns_none(self):
        env = dict(os.environ)
        env.pop("PYMAIL_PASS", None)
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            config_module.getpass, "getpass", return_value=""
        ):
            self.assertIsNone(get_imap_password(self.config))

    def test_keyboard_interrupt_propagates(self):
        env = dict(os.environ)
        env.pop("PYMAIL_PASS", None)
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            config_module.getpass, "getpass", side_effect=KeyboardInterrupt
        ):
            with self.assertRaises(KeyboardInterrupt):
                get_imap_password(self.config)


if __name__ == "__main__":
    unittest.main()
