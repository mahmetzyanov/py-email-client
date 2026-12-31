"""Configuration loading and validation for pymail-lite.

Passwords are deliberately *not* part of the JSON config.  They are read from
the environment variable named by ``password_env`` or entered interactively.
"""

import getpass
import json
import math
import os
import stat
import sys


DEFAULT_CONFIG_PATH = "~/.config/pymail-lite/config.json"

# Every field below is required in config.json.  Keeping the list explicit makes
# a typo in the config fail early with a clear message instead of silently
# falling back to an example host.
REQUIRED_FIELDS = (
    "imap_host",
    "imap_port",
    "username",
    "password_env",
    "mailbox",
    "fetch_limit",
    "mark_seen_on_open",
    "cache_db",
    "socket_timeout",
)


class ConfigError(Exception):
    """Raised when the configuration file is missing or invalid."""


def _is_int(value):
    """Return True for real integers, but not for booleans."""
    return isinstance(value, int) and not isinstance(value, bool)


def _has_control_chars(value):
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _text_field(data, name, *, strip=False, allow_controls=False):
    value = data.get(name)
    if not isinstance(value, str):
        raise ConfigError("Config field {!r} must be a string".format(name))
    # Check controls before trimming: a trailing CR/LF in a host or username
    # must be rejected, not silently "fixed" into a valid-looking value.
    if not allow_controls and _has_control_chars(value):
        raise ConfigError(
            "Config field {!r} must not contain control characters".format(name)
        )
    if strip:
        value = value.strip()
    if not value or not value.strip():
        raise ConfigError("Config field {!r} must not be empty".format(name))
    return value


def validate_config(data):
    """Validate a config mapping and return a normalized copy.

    All fields listed in :data:`REQUIRED_FIELDS` are mandatory.  Unknown fields
    are ignored so newer configs do not break older clients.
    """
    if not isinstance(data, dict):
        raise ConfigError("Config root must be a JSON object")

    missing = [name for name in REQUIRED_FIELDS if name not in data]
    if missing:
        raise ConfigError(
            "Missing required config field(s): {}".format(", ".join(missing))
        )

    config = {}

    config["imap_host"] = _text_field(data, "imap_host", strip=True)
    config["username"] = _text_field(data, "username", strip=True)
    config["password_env"] = _text_field(data, "password_env", strip=True)
    config["mailbox"] = _text_field(data, "mailbox")
    config["cache_db"] = os.path.expandvars(
        os.path.expanduser(_text_field(data, "cache_db", strip=True))
    )

    port = data["imap_port"]
    if not _is_int(port) or not 1 <= port <= 65535:
        raise ConfigError("Config field 'imap_port' must be an integer from 1 to 65535")
    config["imap_port"] = port

    limit = data["fetch_limit"]
    if not _is_int(limit) or limit < 1:
        raise ConfigError("Config field 'fetch_limit' must be an integer of at least 1")
    config["fetch_limit"] = limit

    mark_seen = data["mark_seen_on_open"]
    if not isinstance(mark_seen, bool):
        raise ConfigError("Config field 'mark_seen_on_open' must be true or false")
    config["mark_seen_on_open"] = mark_seen

    timeout = data["socket_timeout"]
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ConfigError("Config field 'socket_timeout' must be a number greater than 0")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ConfigError("Config field 'socket_timeout' must be a number greater than 0")
    config["socket_timeout"] = float(timeout)

    # A key literally named "password" is a common mistake.  Never use it.
    if "password" in data:
        print(
            "pymail-lite: warning: ignoring 'password' in config.json; "
            "use the environment variable named by 'password_env' or the interactive prompt",
            file=sys.stderr,
        )

    return config


def check_config_permissions(path):
    """Warn when the config is readable by group/other users (POSIX only)."""
    if os.name != "posix":
        return
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return
    if mode & 0o077:
        print(
            "pymail-lite: warning: {path} has mode {mode:04o}; "
            "it should be private (chmod 600 {path})".format(path=path, mode=mode),
            file=sys.stderr,
        )


def load_config(path=None):
    """Load, validate and return the JSON config from *path*.

    Raises :class:`ConfigError` with a user-facing message for every failure.
    """
    config_path = os.path.expanduser(path or DEFAULT_CONFIG_PATH)
    try:
        with open(config_path, "r", encoding="utf-8") as handle:
            raw = handle.read()
    except FileNotFoundError:
        raise ConfigError(
            "Config file not found: {}. Create it (see config.example.json in "
            "the project and README.md), then run: chmod 600 {}".format(
                config_path, config_path
            )
        ) from None
    except OSError as exc:
        raise ConfigError("Cannot read config file {}: {}".format(config_path, exc)) from None
    except UnicodeDecodeError as exc:
        raise ConfigError("Config file {} is not valid UTF-8: {}".format(config_path, exc)) from None

    check_config_permissions(config_path)

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            "Invalid JSON in {} at line {}, column {}: {}".format(
                config_path, exc.lineno, exc.colno, exc.msg
            )
        ) from None

    try:
        return validate_config(data)
    except ConfigError as exc:
        raise ConfigError("Invalid config {}: {}".format(config_path, exc)) from None


def get_imap_password(config):
    """Return the IMAP password from the environment or an interactive prompt.

    Returns ``None`` if the user could not be prompted (EOF) or entered an
    empty password.  KeyboardInterrupt is intentionally allowed to propagate.
    """
    env_name = config["password_env"]
    password = os.environ.get(env_name)
    if password:
        return password

    prompt = "IMAP password for {} ({}): ".format(
        config["username"], config["imap_host"]
    )
    try:
        password = getpass.getpass(prompt)
    except EOFError:
        return None
    return password or None
