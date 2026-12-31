import contextlib
import io
import os
import tempfile
import types
import unittest
from unittest import mock

import config as config_module
from config import (
    Config,
    ConfigError,
    check_env_permissions,
    find_env_file,
    get_imap_password,
    load_config,
    parse_env_text,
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


def env_values(cache_db):
    return {
        "PYMAIL_IMAP_HOST": "imap.example.com",
        "PYMAIL_IMAP_PORT": "993",
        "PYMAIL_USERNAME": "user@example.com",
        "PYMAIL_PASSWORD_ENV": "PYMAIL_PASS",
        "PYMAIL_PASS": "from-file",
        "PYMAIL_MAILBOX": "INBOX",
        "PYMAIL_FETCH_LIMIT": "50",
        "PYMAIL_MARK_SEEN_ON_OPEN": "true",
        "PYMAIL_CACHE_DB": cache_db,
        "PYMAIL_SOCKET_TIMEOUT": "15",
    }


def env_text(cache_db, **overrides):
    values = env_values(cache_db)
    for name, value in overrides.items():
        if value is None:
            values.pop(name, None)
        else:
            values[name] = value
    return "".join(
        "{}={}\n".format(name, value)
        for name, value in values.items()
    )


class CleanEnvTestCase(unittest.TestCase):
    """Keep real PYMAIL_* variables in the host process out of the tests."""

    def setUp(self):
        super().setUp()
        clean = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith("PYMAIL_")
        }
        patcher = mock.patch.dict(os.environ, clean, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)


class ValidationTests(unittest.TestCase):
    def test_valid_config_is_normalized(self):
        config = validate_config(sample_config())
        self.assertEqual(config["imap_port"], 993)
        self.assertEqual(config["fetch_limit"], 50)
        self.assertIs(config["mark_seen_on_open"], True)
        self.assertEqual(config["socket_timeout"], 15.0)
        self.assertEqual(set(config), set(config_module.REQUIRED_FIELDS))
        self.assertIsInstance(config, Config)
        self.assertEqual(config.dotenv, {})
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

    def test_dotenv_attribute_is_preserved(self):
        raw = Config(sample_config(), dotenv={"PYMAIL_PASS": "secret"})
        config = validate_config(raw)
        self.assertEqual(config.dotenv, {"PYMAIL_PASS": "secret"})
        self.assertNotIn("PYMAIL_PASS", config)

    def test_root_must_be_mapping(self):
        for value in ([], "text", 5, None):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError):
                    validate_config(value)


class EnvParsingTests(CleanEnvTestCase):
    def test_comments_export_quotes_and_typed_literals(self):
        text = (
            "\ufeff# comment line\n"
            "\n"
            "PYMAIL_IMAP_HOST=imap.example.com\n"
            "export PYMAIL_IMAP_PORT = 993\n"
            "PYMAIL_USERNAME='user@example.com'\n"
            'PYMAIL_PASS="p#ss \\"word\\"" # trailing comment\n'
            "PYMAIL_MAILBOX=INBOX # comment\n"
            "PYMAIL_CACHE_DB=C:\\Users\\me\\.cache\\mail.db\n"
            "PYMAIL_SETTING=a=b=c\n"
            "LITERAL_HASH=#value\n"
            "lowercase_key=ok\n"
            "EMPTY=\n"
        )
        values = parse_env_text(text, source="test.env")
        self.assertEqual(
            values,
            {
                "PYMAIL_IMAP_HOST": "imap.example.com",
                "PYMAIL_IMAP_PORT": "993",
                "PYMAIL_USERNAME": "user@example.com",
                "PYMAIL_PASS": 'p#ss "word"',
                "PYMAIL_MAILBOX": "INBOX",
                "PYMAIL_CACHE_DB": "C:\\Users\\me\\.cache\\mail.db",
                "PYMAIL_SETTING": "a=b=c",
                "LITERAL_HASH": "#value",
                "LOWERCASE_KEY": "ok",
                "EMPTY": "",
            },
        )

    def test_quoted_windows_paths_and_escapes(self):
        text = (
            'A="C:\\Users\\name"\n'
            'B="C:\\\\Users\\\\name"\n'
            "C='single # literal'\n"
            'D="escaped \\"quote\\""\n'
        )
        values = parse_env_text(text)
        self.assertEqual(values["A"], "C:\\Users\\name")
        self.assertEqual(values["B"], "C:\\Users\\name")
        self.assertEqual(values["C"], "single # literal")
        self.assertEqual(values["D"], 'escaped "quote"')

    def test_duplicate_keys_last_wins(self):
        self.assertEqual(
            parse_env_text("PYMAIL_IMAP_HOST=first\nPYMAIL_IMAP_HOST=second\n"),
            {"PYMAIL_IMAP_HOST": "second"},
        )

    def test_crlf_input(self):
        values = parse_env_text(
            "PYMAIL_IMAP_HOST=imap.example.com\r\n"
            "PYMAIL_IMAP_PORT=993\r\n"
        )
        self.assertEqual(values["PYMAIL_IMAP_PORT"], "993")

    def test_malformed_lines_have_file_and_line_context(self):
        cases = (
            "NO_EQUALS",
            "=value",
            "1BAD=value",
            "BAD KEY=value",
            'A="unterminated',
            "A='unterminated",
            'A="x" trailing',
        )
        for line in cases:
            with self.subTest(line=line):
                with self.assertRaises(ConfigError) as caught:
                    parse_env_text("OK=1\n" + line + "\n", source="test.env")
                self.assertIn("test.env:2", str(caught.exception))


class FileLoadingTests(CleanEnvTestCase):
    def setUp(self):
        super().setUp()
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.path = os.path.join(self.tempdir.name, ".env")
        self.cache_db = os.path.join(self.tempdir.name, "mail.db")
        self._write(env_text(self.cache_db))

    def _write(self, text, encoding="utf-8"):
        with open(self.path, "w", encoding=encoding) as handle:
            handle.write(text)
        if os.name == "posix":
            os.chmod(self.path, 0o600)

    def test_load_valid_env_file(self):
        loaded = load_config(self.path)
        self.assertEqual(loaded["imap_host"], "imap.example.com")
        self.assertEqual(loaded["imap_port"], 993)
        self.assertEqual(loaded["username"], "user@example.com")
        self.assertEqual(loaded["password_env"], "PYMAIL_PASS")
        self.assertEqual(loaded["mailbox"], "INBOX")
        self.assertEqual(loaded["fetch_limit"], 50)
        self.assertIs(loaded["mark_seen_on_open"], True)
        self.assertEqual(loaded["cache_db"], self.cache_db)
        self.assertEqual(loaded["socket_timeout"], 15.0)
        self.assertIsInstance(loaded, Config)
        self.assertEqual(loaded.dotenv["PYMAIL_PASS"], "from-file")
        self.assertEqual(loaded.dotenv["PYMAIL_IMAP_PORT"], "993")
        self.assertNotIn("PYMAIL_IMAP_HOST", loaded)

    def test_password_from_env_file_and_real_env_precedence(self):
        loaded = load_config(self.path)
        with mock.patch.object(config_module.getpass, "getpass") as prompt:
            self.assertEqual(get_imap_password(loaded), "from-file")
        prompt.assert_not_called()

        with mock.patch.dict(
            os.environ, {"PYMAIL_PASS": "from-process-env"}
        ), mock.patch.object(config_module.getpass, "getpass") as prompt:
            self.assertEqual(
                get_imap_password(loaded), "from-process-env"
            )
        prompt.assert_not_called()

    def test_revalidation_used_by_main_preserves_dotenv(self):
        # main.py applies --mailbox/--limit and calls validate_config again.
        loaded = validate_config(load_config(self.path))
        self.assertEqual(loaded.dotenv["PYMAIL_PASS"], "from-file")
        with mock.patch.object(config_module.getpass, "getpass") as prompt:
            self.assertEqual(get_imap_password(loaded), "from-file")
        prompt.assert_not_called()

    def test_real_environment_overrides_file_settings(self):
        overrides = {
            "PYMAIL_IMAP_HOST": "override.example.com",
            "PYMAIL_IMAP_PORT": "1993",
            "PYMAIL_USERNAME": "override@example.com",
            "PYMAIL_MAILBOX": "Archive",
            "PYMAIL_FETCH_LIMIT": "7",
            "PYMAIL_MARK_SEEN_ON_OPEN": "off",
            "PYMAIL_SOCKET_TIMEOUT": "2.5",
        }
        with mock.patch.dict(os.environ, overrides):
            loaded = load_config(self.path)
        self.assertEqual(loaded["imap_host"], "override.example.com")
        self.assertEqual(loaded["imap_port"], 1993)
        self.assertEqual(loaded["username"], "override@example.com")
        self.assertEqual(loaded["mailbox"], "Archive")
        self.assertEqual(loaded["fetch_limit"], 7)
        self.assertIs(loaded["mark_seen_on_open"], False)
        self.assertEqual(loaded["socket_timeout"], 2.5)
        # Raw .env values remain available for the password lookup.
        self.assertEqual(loaded.dotenv["PYMAIL_IMAP_HOST"], "imap.example.com")

    def test_boolean_spellings(self):
        for value, expected in (
            ("true", True),
            ("TRUE", True),
            ("1", True),
            ("yes", True),
            ("on", True),
            ("false", False),
            ("FALSE", False),
            ("0", False),
            ("no", False),
            ("off", False),
        ):
            with self.subTest(value=value):
                self._write(
                    env_text(
                        self.cache_db,
                        PYMAIL_MARK_SEEN_ON_OPEN=value,
                    )
                )
                self.assertIs(
                    load_config(self.path)["mark_seen_on_open"], expected
                )

    def test_missing_file_has_actionable_error(self):
        missing = os.path.join(self.tempdir.name, "missing.env")
        with self.assertRaises(ConfigError) as caught:
            load_config(missing)
        self.assertIn("Environment file not found", str(caught.exception))
        self.assertIn(missing, str(caught.exception))

    def test_invalid_utf8_is_rejected(self):
        with open(self.path, "wb") as handle:
            handle.write(b"\xff\xfe\x00not utf8")
        with self.assertRaises(ConfigError) as caught:
            load_config(self.path)
        self.assertIn("not valid UTF-8", str(caught.exception))

    def test_utf8_bom_is_accepted(self):
        self._write(env_text(self.cache_db), encoding="utf-8-sig")
        self.assertEqual(load_config(self.path)["imap_host"], "imap.example.com")

    def test_missing_variable_is_reported_by_env_name(self):
        self._write(env_text(self.cache_db, PYMAIL_MAILBOX=None))
        with self.assertRaises(ConfigError) as caught:
            load_config(self.path)
        message = str(caught.exception)
        self.assertIn("Missing required variable", message)
        self.assertIn("PYMAIL_MAILBOX", message)
        self.assertIn(self.path, message)

    def test_invalid_typed_values_are_reported(self):
        cases = (
            {"PYMAIL_IMAP_PORT": "70000"},
            {"PYMAIL_IMAP_PORT": "not-a-number"},
            {"PYMAIL_IMAP_PORT": "0"},
            {"PYMAIL_FETCH_LIMIT": "0"},
            {"PYMAIL_FETCH_LIMIT": "many"},
            {"PYMAIL_MARK_SEEN_ON_OPEN": "maybe"},
            {"PYMAIL_SOCKET_TIMEOUT": "fast"},
            {"PYMAIL_SOCKET_TIMEOUT": "inf"},
            {"PYMAIL_SOCKET_TIMEOUT": "0"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self._write(env_text(self.cache_db, **overrides))
                with self.assertRaises(ConfigError) as caught:
                    load_config(self.path)
                self.assertIn("Invalid", str(caught.exception))
                self.assertTrue(
                    any(
                        name in str(caught.exception)
                        for name in (
                            "PYMAIL_",
                            "imap_port",
                            "fetch_limit",
                            "mark_seen_on_open",
                            "socket_timeout",
                        )
                    )
                )

    def test_malformed_env_line_is_reported(self):
        self._write("PYMAIL_IMAP_HOST\n" + env_text(self.cache_db))
        with self.assertRaises(ConfigError) as caught:
            load_config(self.path)
        self.assertIn(self.path + ":1", str(caught.exception))
        self.assertIn("expected KEY=VALUE", str(caught.exception))

    def test_empty_mailbox_is_rejected(self):
        self._write(env_text(self.cache_db, PYMAIL_MAILBOX=""))
        with self.assertRaises(ConfigError) as caught:
            load_config(self.path)
        self.assertIn("mailbox", str(caught.exception))


class EnvDiscoveryTests(CleanEnvTestCase):
    def setUp(self):
        super().setUp()
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.project_root = os.path.join(self.tempdir.name, "project")
        self.src_dir = os.path.join(self.project_root, "src")
        os.makedirs(self.src_dir)
        self.root_env = os.path.join(self.project_root, ".env")
        self.cwd_env = os.path.join(self.src_dir, ".env")
        self.user = os.path.join(self.tempdir.name, "user.env")
        self.old_cwd = os.getcwd()
        os.chdir(self.src_dir)
        self.addCleanup(os.chdir, self.old_cwd)

        root_patcher = mock.patch.object(
            config_module,
            "find_project_root",
            return_value=self.project_root,
        )
        user_patcher = mock.patch.object(
            config_module, "USER_ENV_PATH", self.user
        )
        root_patcher.start()
        user_patcher.start()
        self.addCleanup(root_patcher.stop)
        self.addCleanup(user_patcher.stop)

    def _touch(self, path, cache_db):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(env_text(cache_db))
        if os.name == "posix":
            os.chmod(path, 0o600)

    def test_project_root_env_wins_over_cwd_and_user_env(self):
        self._touch(
            self.root_env, os.path.join(self.tempdir.name, "root.db")
        )
        self._touch(
            self.cwd_env, os.path.join(self.tempdir.name, "cwd.db")
        )
        self._touch(self.user, os.path.join(self.tempdir.name, "user.db"))
        self.assertEqual(find_env_file(), self.root_env)
        self.assertEqual(
            load_config()["imap_host"], "imap.example.com"
        )
        self.assertEqual(
            load_config()["cache_db"],
            os.path.join(self.tempdir.name, "root.db"),
        )

    def test_cwd_env_is_used_when_project_root_has_no_env(self):
        self._touch(
            self.cwd_env, os.path.join(self.tempdir.name, "cwd.db")
        )
        self.assertEqual(find_env_file(), self.cwd_env)
        self.assertEqual(
            load_config()["cache_db"],
            os.path.join(self.tempdir.name, "cwd.db"),
        )

    def test_user_env_is_fallback(self):
        self._touch(self.user, os.path.join(self.tempdir.name, "user.db"))
        self.assertEqual(find_env_file(), self.user)
        self.assertEqual(
            load_config()["cache_db"],
            os.path.join(self.tempdir.name, "user.db"),
        )

    def test_without_source_checkout_cwd_is_first(self):
        self._touch(
            self.cwd_env, os.path.join(self.tempdir.name, "cwd.db")
        )
        with mock.patch.object(
            config_module, "find_project_root", return_value=None
        ):
            self.assertEqual(find_env_file(), self.cwd_env)

    def test_missing_default_env_mentions_all_locations_in_order(self):
        with self.assertRaises(ConfigError) as caught:
            find_env_file()
        message = str(caught.exception)
        self.assertIn(self.root_env, message)
        self.assertIn(self.cwd_env, message)
        self.assertIn(self.user, message)
        self.assertIn(".env.example", message)
        self.assertLess(
            message.index(self.root_env), message.index(self.cwd_env)
        )
        self.assertLess(
            message.index(self.cwd_env), message.index(self.user)
        )

    def test_explicit_path_is_resolved(self):
        self.assertEqual(
            find_env_file(self.user), os.path.abspath(self.user)
        )


class PermissionTests(unittest.TestCase):
    def test_loose_permissions_warn(self):
        fake_stat = types.SimpleNamespace(st_mode=0o100644)
        stderr = io.StringIO()
        with mock.patch.object(config_module.os, "name", "posix"), mock.patch.object(
            config_module.os, "stat", return_value=fake_stat
        ), contextlib.redirect_stderr(stderr):
            check_env_permissions("/tmp/.env")
        warning = stderr.getvalue()
        self.assertIn("warning", warning)
        self.assertIn("0644", warning)
        self.assertIn("chmod 600", warning)
        self.assertIn(".env", warning)

    def test_private_permissions_do_not_warn(self):
        fake_stat = types.SimpleNamespace(st_mode=0o100600)
        stderr = io.StringIO()
        with mock.patch.object(config_module.os, "name", "posix"), mock.patch.object(
            config_module.os, "stat", return_value=fake_stat
        ), contextlib.redirect_stderr(stderr):
            check_env_permissions("/tmp/.env")
        self.assertEqual(stderr.getvalue(), "")

    def test_non_posix_does_not_warn(self):
        fake_stat = types.SimpleNamespace(st_mode=0o100644)
        stderr = io.StringIO()
        with mock.patch.object(config_module.os, "name", "nt"), mock.patch.object(
            config_module.os, "stat", return_value=fake_stat
        ), contextlib.redirect_stderr(stderr):
            check_env_permissions("C:\\.env")
        self.assertEqual(stderr.getvalue(), "")

    def test_missing_file_is_ignored_by_permission_check(self):
        with mock.patch.object(config_module.os, "name", "posix"), mock.patch.object(
            config_module.os, "stat", side_effect=OSError("nope")
        ), contextlib.redirect_stderr(io.StringIO()):
            check_env_permissions("/tmp/missing.env")


class PasswordTests(CleanEnvTestCase):
    def setUp(self):
        super().setUp()
        self.config = sample_config()

    def test_password_from_real_environment(self):
        with mock.patch.dict(
            os.environ, {"PYMAIL_PASS": "from-env"}, clear=False
        ), mock.patch.object(config_module.getpass, "getpass") as prompt:
            self.assertEqual(get_imap_password(self.config), "from-env")
        prompt.assert_not_called()

    def test_password_from_dotenv_attribute(self):
        config = Config(
            sample_config(), dotenv={"PYMAIL_PASS": "from-dotenv"}
        )
        with mock.patch.object(config_module.getpass, "getpass") as prompt:
            self.assertEqual(get_imap_password(config), "from-dotenv")
        prompt.assert_not_called()

    def test_real_environment_beats_dotenv_attribute(self):
        config = Config(
            sample_config(), dotenv={"PYMAIL_PASS": "from-dotenv"}
        )
        with mock.patch.dict(
            os.environ, {"PYMAIL_PASS": "from-env"}, clear=False
        ), mock.patch.object(config_module.getpass, "getpass") as prompt:
            self.assertEqual(get_imap_password(config), "from-env")
        prompt.assert_not_called()

    def test_custom_password_env_name_from_dotenv(self):
        raw = sample_config()
        raw["password_env"] = "MY_SECRET"
        config = Config(raw, dotenv={"MY_SECRET": "custom-secret"})
        with mock.patch.object(config_module.getpass, "getpass") as prompt:
            self.assertEqual(get_imap_password(config), "custom-secret")
        prompt.assert_not_called()

    def test_empty_real_environment_value_falls_back_to_dotenv(self):
        config = Config(
            sample_config(), dotenv={"PYMAIL_PASS": "from-dotenv"}
        )
        with mock.patch.dict(
            os.environ, {"PYMAIL_PASS": ""}, clear=False
        ), mock.patch.object(
            config_module.getpass, "getpass", return_value="typed"
        ) as prompt:
            self.assertEqual(get_imap_password(config), "from-dotenv")
        prompt.assert_not_called()

    def test_prompt_without_environment_or_dotenv(self):
        with mock.patch.object(
            config_module.getpass, "getpass", return_value="typed-secret"
        ) as prompt:
            self.assertEqual(get_imap_password(self.config), "typed-secret")
        self.assertIn("user@example.com", prompt.call_args[0][0])
        self.assertNotIn("typed-secret", prompt.call_args[0][0])

    def test_eof_returns_none(self):
        with mock.patch.object(
            config_module.getpass, "getpass", side_effect=EOFError
        ):
            self.assertIsNone(get_imap_password(self.config))

    def test_empty_entry_returns_none(self):
        with mock.patch.object(
            config_module.getpass, "getpass", return_value=""
        ):
            self.assertIsNone(get_imap_password(self.config))

    def test_keyboard_interrupt_propagates(self):
        with mock.patch.object(
            config_module.getpass, "getpass", side_effect=KeyboardInterrupt
        ):
            with self.assertRaises(KeyboardInterrupt):
                get_imap_password(self.config)


if __name__ == "__main__":
    unittest.main()
